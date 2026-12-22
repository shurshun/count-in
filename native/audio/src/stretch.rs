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
    fn countin_background_stretch();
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
    background_at: AtomicUsize,
    max_workers: usize,
    ready: AtomicUsize,
    stopped: AtomicBool,
    gate: Mutex<Progress>,
    changed: Condvar,
}
impl Shared {
    fn allocate(
        channels: usize,
        sr: usize,
        length: usize,
        lanes: usize,
        workers: usize,
    ) -> Arc<Self> {
        Arc::new(Self {
            channels,
            rate: sr,
            started: Instant::now(),
            background_at: AtomicUsize::new(usize::MAX),
            max_workers: workers,
            length,
            tracks: (0..lanes)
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
        })
    }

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
        if g.active < g.workers && g.turn < g.ticket {
            self.changed.notify_all();
        }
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
        // A fast preview can yield a CPU slot while it has a second in hand.
        // Count elapsed time from job creation, even before playback starts.
        let lead = self.background_at.load(Acquire);
        if common >= lead && self.max_workers > 2 {
            let elapsed = self.started.elapsed().as_secs_f64() * self.rate as f64;
            g.workers = if (common - lead) as f64 > elapsed {
                2
            } else {
                self.max_workers
            };
        }
        self.ready.store(common, Release);
        self.changed.notify_all();
    }
    fn stereo(&self, lane: usize, i: usize) -> Stereo {
        let index = (i % PAGE) * self.channels;
        let get = |track: &Track| {
            track.pages[i / PAGE]
                .get()
                .map_or([0.; 2], |x| [x[index], x[index + self.channels - 1]])
        };
        if lane < self.tracks.len() {
            return get(&self.tracks[lane]);
        }
        // Preserve the serial residual + stems summation order exactly.
        let (residual, stems) = self.tracks.split_last().unwrap();
        stems.iter().fold(get(residual), |v, s| {
            let x = get(s);
            [v[0] + x[0], v[1] + x[1]]
        })
    }
}

fn validate(
    audio: &[Samples<'_>],
    sr: i32,
    semis: f32,
    pieces: &[Piece],
    workers: usize,
) -> PyResult<usize> {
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
    for &(i, j, speed, n, up, down) in pieces {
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

    Ok(length)
}

type Sender = std::sync::mpsc::SyncSender<Vec<f32>>;
struct Writer<'a> {
    job: &'a Shared,
    queue: Option<Sender>,
    lane: usize,
    buffer: Vec<f32>,
    at: usize,
    offset: usize,
    frames: usize,
    fade_in: usize,
    fade_out: usize,
    active: bool,
    background: bool,
}
impl<'a> Writer<'a> {
    fn new(job: &'a Shared, lane: usize, queue: Option<Sender>) -> Self {
        Self {
            job,
            lane,
            queue,
            buffer: Vec::with_capacity(PAGE * job.channels),
            at: 0,
            offset: 0,
            frames: 0,
            fade_in: 0,
            fade_out: 0,
            active: false,
            background: false,
        }
    }
    fn push(&mut self, data: &[f32]) -> bool {
        let job = self.job;
        let ch = job.channels;
        let mut rest = data;
        while rest.len() >= ch && self.offset < self.frames {
            let n = (PAGE - self.at % PAGE)
                .min(rest.len() / ch)
                .min(self.frames - self.offset);
            let (block, tail) = rest.split_at(n * ch);
            rest = tail;
            if self.offset >= self.fade_in && self.offset + n <= self.frames - self.fade_out {
                self.buffer.extend_from_slice(block);
            } else {
                for (i, row) in block.chunks_exact(ch).enumerate() {
                    let offset = self.offset + i;
                    let scale = if offset < self.fade_in {
                        offset as f32 / self.fade_in as f32
                    } else if offset >= self.frames - self.fade_out {
                        (self.frames - 1 - offset) as f32 / self.fade_out as f32
                    } else {
                        1.
                    };
                    self.buffer.extend(row.iter().map(|s| s * scale));
                }
            }
            self.at += n;
            self.offset += n;
            if self.at.is_multiple_of(PAGE) || self.at == job.length {
                let lane = &job.tracks[self.lane];
                let page = std::mem::replace(&mut self.buffer, Vec::with_capacity(PAGE * ch));
                if let Some(queue) = &self.queue {
                    // A full queue must never hold a slot needed by a slower lane.
                    lane.ready.store(self.at, Release);
                    job.leave();
                    self.active = false;
                    if queue.send(page).is_err() {
                        return false;
                    }
                } else {
                    if lane.pages[(self.at - 1) / PAGE].set(page).is_err() {
                        return false;
                    }
                    lane.ready.store(self.at, Release);
                    job.leave();
                    self.active = false;
                }
                if self.at < job.length {
                    if !self.background && self.at >= job.background_at.load(Acquire) {
                        // SAFETY: this writer runs on its own disposable worker.
                        unsafe { countin_background_stretch() };
                        self.background = true;
                    }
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
pub struct Reader(Arc<Lease>, usize, usize, usize);
impl Reader {
    pub fn len(&self) -> usize {
        self.3
    }
    pub fn get(&self, at: i64) -> Stereo {
        let job = &self.0.0;
        if at as usize >= self.3 {
            return [0.; 2];
        }
        let i = at as usize + self.2;
        if i >= job.ready.load(Acquire) {
            return [0.; 2];
        }
        job.stereo(self.1, i)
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

// A control-side producer feeds interleaved soxr blocks into the same immutable
// pages as Signalsmith. Only readers own a Lease, so dropping a take cancels work.
#[pyclass]
pub struct PageSink {
    shared: Arc<Shared>,
    pending: Vec<Vec<f32>>,
}
#[pymethods]
impl PageSink {
    // Called from a preparation thread. Scoped workers borrow the immutable
    // source for this call only. PortAudio sees only the final published pages.
    #[allow(clippy::too_many_arguments)]
    fn pump(
        &mut self,
        py: Python<'_>,
        audio: Vec<Samples<'_>>,
        sr: i32,
        semis: f32,
        pieces: Vec<Piece>,
        workers: usize,
        convert: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        let length = validate(&audio, sr, semis, &pieces, workers)?;
        let ch = self.shared.channels;
        if audio.len() != self.shared.tracks.len()
            || audio[0].as_array().ncols() != ch
            || self.shared.tracks.iter().any(|t| t.ready.load(Acquire) > 0)
            || !self.pending.iter().all(Vec::is_empty)
        {
            return Err(PyValueError::new_err("invalid studio lanes"));
        }
        let inputs = audio
            .iter()
            .map(|a| a.as_slice())
            .collect::<Result<Vec<_>, _>>()?;
        let source = Shared::allocate(ch, sr as usize, length, inputs.len(), workers);
        source.background_at.store(sr as usize, Release);
        let last = inputs.len() - 1;
        std::thread::scope(|scope| -> PyResult<()> {
            let mut queues = Vec::new();
            for (lane, &samples) in inputs.iter().enumerate() {
                let (tx, rx) = std::sync::mpsc::sync_channel(4);
                queues.push(rx);
                let inputs = &inputs;
                let job = &source;
                let regions = &pieces;
                std::thread::Builder::new()
                    .name("countin-stage".into())
                    .spawn_scoped(scope, move || {
                        let residual;
                        let data = if lane == last && lane > 0 {
                            residual = combine(samples, &inputs[..last], true);
                            &residual[..]
                        } else {
                            samples
                        };
                        let mut w = Writer::new(job, lane, Some(tx));
                        if !w.render(data, sr, semis, regions) {
                            job.stop();
                        }
                    })?;
            }
            // Drain one page from every lane before converting. The residual
            // must be recombined in the original order before sample-rate conversion.
            for offset in (0..length).step_by(PAGE) {
                if self.cancelled() {
                    source.stop();
                    return Ok(());
                }
                let mut pages: Vec<Vec<f32>> = {
                    let q = &mut queues;
                    py.detach(move || q.iter().map(|r| r.recv()).collect::<Result<_, _>>())
                }
                .map_err(|_| PyRuntimeError::new_err("incomplete studio render"))?;
                let mut base = pages.pop().unwrap();
                for stem in &pages {
                    for (x, y) in base.iter_mut().zip(stem) {
                        *x += y;
                    }
                }
                for (lane, page) in std::iter::once(base).chain(pages).enumerate() {
                    let block = Array2::from_shape_vec((PAGE.min(length - offset), ch), page)
                        .map_err(|_| PyRuntimeError::new_err("invalid page"))?
                        .into_pyarray(py);
                    let out = convert.call1((lane, block, offset + PAGE >= length))?;
                    self.push(lane, out.extract()?)?;
                }
            }
            if self.shared.ready.load(Acquire) != self.shared.length {
                return Err(PyRuntimeError::new_err("incomplete device-rate audio"));
            }
            Ok(())
        })
    }

    #[getter]
    fn cancelled(&self) -> bool {
        self.shared.stopped.load(Acquire)
    }

    fn push(&mut self, lane: usize, pcm: Samples<'_>) -> PyResult<()> {
        let job = &self.shared;
        let a = pcm.as_array();
        let ch = job.channels;
        let track = job
            .tracks
            .get(lane)
            .ok_or_else(|| PyValueError::new_err("invalid lane"))?;
        let mut at = track.ready.load(Acquire);
        let buf = &mut self.pending[lane];
        if a.ncols() != ch || a.nrows() + buf.len() / ch > job.length - at {
            return Err(PyValueError::new_err("invalid converted audio"));
        }
        let mut rest = pcm.as_slice()?;
        while !rest.is_empty() {
            let size = PAGE.min(job.length - at) * ch;
            let n = rest.len().min(size - buf.len());
            buf.extend_from_slice(&rest[..n]);
            rest = &rest[n..];
            if buf.len() == size {
                track.pages[at / PAGE]
                    .set(std::mem::take(buf))
                    .map_err(|_| PyRuntimeError::new_err("page published twice"))?;
                at += size / ch;
                track.ready.store(at, Release);
            }
        }
        let _lock = job.gate.lock().unwrap();
        job.ready.store(
            job.tracks
                .iter()
                .map(|t| t.ready.load(Acquire))
                .min()
                .unwrap(),
            Release,
        );
        job.changed.notify_all();
        Ok(())
    }
}
impl Drop for PageSink {
    fn drop(&mut self) {
        if self.shared.ready.load(Acquire) < self.shared.length {
            self.shared.stop();
        }
    }
}

#[pymethods]
impl Stretch {
    #[staticmethod]
    fn converted(
        channels: usize,
        rate: usize,
        frames: usize,
        lanes: usize,
    ) -> PyResult<(Self, PageSink)> {
        if !(1..=2).contains(&channels)
            || !(1000..=384000).contains(&rate)
            || !(1..=i32::MAX as usize).contains(&frames)
            || !(1..=16).contains(&lanes)
        {
            return Err(PyValueError::new_err("invalid conversion plan"));
        }
        let shared = Shared::allocate(channels, rate, frames, lanes, 1);
        Ok((
            Self(Arc::new(Lease(shared.clone()))),
            PageSink {
                shared,
                pending: vec![Vec::new(); lanes],
            },
        ))
    }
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
        let shape = audio
            .first()
            .ok_or_else(|| PyValueError::new_err("empty audio"))?
            .as_array()
            .dim();
        let length = validate(&audio, sr, semis, &pieces, workers)?;
        // Copy large contiguous inputs in bounded groups while still borrowing
        // them from NumPy. Detached producers only receive owned data.
        let mut prepared = Vec::new();
        if subtract_stems && shape.0 >= sr as usize * 5 && workers > 1 {
            let inputs = audio
                .iter()
                .map(|s| s.as_slice())
                .collect::<Result<Vec<_>, _>>()?;
            let last = inputs.len() - 1;
            py.detach(|| {
                let width = workers.min(6);
                for group in (0..inputs.len()).step_by(width) {
                    std::thread::scope(|scope| {
                        let pending: Vec<_> = (group..(group + width).min(inputs.len()))
                            .map(|i| {
                                scope.spawn({
                                    let lanes = &inputs;
                                    move || {
                                        if i == last {
                                            combine(lanes[i], &lanes[..i], true)
                                        } else {
                                            lanes[i].to_vec()
                                        }
                                    }
                                })
                            })
                            .collect();
                        for task in pending {
                            prepared.push(task.join().unwrap());
                        }
                    });
                }
            });
        }
        let mut owned = prepared.into_iter();
        let shared = Shared::allocate(shape.1, sr as usize, length, audio.len(), workers);
        let lease = Arc::new(Lease(shared.clone()));
        for (lane, source) in audio.iter().enumerate() {
            let view = source.as_array();
            let data = if let Some(lane) = owned.next() {
                lane
            } else if subtract_stems && lane + 1 == audio.len() {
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
                        let mut writer = Writer::new(&job, lane, None);
                        writer.render(&data, sr, semis, &regions)
                    });
                    if !matches!(result, Ok(true)) {
                        job.stop()
                    }
                })?;
        }
        Ok(Self(lease))
    }
    fn background(&self) {
        self.0.0.background_at.store(0, Release);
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
        // Measure production across all lanes before committing to a short lead.
        // Slow producers retain the original buffer and end-of-song safety check.
        let probe = cursor
            .saturating_add((job.rate / 5).max(PAGE))
            .min(job.length);
        if !self.wait(py, probe)? {
            return Ok(false);
        }
        let ready = self.ready()?;
        if ready == job.length
            || ready as f64 >= 4.0 * job.started.elapsed().as_secs_f64() * job.rate as f64
        {
            // Leave a full second of audio ahead before demoting producers.
            job.background_at
                .store(cursor.saturating_add(job.rate), Release);
            return Ok(true);
        }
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
    #[pyo3(signature=(lane, start=0, end=None))]
    fn clip(&self, lane: usize, start: usize, end: Option<usize>) -> PyResult<Clip> {
        let end = end.unwrap_or(self.0.0.length);
        if start > end || end > self.0.0.length {
            return Err(PyValueError::new_err("invalid clip bounds"));
        }
        if lane > self.0.0.tracks.len() {
            return Err(PyValueError::new_err("unknown lane"));
        }
        Ok(Clip::stream(Reader(
            self.0.clone(),
            lane,
            start,
            end - start,
        )))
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
            let mut dst = Vec::with_capacity((end - start) * job.channels);
            let mut pos = start;
            while pos < end {
                let stop = end.min((pos / PAGE + 1) * PAGE);
                let from = (pos % PAGE) * job.channels;
                let range = from..from + (stop - pos) * job.channels;
                let source =
                    |i: usize| &job.tracks[i].pages[pos / PAGE].get().unwrap()[range.clone()];
                let base = dst.len();
                dst.extend_from_slice(source(lane.min(job.tracks.len() - 1)));
                if lane == job.tracks.len() {
                    for i in 0..job.tracks.len() - 1 {
                        for (v, x) in dst[base..].iter_mut().zip(source(i)) {
                            *v += *x;
                        }
                    }
                }
                pos = stop;
            }
            Array2::from_shape_vec((end - start, job.channels), dst).unwrap()
        });
        Ok(data.into_pyarray(py))
    }
}
