//! Immutable PCM and preallocated DSP plans. Built on the control thread.
//! No Python object, borrowed NumPy buffer or destructor on the render path.
use crate::{C, Plan, Samples};
use pyo3::{exceptions::PyValueError, prelude::*};
use std::sync::Arc;

pub type Stereo = [f32; 2];

#[pyclass(frozen)]
#[derive(Clone)]
pub struct Clip(Source);
#[derive(Clone)]
enum Source {
    Pcm(Arc<Vec<Stereo>>),
    Streaming(crate::stretch::Reader),
}
#[pymethods]
impl Clip {
    #[new]
    fn new(py: Python<'_>, data: Samples) -> PyResult<Self> {
        let a = data.as_array();
        if a.ncols() == 0 {
            return Err(PyValueError::new_err("empty channels"));
        }
        let x = py.detach(|| {
            if a.ncols() == 2 {
                if let Some(stereo) = a.as_slice() {
                    return stereo.as_chunks::<2>().0.to_vec();
                }
            }
            a.rows()
                .into_iter()
                .map(|r| [r[0], r[r.len() - 1]])
                .collect()
        });
        Ok(Self(Source::Pcm(Arc::new(x))))
    }
}
impl Clip {
    pub fn stream(reader: crate::stretch::Reader) -> Self {
        Self(Source::Streaming(reader))
    }
    pub fn len(&self) -> usize {
        match &self.0 {
            Source::Pcm(x) => x.len(),
            Source::Streaming(x) => x.len(),
        }
    }
    pub fn get(&self, at: i64) -> Stereo {
        match &self.0 {
            Source::Pcm(x) => x.get(at as usize).copied().unwrap_or_default(),
            Source::Streaming(x) => x.get(at),
        }
    }
}

// Uniform partitioned convolution. A long low-frequency band must not
// occasionally run a 131072-point FFT in a 128-frame callback. Advance by
// one hop, retaining preceding spectra, even for EQ feeding a second EQ.
const HOP: usize = 1024;
struct Eq {
    plan: Plan,
    response: Vec<Vec<C>>,
    inputs: Vec<[Vec<C>; 2]>,
    right: i64,
    begin: i64,
    head: usize,
    history: Vec<Stereo>,
    output: Vec<Stereo>,
}
impl Eq {
    fn new(h: &[f64], left: usize) -> PyResult<Self> {
        if h.is_empty() || h.len() > 65537 || left >= h.len() || !h.iter().all(|x| x.is_finite()) {
            return Err(PyValueError::new_err("invalid impulse"));
        }
        let mut plan = Plan::new(2 * HOP);
        let mut response = Vec::new();
        for chunk in h.chunks(HOP) {
            plan.time.fill(0.);
            plan.time[..chunk.len()].copy_from_slice(chunk);
            plan.fft();
            response.push(plan.bins.clone());
        }
        let inputs = vec![[plan.bins.clone(), plan.bins.clone()]; response.len()];
        let history = vec![[0.; 2]; (response.len() + 1) * HOP];
        Ok(Self {
            plan,
            response,
            inputs,
            right: (h.len() - 1 - left) as i64,
            begin: i64::MIN / 2,
            head: 0,
            history,
            output: vec![[0.; 2]; HOP],
        })
    }
    fn sample(&mut self, at: i64, mut source: impl FnMut(i64) -> Stereo) -> Stereo {
        let hop = HOP as i64;
        let start = at.div_euclid(hop) * hop;
        if start != self.begin {
            let count = self.response.len();
            let steps = (start - self.begin) / hop;
            // Exactly one history length still shares the boundary block.
            // This includes every consecutive hop of a single-partition EQ.
            let reset = steps <= 0 || steps > count as i64;
            let hops = if reset { count } else { steps as usize };
            let p = &mut self.plan;
            // Feed the master in increasing source order. Read the shared half
            // of each pair only once, including when a stem EQ is nested.
            let first = start + self.right - hops as i64 * hop;
            if reset {
                for (i, dst) in self.history[..HOP].iter_mut().enumerate() {
                    *dst = source(first + i as i64);
                }
            } else {
                self.history.copy_within(hops * HOP.., 0);
            }
            let base = (count - hops) * HOP;
            for (i, dst) in self.history[base + HOP..].iter_mut().enumerate() {
                *dst = source(first + hop + i as i64);
            }
            for j in 0..hops {
                self.head = (self.head + 1) % count;
                let from = base + j * HOP;
                for c in 0..2 {
                    for (val, x) in p.time.iter_mut().zip(&self.history[from..]) {
                        *val = x[c] as f64
                    }
                    p.fft();
                    self.inputs[self.head][c].copy_from_slice(&p.bins);
                }
            }
            self.begin = start;
            for c in 0..2 {
                p.bins.fill(C::default());
                for (j, h) in self.response.iter().enumerate() {
                    let x = &self.inputs[(self.head + count - j) % count][c];
                    for ((v, a), b) in p.bins.iter_mut().zip(x).zip(h) {
                        *v += *a * *b
                    }
                }
                p.ifft();
                for (dst, x) in self.output.iter_mut().zip(&p.time[HOP..]) {
                    dst[c] = (*x / (2 * HOP) as f64) as f32
                }
            }
        }
        self.output[(at - self.begin) as usize]
    }
    fn dry(&self, at: i64) -> Stereo {
        self.history
            [(at - self.begin - self.right + self.response.len() as i64 * HOP as i64) as usize]
    }
}
struct Lane {
    clip: Clip,
    at: i64,
    gain: Stereo,
    subtract: bool,
    filter: Option<Eq>,
}
impl Lane {
    fn sample(&mut self, i: i64) -> Stereo {
        let index = i - self.at;
        if index < 0 || index >= self.clip.len() as i64 {
            return [0.; 2];
        }
        let raw = self.clip.get(index);
        let value = if let Some(eq) = &mut self.filter {
            eq.sample(index, |s| self.clip.get(s))
        } else {
            raw
        };
        std::array::from_fn(|c| value[c] * self.gain[c] - if self.subtract { raw[c] } else { 0. })
    }
}
fn sum(lanes: &mut [Lane], i: i64, n: i64) -> Stereo {
    let mut out = [0.; 2];
    if i >= 0 && i < n {
        for lane in lanes {
            let x = lane.sample(i);
            for c in 0..2 {
                out[c] += x[c]
            }
        }
    }
    out
}

#[derive(Default, Clone, Copy)]
pub struct Frame {
    pub dry: Stereo,
    pub music: Stereo,
    pub click: Stereo,
    pub mine: Stereo,
    pub send: f32,
}

#[derive(Default)]
pub struct Mix {
    tracks: Vec<Lane>,
    after: Vec<Lane>,
    guitar: Vec<Lane>,
    send: Vec<Lane>,
    master: Option<Eq>,
    events: Vec<(i64, Clip, bool)>,
    tail: i64,
    pub gain: Stereo,
    pub click: Stereo,
    pub span: i64,
    pub repeat: i64,
    pub intro: Option<Clip>,
    pub pulse: Option<(f64, f64, Clip)>,
}
impl Mix {
    // With no master processing or side lanes the scope and output are identical.
    pub fn music_only(&self) -> bool {
        self.master.is_none()
            && self.gain == [1.; 2]
            && self.after.is_empty()
            && self.guitar.is_empty()
            && self.events.is_empty()
            && self.send.is_empty()
    }
    pub fn frame(&mut self, pos: i64, initial: bool) -> Frame {
        if pos < 0 {
            return Frame::default();
        }
        let i = if pos >= self.span {
            self.repeat + (pos - self.repeat) % (self.span - self.repeat)
        } else {
            pos
        };
        if self.music_only() && self.pulse.is_none() {
            let music = sum(&mut self.tracks, i, self.span);
            return Frame {
                music,
                dry: music,
                ..Frame::default()
            };
        }
        let mut music = if let Some(eq) = &mut self.master {
            eq.sample(i, |s| sum(&mut self.tracks, s, self.span))
        } else {
            sum(&mut self.tracks, i, self.span)
        };
        let dry = self.master.as_ref().map_or(music, |eq| eq.dry(i));
        if self.after.is_empty()
            && self.events.is_empty()
            && self.guitar.is_empty()
            && self.send.is_empty()
        {
            return Frame {
                dry,
                music: [music[0] * self.gain[0], music[1] * self.gain[1]],
                ..Frame::default()
            };
        }
        let extra = sum(&mut self.after, i, self.span);
        for c in 0..2 {
            music[c] = music[c] * self.gain[c] + extra[c]
        }
        let mut click = [0.; 2];
        let first = self.events.partition_point(|e| e.0 <= i - self.tail);
        for (offset, clip, once) in self.events[first..].iter() {
            if *offset > i {
                break;
            }
            if initial || !*once {
                let hit = clip.get(i - offset);
                for c in 0..2 {
                    click[c] += hit[c] * self.click[c]
                }
            }
        }
        Frame {
            dry,
            music,
            click,
            mine: sum(&mut self.guitar, i, self.span),
            send: sum(&mut self.send, i, self.span)[0],
        }
    }
}

#[pyclass]
pub struct MixPlan(pub Option<Mix>);
#[pymethods]
impl MixPlan {
    #[new]
    fn new(span: i64, repeat: i64, gain: Stereo, click: Stereo) -> PyResult<Self> {
        if span <= 0 || repeat < 0 || repeat >= span {
            return Err(PyValueError::new_err("invalid mix span"));
        }
        Ok(Self(Some(Mix {
            span,
            repeat,
            gain,
            click,
            ..Default::default()
        })))
    }
    #[pyo3(signature=(bus,clip,offset,gain,subtract=false,kernel=None))]
    fn add(
        &mut self,
        bus: &str,
        clip: &Clip,
        offset: i64,
        gain: Stereo,
        subtract: bool,
        kernel: Option<(Vec<f64>, usize)>,
    ) -> PyResult<()> {
        let m = self.get()?;
        let dest = match bus {
            "music" => &mut m.tracks,
            "post" => &mut m.after,
            "guitar" => &mut m.guitar,
            "send" => &mut m.send,
            _ => return Err(PyValueError::new_err("invalid mix lane")),
        };
        let filter = kernel.map(|(h, left)| Eq::new(&h, left)).transpose()?;
        dest.push(Lane {
            clip: clip.clone(),
            at: offset,
            gain,
            subtract,
            filter,
        });
        Ok(())
    }
    fn master(&mut self, h: Vec<f64>) -> PyResult<()> {
        self.get()?.master = Some(Eq::new(&h, h.len() / 2)?);
        Ok(())
    }
    fn hit(&mut self, at: i64, clip: &Clip, once: bool) -> PyResult<()> {
        let m = self.get()?;
        m.events.push((at, clip.clone(), once));
        m.tail = m.tail.max(clip.len() as i64);
        Ok(())
    }
    fn intro(&mut self, clip: &Clip) -> PyResult<()> {
        self.get()?.intro = Some(clip.clone());
        Ok(())
    }
    fn pulse(&mut self, first: f64, period: f64, clip: &Clip) -> PyResult<()> {
        if !first.is_finite() || !period.is_finite() || period < 1. {
            return Err(PyValueError::new_err("invalid pulse"));
        }
        self.get()?.pulse = Some((first, period, clip.clone()));
        Ok(())
    }
}
impl MixPlan {
    fn get(&mut self) -> PyResult<&mut Mix> {
        self.0
            .as_mut()
            .ok_or_else(|| PyValueError::new_err("mix already submitted"))
    }
    pub fn take(&mut self) -> PyResult<Mix> {
        self.get()?.events.sort_by_key(|e| e.0);
        Ok(self.0.take().unwrap())
    }
}

// Reuse the device's lane/EQ state also for a file. Keep the right edge of
// each block until all samples of a hit are available for one gain decision.
#[pyclass]
pub struct Offline {
    mix: Mix,
    hits: Vec<(i64, Clip, bool)>,
    next: usize,
    pos: i64,
    pending: Vec<Stereo>,
    click: Vec<f32>,
    channels: usize,
    split: bool,
    ceiling: f32,
    floor: f32,
    #[pyo3(get)]
    clipped: usize,
}

#[pymethods]
impl Offline {
    #[new]
    fn new(
        plan: &mut MixPlan,
        channels: usize,
        split: bool,
        ceiling: f32,
        floor: f32,
    ) -> PyResult<Self> {
        if !(1..=2).contains(&channels) || !(0.0..=1.0).contains(&floor) {
            return Err(PyValueError::new_err("invalid file mix"));
        }
        let mut mix = plan.take()?;
        let hits = std::mem::take(&mut mix.events);
        Ok(Self {
            mix,
            hits,
            next: 0,
            pos: 0,
            pending: Vec::new(),
            click: Vec::new(),
            channels,
            split,
            ceiling,
            floor,
            clipped: 0,
        })
    }

    fn read<'py>(&mut self, py: Python<'py>, frames: usize) -> PyResult<crate::Audio<'py>> {
        use numpy::IntoPyArray;
        if frames == 0 || frames > 1048576 || frames as i64 > self.mix.span - self.pos {
            return Err(PyValueError::new_err("file block outside mix"));
        }
        let data = py.detach(|| self.render(frames));
        Ok(data.into_pyarray(py))
    }
}

impl Offline {
    fn render(&mut self, n: usize) -> numpy::ndarray::Array2<f32> {
        let end = self.pos + n as i64;
        let start = self.next;
        self.pending.reserve(n.saturating_sub(self.pending.len()));
        let mut until = end;
        while let Some((at, clip, _)) = self.hits.get(self.next) {
            if *at >= end {
                break;
            }
            until = until.max(at.saturating_add(clip.len() as i64).min(self.mix.span));
            self.next += 1;
        }
        for pos in (self.pos + self.pending.len() as i64)..until {
            self.pending.push(self.mix.frame(pos, true).music);
        }
        if self.split {
            self.click.resize(self.pending.len(), 0.);
        }
        for (at, clip, _) in &self.hits[start..self.next] {
            let offset = at.saturating_sub(self.pos);
            let skip = offset.saturating_neg().max(0) as usize;
            let first = offset.max(0) as usize;
            let count = clip
                .len()
                .saturating_sub(skip)
                .min(self.pending.len() - first);
            let target = &mut self.pending[first..first + count];
            if self.split {
                for (j, x) in self.click[first..first + count].iter_mut().enumerate() {
                    *x += clip.get((skip + j) as i64)[0] * self.mix.click[0];
                }
                continue;
            }
            let mut scale = 1f32;
            if self.floor < 1. {
                for (j, row) in target.iter().enumerate() {
                    let mono = clip.get((skip + j) as i64)[0];
                    for (v, gain) in row[..self.channels].iter().zip(self.mix.click) {
                        let x = mono * gain;
                        if x != 0. && (v + x).abs() > self.ceiling {
                            let room = self.ceiling - v * x.signum();
                            scale = scale.min((room / x.abs()).max(self.floor));
                        }
                    }
                }
            }
            for (j, row) in target.iter_mut().enumerate() {
                let mono = clip.get((skip + j) as i64)[0];
                for (v, gain) in row[..self.channels].iter_mut().zip(self.mix.click) {
                    let before = v.abs();
                    *v += mono * gain * scale;
                    if before <= 1. && v.abs() > 1. {
                        self.clipped += 1;
                    }
                }
            }
        }
        let cols = if self.split { 2 } else { self.channels };
        let out = if self.split {
            let mut data = Vec::with_capacity(n * 2);
            for (click, row) in self.click.drain(..n).zip(self.pending.drain(..n)) {
                data.extend([click, (row[0] + row[1]) * 0.5]);
            }
            data
        } else if cols == 2 {
            let data = self.pending[..n].as_flattened().to_vec();
            self.pending.drain(..n);
            data
        } else {
            self.pending.drain(..n).map(|row| row[0]).collect()
        };
        self.pos = end;
        numpy::ndarray::Array2::from_shape_vec((n, cols), out).unwrap()
    }
}
