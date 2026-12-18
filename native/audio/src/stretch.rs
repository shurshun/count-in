//! Rust owns the source copies, scheduling and immutable output pages. Only
//! producer threads and the control thread may wait. PortAudio only reads.
use crate::{
    Audio, Samples,
    scene::{Clip, Stereo},
};
use numpy::{IntoPyArray, ndarray::Array2};
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
};
use std::{
    ffi::c_void,
    sync::{
        Arc, Condvar, Mutex, OnceLock,
        atomic::{
            AtomicBool, AtomicUsize,
            Ordering::{Acquire, Release},
        },
    },
    time::{Duration, Instant},
};

const PAGE: usize = 4096;
type Piece = (usize, usize, f32, usize, usize, usize); // input range, speed, target frames, two fades
unsafe extern "C" {
    fn countin_stretch(
        data: *const f32,
        frames: i32,
        channels: i32,
        sr: i32,
        speed: f32,
        semis: f32,
        page: i32,
        context: *mut c_void,
        emit: extern "C" fn(*mut c_void, *const f32, i32) -> bool,
    ) -> i32;
}

struct Track {
    pages: Vec<OnceLock<Vec<f32>>>,
    ready: AtomicUsize,
}
struct Progress {
    ticket: usize,
    turn: usize,
    active: usize,
    workers: usize,
}
struct Shared {
    tracks: Vec<Track>,
    channels: usize,
    length: usize,
    rate: usize,
    started: Instant,
    ready: AtomicUsize,
    stopped: AtomicBool,
    gate: Mutex<Progress>,
    changed: Condvar,
}
impl Shared {
    fn stop(&self) {
        let _guard = self.gate.lock().unwrap();
        self.stopped.store(true, Release);
        self.changed.notify_all();
    }
    // Keep separate Signalsmith histories, but share CPU slots round-robin
    // between tracks so a slow machine needn't finish one stem before another.
    fn enter(&self) -> bool {
        let mut g = self.gate.lock().unwrap();
        let ticket = g.ticket;
        g.ticket += 1;
        while g.active >= g.workers || ticket != g.turn {
            if self.stopped.load(Acquire) {
                return false;
            }
            g = self.changed.wait(g).unwrap();
        }
        if self.stopped.load(Acquire) {
            return false;
        }
        g.active += 1;
        g.turn += 1;
        self.changed.notify_all();
        true
    }
    fn leave(&self) {
        let mut g = self.gate.lock().unwrap();
        g.active -= 1;
        let common = self
            .tracks
            .iter()
            .map(|t| t.ready.load(Acquire))
            .min()
            .unwrap();
        self.ready.store(common, Release);
        self.changed.notify_all();
    }
    fn channel(&self, lane: usize, i: usize, c: usize) -> f32 {
        let index = (i % PAGE) * self.channels + c;
        let get = |track: &Track| track.pages[i / PAGE].get().map_or(0., |x| x[index]);
        if lane < self.tracks.len() {
            return get(&self.tracks[lane]);
        }
        // Preserve the serial residual + stems summation order exactly.
        let (residual, stems) = self.tracks.split_last().unwrap();
        stems.iter().fold(get(residual), |v, s| v + get(s))
    }
}

struct Writer<'a> {
    job: &'a Shared,
    lane: usize,
    buffer: Vec<f32>,
    at: usize,
    offset: usize,
    frames: usize,
    fade_in: usize,
    fade_out: usize,
    active: bool,
}
impl Writer<'_> {
    fn push(&mut self, data: &[f32]) -> bool {
        let job = self.job;
        let ch = job.channels;
        for row in data.chunks_exact(ch) {
            if self.offset >= self.frames {
                break;
            }
            let scale = if self.offset < self.fade_in {
                self.offset as f32 / self.fade_in as f32
            } else if self.offset >= self.frames - self.fade_out {
                (self.frames - 1 - self.offset) as f32 / self.fade_out as f32
            } else {
                1.
            };
            self.buffer.extend(row.iter().map(|s| s * scale));
            self.at += 1;
            self.offset += 1;
            if self.at.is_multiple_of(PAGE) || self.at == job.length {
                let lane = &job.tracks[self.lane];
                let page = std::mem::replace(&mut self.buffer, Vec::with_capacity(PAGE * ch));
                if lane.pages[(self.at - 1) / PAGE].set(page).is_err() {
                    return false;
                }
                lane.ready.store(self.at, Release);
                job.leave();
                self.active = false;
                if self.at < job.length {
                    self.active = job.enter();
                    if !self.active {
                        return false;
                    }
                }
            }
        }
        !job.stopped.load(Acquire)
    }
    fn render(&mut self, x: &[f32], rate: i32, pitch: f32, pieces: &[Piece]) -> bool {
        self.active = self.job.enter();
        if !self.active {
            return false;
        }
        let channels = self.job.channels;
        for &(i, j, speed, n, up, down) in pieces {
            if self.job.stopped.load(Acquire) {
                return false;
            }
            self.offset = 0;
            self.frames = n;
            self.fade_in = up;
            self.fade_out = down;
            let input = &x[i * channels..j * channels];
            if speed == 1. && pitch == 0. {
                if !self.push(input) {
                    return false;
                }
            } else if !input.is_empty() && n > 0 {
                // C++ borrows both pointers for this call only. It catches
                // exceptions before returning across the C ABI.
                let code = unsafe {
                    countin_stretch(
                        input.as_ptr(),
                        (j - i) as i32,
                        channels as i32,
                        rate,
                        speed,
                        pitch,
                        PAGE as i32,
                        self as *mut _ as *mut c_void,
                        emit,
                    )
                };
                if code != 0 {
                    return false;
                }
            }
            while self.offset < n {
                if !self.push(&[0f32; 8][..channels]) {
                    return false;
                }
            }
        }
        self.at == self.job.length
    }
}
impl Drop for Writer<'_> {
    fn drop(&mut self) {
        if self.active {
            self.job.leave()
        }
    }
}
extern "C" fn emit(ctx: *mut c_void, ptr: *const f32, count: i32) -> bool {
    std::panic::catch_unwind(|| {
        // Only the producer that owns this Writer can submit a page.
        let w = unsafe { &mut *ctx.cast::<Writer>() };
        let x = unsafe { std::slice::from_raw_parts(ptr, count as usize * w.job.channels) };
        w.push(x)
    })
    .unwrap_or(false)
}

// Producers do not retain Lease. Dropping the last UI / mixer reference
// cancels obsolete work without joining a processor on the UI thread.
struct Lease(Arc<Shared>);
impl Drop for Lease {
    fn drop(&mut self) {
        if self.0.ready.load(Acquire) < self.0.length {
            self.0.stop()
        }
    }
}
#[derive(Clone)]
pub struct Reader(Arc<Lease>, usize);
impl Reader {
    pub fn len(&self) -> usize {
        self.0.0.length
    }
    pub fn get(&self, at: i64) -> Stereo {
        let job = &self.0.0;
        let i = at as usize;
        if i >= job.ready.load(Acquire) {
            return [0.; 2];
        }
        [
            job.channel(self.1, i, 0),
            job.channel(self.1, i, job.channels - 1),
        ]
    }
}

#[pyclass(frozen)]
pub struct Stretch(Arc<Lease>);

// Keep the same summation order as the reference mixer. Small tiles keep
// the destination hot while all stems are subtracted or restored.
fn combine(base: &[f32], stems: &[&[f32]], subtract: bool) -> Vec<f32> {
    let mut data = Vec::with_capacity(base.len());
    for chunk in base.chunks(4096) {
        let at = data.len();
        data.extend_from_slice(chunk);
        for stem in stems {
            let pairs = data[at..].iter_mut().zip(&stem[at..at + chunk.len()]);
            if subtract {
                for (v, s) in pairs {
                    *v -= s;
                }
            } else {
                for (v, s) in pairs {
                    *v += s;
                }
            }
        }
    }
    data
}

#[pyfunction]
pub fn stem_sum<'p>(
    py: Python<'p>,
    base: Samples,
    stems: Vec<Samples>,
    subtract: bool,
) -> PyResult<Audio<'p>> {
    let shape = base.as_array().dim();
    if stems.iter().any(|s| s.as_array().dim() != shape) {
        return Err(PyValueError::new_err("stem shape mismatch"));
    }
    let parts = stems
        .iter()
        .map(|x| x.as_slice())
        .collect::<Result<Vec<_>, _>>()?;
    let source = base.as_slice()?;
    let data = py.detach(|| combine(source, &parts, subtract));
    Ok(Array2::from_shape_vec(shape, data)
        .unwrap()
        .into_pyarray(py))
}

#[pymethods]
impl Stretch {
    #[new]
    #[pyo3(signature=(audio, sr, semis, pieces, workers, subtract_stems=false))]
    fn new(
        py: Python<'_>,
        audio: Vec<Samples<'_>>,
        sr: i32,
        semis: f32,
        pieces: Vec<Piece>,
        workers: usize,
        subtract_stems: bool,
    ) -> PyResult<Self> {
        let invalid = || PyValueError::new_err("invalid stretch plan");
        if audio.is_empty()
            || audio.len() > 16
            || !(1000..=384000).contains(&sr)
            || !semis.is_finite()
            || workers == 0
        {
            return Err(invalid());
        }
        let shape = audio[0].as_array().dim();
        if !(1..=8).contains(&shape.1) || audio.iter().any(|x| x.as_array().dim() != shape) {
            return Err(invalid());
        }
        let mut length = 0;
        for &(i, j, speed, n, up, down) in &pieces {
            if i > j
                || j > shape.0
                || j > i32::MAX as usize
                || !(0.01..=100.).contains(&speed)
                || up > n / 2
                || down > n / 2
                || n > i32::MAX as usize - length
                || ((j - i) as f64 / speed as f64 - n as f64).abs() > 256.
            {
                return Err(invalid());
            }
            length += n;
        }
        if length == 0 {
            return Err(invalid());
        }
        let shared = Arc::new(Shared {
            channels: shape.1,
            rate: sr as usize,
            started: Instant::now(),
            length,
            tracks: (0..audio.len())
                .map(|_| Track {
                    pages: (0..length.div_ceil(PAGE))
                        .map(|_| OnceLock::new())
                        .collect(),
                    ready: 0.into(),
                })
                .collect(),
            ready: 0.into(),
            stopped: false.into(),
            gate: Mutex::new(Progress {
                ticket: 0,
                turn: 0,
                active: 0,
                workers,
            }),
            changed: Condvar::new(),
        });
        let lease = Arc::new(Lease(shared.clone()));
        for (lane, source) in audio.iter().enumerate() {
            let view = source.as_array();
            let data = if subtract_stems && lane + 1 == audio.len() {
                let stems = audio[..lane]
                    .iter()
                    .map(|s| s.as_slice())
                    .collect::<Result<Vec<_>, _>>()?;
                let mix = source.as_slice()?;
                py.detach(|| combine(mix, &stems, true))
            } else {
                py.detach(|| match view.as_slice() {
                    Some(s) => s.to_vec(),
                    None => view.iter().copied().collect(),
                })
            };
            let job = shared.clone();
            let regions = pieces.clone();
            std::thread::Builder::new()
                .name("countin-stretch".into())
                .spawn(move || {
                    let result = std::panic::catch_unwind(|| {
                        let mut writer = Writer {
                            job: &job,
                            lane,
                            buffer: Vec::with_capacity(PAGE * shape.1),
                            at: 0,
                            offset: 0,
                            frames: 0,
                            fade_in: 0,
                            fade_out: 0,
                            active: false,
                        };
                        writer.render(&data, sr, semis, &regions)
                    });
                    if !matches!(result, Ok(true)) {
                        job.stop()
                    }
                })?;
        }
        Ok(Self(lease))
    }
    #[getter]
    fn ready(&self) -> PyResult<usize> {
        let job = &self.0.0;
        if job.stopped.load(Acquire) {
            return Err(PyRuntimeError::new_err("Signalsmith processing stopped"));
        }
        Ok(job.ready.load(Acquire))
    }
    fn wait(&self, py: Python<'_>, frames: usize) -> PyResult<bool> {
        let job = &self.0.0;
        if frames > job.length {
            return Err(PyValueError::new_err("invalid lookahead"));
        }
        py.detach(|| {
            let _wait = job
                .changed
                .wait_timeout_while(job.gate.lock().unwrap(), Duration::from_millis(15), |_| {
                    job.ready.load(Acquire) < frames && !job.stopped.load(Acquire)
                })
                .unwrap();
        });
        Ok(self.ready()? >= frames)
    }
    // On slow machines retain additional headroom until the estimated
    // remaining work fits inside the buffered playback time.
    fn prime(&self, py: Python<'_>, cursor: usize) -> PyResult<bool> {
        let job = &self.0.0;
        let target = cursor.saturating_add(job.rate * 7 / 4).min(job.length);
        if !self.wait(py, target)? {
            return Ok(false);
        }
        let ready = self.ready()?;
        if ready == job.length {
            return Ok(true);
        }
        let elapsed = job.started.elapsed().as_secs_f64();
        let realtime = ready as f64 / (elapsed * job.rate as f64);
        if realtime >= 1.25 {
            return Ok(true);
        }
        let extra = ((job.length - cursor) as f64 * (1. - realtime / 1.25)) as usize;
        self.wait(py, target.saturating_add(extra).min(job.length))
    }
    fn clip(&self, lane: usize) -> PyResult<Clip> {
        if lane > self.0.0.tracks.len() {
            return Err(PyValueError::new_err("unknown lane"));
        }
        Ok(Clip::stream(Reader(self.0.clone(), lane)))
    }
    fn read<'p>(
        &self,
        py: Python<'p>,
        lane: usize,
        start: usize,
        end: usize,
    ) -> PyResult<Audio<'p>> {
        let job = &self.0.0;
        if lane > job.tracks.len() || start > end || end > self.ready()? {
            return Err(PyValueError::new_err("unpublished samples"));
        }
        let data = py.detach(|| {
            let mut dst = Array2::<f32>::zeros((end - start, job.channels));
            let target = dst.as_slice_mut().unwrap();
            if lane < job.tracks.len() {
                let mut pos = start;
                while pos < end {
                    let stop = end.min((pos / PAGE + 1) * PAGE);
                    let from = (pos % PAGE) * job.channels;
                    let page = job.tracks[lane].pages[pos / PAGE].get().unwrap();
                    target[(pos - start) * job.channels..(stop - start) * job.channels]
                        .copy_from_slice(&page[from..from + (stop - pos) * job.channels]);
                    pos = stop;
                }
            } else {
                for (j, v) in target.iter_mut().enumerate() {
                    *v = job.channel(lane, start + j / job.channels, j % job.channels)
                }
            }
            dst
        });
        Ok(data.into_pyarray(py))
    }
}
