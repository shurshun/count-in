//! PortAudio callback. The UI can replace a pending snapshot, never the graph
//! in use. Ownership passes back to the UI for destruction off the device thread.
use crate::{
    C, Plan,
    scene::{Frame, Mix, MixPlan, Stereo},
};
use numpy::PyReadwriteArray2;
use pyo3::{exceptions::PyValueError, prelude::*};
use std::{
    ffi::{c_int, c_ulong, c_void},
    ptr,
    sync::{
        Arc, Mutex,
        atomic::{
            AtomicPtr, AtomicU32, AtomicU64,
            Ordering::{AcqRel, Acquire, Relaxed, Release},
        },
    },
    time::Instant,
};

#[repr(C)]
struct Times {
    adc: f64,
    now: f64,
    dac: f64,
}

struct Storage {
    data: Vec<AtomicU32>,
    width: usize,
    written: AtomicU64,
}
#[pyclass(frozen)]
pub struct Tape(Arc<Storage>);
#[pymethods]
impl Tape {
    #[new]
    fn new(rows: usize, width: usize) -> PyResult<Self> {
        if !(1..=128).contains(&width) || rows > 128_000_000 / width {
            return Err(PyValueError::new_err("invalid tape size"));
        }
        Ok(Self(Arc::new(Storage {
            width,
            written: 0.into(),
            data: (0..rows * width).map(|_| AtomicU32::new(0)).collect(),
        })))
    }
    fn read(&self, start: usize, mut dest: PyReadwriteArray2<f32>) -> PyResult<usize> {
        let tape = &self.0;
        let end = tape.written.load(Acquire) as usize;
        let mut x = dest.as_array_mut();
        if x.ncols() != tape.width || x.nrows() < end || start > end {
            return Err(PyValueError::new_err("invalid tape destination"));
        }
        for i in start..end {
            for c in 0..tape.width {
                x[[i, c]] = f32::from_bits(tape.data[i * tape.width + c].load(Relaxed))
            }
        }
        Ok(end)
    }
}
impl Storage {
    fn write_block(&self, first: i64, input: &[f32], stride: usize, ports: &[usize]) {
        if stride == 0 {
            return;
        }
        let skip = first.saturating_neg().max(0) as usize;
        let at = first.max(0) as usize;
        let count = (input.len() / stride)
            .saturating_sub(skip)
            .min((self.data.len() / self.width).saturating_sub(at));
        if count == 0 {
            return;
        }
        let target = &self.data[at * self.width..(at + count) * self.width];
        let source = &input[skip * stride..(skip + count) * stride];
        if self.width == stride && ports.iter().copied().eq(0..stride) {
            for (sample, value) in target.iter().zip(source) {
                sample.store(value.to_bits(), Relaxed);
            }
        } else {
            for (dst, x) in target
                .chunks_exact(self.width)
                .zip(source.chunks_exact(stride))
            {
                for (sample, &port) in dst.iter().zip(ports) {
                    sample.store(x[port].to_bits(), Relaxed);
                }
            }
        }
        // Publish once, after all channels of the block are visible to the UI.
        self.written.store((at + count) as u64, Release);
    }
}

// A short, phase-indexed windowed sinc when source and device clocks differ.
// Cache consecutive mixed frames so overlapping taps don't re-run the mixer.
const TAPS: usize = 32;
type Weights = Arc<[[f32; TAPS]]>;
struct Sampler {
    weights: Weights,
    cache: [Frame; TAPS * 2],
    end: i64,
    initial: bool,
}
impl Sampler {
    fn new(weights: Weights) -> Self {
        Self {
            weights,
            cache: [Frame::default(); TAPS * 2],
            end: i64::MIN,
            initial: true,
        }
    }
    fn coefficients(cutoff: f64) -> Weights {
        let mut weights = Vec::with_capacity(513);
        for phase in 0..=512 {
            let mut h = std::array::from_fn(|t| {
                let x = std::f64::consts::PI * (t as f64 - 15. - phase as f64 / 512.);
                let s = if x == 0. {
                    cutoff
                } else {
                    (x * cutoff).sin() / x
                };
                (s * (0.5 + 0.5 * (x / 16.).cos())) as f32
            });
            let sum = h.iter().sum::<f32>();
            for v in &mut h {
                *v /= sum
            }
            weights.push(h)
        }
        weights.into()
    }
    fn sample(&mut self, m: &mut Mix, pos: f64, initial: bool) -> Frame {
        let i = pos as i64;
        if self.weights.is_empty() {
            return m.frame(i, initial);
        }
        // Mirror the ring so the convolution always reads a contiguous window.
        // A loop wrap or a change of first-pass clicks invalidates the overlap.
        let first = i - 15;
        let end = first + TAPS as i64;
        let from = if self.initial == initial && (first..=end).contains(&self.end) {
            self.end
        } else {
            first
        };
        for at in from..end {
            let v = if (0..m.span).contains(&at) {
                m.frame(at, initial)
            } else {
                Frame::default()
            };
            let index = at.rem_euclid(TAPS as i64) as usize;
            self.cache[index] = v;
            self.cache[index + TAPS] = v;
        }
        self.end = end;
        self.initial = initial;
        let start = first.rem_euclid(TAPS as i64) as usize;
        let weights = &self.weights[(pos.fract() * 512.).round() as usize];
        let mut f = Frame::default();
        let taps = weights.iter().zip(&self.cache[start..start + TAPS]);
        if m.music_only() {
            for (&w, v) in taps {
                for c in 0..2 {
                    f.music[c] += w * v.music[c];
                }
            }
            f.dry = f.music;
            return f;
        }
        for (&w, v) in taps {
            for c in 0..2 {
                f.dry[c] += w * v.dry[c];
                f.music[c] += w * v.music[c];
                f.mine[c] += w * v.mine[c];
                f.click[c] += w * v.click[c]
            }
        }
        f
    }
}

// Causal Wet monitoring uses overlap-save on live input, with history carried
// across updates to the EQ or faders.
struct Monitor {
    fft: Plan,
    h: Vec<C>,
    history: Vec<Stereo>,
    filtered: Vec<Stereo>,
}
impl Monitor {
    fn new(kernel: Vec<f64>, frames: usize) -> Self {
        let n = (kernel.len() + frames).next_power_of_two();
        let mut fft = Plan::new(n);
        fft.time[..kernel.len()].copy_from_slice(&kernel);
        fft.fft();
        Self {
            h: fft.bins.clone(),
            fft,
            history: vec![[0.; 2]; n],
            filtered: vec![[0.; 2]; frames],
        }
    }
    fn run(&mut self, x: &[f32], stride: usize, ports: &[usize]) {
        let n = self.history.len();
        let count = self.filtered.len();
        self.history.copy_within(count.., 0);
        for (dst, src) in self.history[n - count..]
            .iter_mut()
            .zip(x.chunks_exact(stride))
        {
            *dst = [src[ports[0]], src[ports[ports.len() - 1]]]
        }
        for c in 0..2 {
            for (v, s) in self.fft.time.iter_mut().zip(&self.history) {
                *v = s[c] as f64
            }
            self.fft.fft();
            self.fft.apply(&self.h);
            for (dst, v) in self.filtered.iter_mut().zip(&self.fft.time[n - count..]) {
                dst[c] = (*v / n as f64) as f32
            }
        }
    }
}

#[derive(Clone, Copy, Default)]
struct Clock {
    pos: f64,
    played: f64,
    laps: u64,
    intro: Option<f64>,
    done: bool,
    initial: bool,
}
struct Graph {
    mix: Mix,
    sampler: Sampler,
    step: f64,
    length: i64,
    volume: f32,
    ports: Vec<usize>,
    ins: Vec<usize>,
    serial: u64,
    clock: Clock,
    anchor: Option<(i64, f64, bool)>,
    region: Option<(i64, i64)>,
    single: bool,
    finish: bool,
    reamp: bool,
    wet: bool,
    repeat: bool,
    wet_only: bool,
    trim: f64,
    tape: Option<Arc<Storage>>,
    probe: Option<(i64, Arc<Storage>)>,
    monitor: Option<Stereo>,
    filter: Option<Monitor>,
}
impl Graph {
    fn render(&mut self, k: usize, input: &[f32], origin: Option<i64>) -> Frame {
        let clock = &mut self.clock;
        let mut f = Frame::default();
        if clock.done {
            return f;
        }
        let pos = clock.pos as i64;
        if let Some(at) = clock.intro {
            if let Some(clip) = &self.mix.intro {
                let s = clip.get(at as i64);
                f.click = std::array::from_fn(|c| s[c] * self.mix.click[c]);
                clock.intro = (at + self.step < clip.len() as f64).then_some(at + self.step);
            } else {
                clock.intro = None
            }
        } else {
            let live = self.reamp && self.repeat && origin.is_none();
            if live || pos < origin.unwrap_or(0) + self.length {
                let at = if self.reamp {
                    clock.pos % self.length as f64
                } else {
                    clock.pos
                };
                f = self.sampler.sample(&mut self.mix, at, clock.initial);
            }
            if let Some(g) = self.monitor {
                let s = if let Some(eq) = &self.filter {
                    eq.filtered[k]
                } else {
                    [input[self.ins[0]], input[self.ins[self.ins.len() - 1]]]
                };
                f.mine = std::array::from_fn(|c| s[c] * g[c]);
            }
            clock.pos += self.step;
            if !self.finish {
                if let Some((lo, hi)) = self
                    .region
                    .filter(|&(_, hi)| pos < hi && clock.pos >= hi as f64)
                {
                    clock.laps += 1;
                    clock.initial = false;
                    if self.single {
                        clock.done = true;
                        clock.pos = hi as f64
                    } else {
                        clock.pos = lo as f64 + (clock.pos - hi as f64) % (hi - lo) as f64;
                        clock.intro = self.mix.intro.as_ref().map(|_| 0.);
                    }
                } else if clock.pos >= self.length as f64 {
                    clock.done = true;
                    clock.pos = self.length as f64
                }
            }
        }
        if let Some((first, period, hit)) = &self.mix.pulse {
            let mut j = ((clock.played - first) / period).floor() as i64 + 1;
            while j >= 0 {
                let i = clock.played as i64 - (first + j as f64 * period).round_ties_even() as i64;
                if i >= hit.len() as i64 {
                    break;
                }
                let v = hit.get(i);
                for c in 0..2 {
                    f.click[c] += v[c]
                }
                j -= 1;
            }
        }
        clock.played += self.step;
        for c in 0..2 {
            f.music[c] *= self.volume;
            f.mine[c] *= self.volume;
            f.click[c] *= self.volume
        }
        f
    }
}

#[derive(Default)]
struct Runtime {
    current: Option<Box<Graph>>,
    previous: Option<Box<Graph>>,
    fade: usize,
    total: usize,
    origin: Option<i64>,
    delay: Option<i64>,
    clip_until: [i64; 3],
    previous_start: Option<Instant>,
}
#[derive(Default)]
struct Status {
    seq: AtomicU64,
    values: [AtomicU64; 11],
    peaks: [AtomicU32; 7],
}

#[pyclass(frozen)]
pub struct DeviceCallback {
    pending: AtomicPtr<Graph>,
    retired: AtomicPtr<Graph>,
    rt: Mutex<Runtime>,
    // Only accessed by publish, never locked on the device thread.
    coefficients: Mutex<Option<(f64, Weights)>>,
    status: Status,
    frames: usize,
    inputs: usize,
    outputs: usize,
    rate: f64,
    budget_ns: u64,
    scope: Vec<[AtomicU32; 2]>,
    load: AtomicU64,
    calls: AtomicU64,
    late: AtomicU64,
    long_intervals: AtomicU64,
    max_interval_ns: AtomicU64,
    underflows: AtomicU64,
    overflows: AtomicU64,
    max_ns: AtomicU64,
    errors: AtomicU64,
}
// Each swap exclusively transfers one Box. The audio thread never frees a
// snapshot. Drop runs only after Pa_CloseStream has released userdata.
fn take(slot: &AtomicPtr<Graph>) -> Option<Box<Graph>> {
    let p = slot.swap(ptr::null_mut(), AcqRel);
    if p.is_null() {
        None
    } else {
        Some(unsafe { Box::from_raw(p) })
    }
}
impl Drop for DeviceCallback {
    fn drop(&mut self) {
        drop(take(&self.pending));
        drop(take(&self.retired))
    }
}

#[pymethods]
impl DeviceCallback {
    #[new]
    fn new(frames: usize, inputs: usize, outputs: usize, rate: f64) -> PyResult<Self> {
        if !(1..=8192).contains(&frames)
            || inputs > 128
            || !(1..=128).contains(&outputs)
            || !(1.0..=768000.).contains(&rate)
        {
            return Err(PyValueError::new_err("invalid device layout"));
        }
        Ok(Self {
            pending: AtomicPtr::default(),
            retired: AtomicPtr::default(),
            rt: Mutex::default(),
            coefficients: Mutex::default(),
            status: Status::default(),
            frames,
            inputs,
            outputs,
            rate,
            budget_ns: (frames as f64 * 1e9 / rate) as u64,
            scope: (0..8192).map(|_| [0.into(), 0.into()]).collect(),
            load: 0.into(),
            calls: 0.into(),
            late: 0.into(),
            long_intervals: 0.into(),
            max_interval_ns: 0.into(),
            underflows: 0.into(),
            overflows: 0.into(),
            max_ns: 0.into(),
            errors: 0.into(),
        })
    }
    fn address(&self) -> (usize, usize) {
        (callback as *const () as usize, self as *const Self as usize)
    }
    fn stats(&self) -> (u64, u64, u64, u64, u64, u64) {
        (
            self.calls.load(Acquire),
            self.late.load(Relaxed),
            self.underflows.load(Relaxed),
            self.overflows.load(Relaxed),
            self.max_ns.load(Relaxed),
            self.errors.load(Relaxed),
        )
    }
    // Start-to-start spacing includes driver batching and scheduler delays.
    // A long interval by itself is not a PortAudio underflow.
    fn intervals(&self) -> (u64, u64) {
        (
            self.long_intervals.load(Relaxed),
            self.max_interval_ns.load(Relaxed),
        )
    }
    fn cpu(&self) -> f64 {
        self.load.load(Relaxed) as f64 / self.budget_ns as f64
    }
    fn spectrum(&self, mut dest: PyReadwriteArray2<f32>) -> PyResult<()> {
        let mut x = dest.as_array_mut();
        if x.ncols() != 2 || x.nrows() > self.scope.len() {
            return Err(PyValueError::new_err("invalid scope dimensions"));
        }
        let end = self.calls.load(Acquire) as usize * self.frames;
        let start = end + self.scope.len() - x.nrows();
        for (i, mut row) in x.rows_mut().into_iter().enumerate() {
            let frame = &self.scope[(start + i) % self.scope.len()];
            for c in 0..2 {
                row[c] = f32::from_bits(frame[c].load(Relaxed))
            }
        }
        Ok(())
    }
    fn state(&self) -> ([i64; 11], [f32; 7]) {
        let s = &self.status;
        let values = loop {
            let n = s.seq.load(Acquire);
            if n % 2 == 1 {
                continue;
            }
            let a = std::array::from_fn(|i| s.values[i].load(Relaxed) as i64);
            std::sync::atomic::fence(Acquire);
            if n == s.seq.load(Relaxed) {
                break a;
            }
        };
        (
            values,
            std::array::from_fn(|i| f32::from_bits(s.peaks[i].load(Relaxed))),
        )
    }
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    #[pyo3(signature=(plan,length,source_rate,ports,volume,*,transport=(1,0,0,0,false),anchor=None,region=None,single=false,finish=false,ins=Vec::new(),trim=0.,reamp=false,wet=false,repeat=false,wet_only=false,tape=None,probe=None,monitor=None,filter=None))]
    fn publish(
        &self,
        py: Python<'_>,
        mut plan: PyRefMut<'_, MixPlan>,
        length: i64,
        source_rate: f64,
        ports: Vec<usize>,
        volume: f32,
        transport: (u64, i64, u64, u64, bool),
        anchor: Option<(i64, f64, bool)>,
        region: Option<(i64, i64)>,
        single: bool,
        finish: bool,
        ins: Vec<usize>,
        trim: f64,
        reamp: bool,
        wet: bool,
        repeat: bool,
        wet_only: bool,
        tape: Option<&Tape>,
        probe: Option<(i64, PyRef<'_, Tape>)>,
        monitor: Option<Stereo>,
        filter: Option<Vec<f64>>,
    ) -> PyResult<()> {
        let (serial, start, played, laps, intro) = transport;
        let step = source_rate / self.rate;
        if !(1..=i64::from(i32::MAX)).contains(&length)
            || !(0.01..=100.).contains(&step)
            || (finish && step != 1.)
            || (reamp && !finish)
            || (tape.is_some() && !finish)
            || !(1..=2).contains(&ports.len().saturating_sub(reamp as usize))
            || ports
                .iter()
                .enumerate()
                .any(|(i, &p)| p >= self.outputs || ports[..i].contains(&p))
            || ins.iter().any(|&p| p >= self.inputs)
            || (monitor.is_some() && ins.is_empty())
            || tape.is_some_and(|t| t.0.width != ins.len())
            || probe.as_ref().is_some_and(|(_, t)| t.0.width != ins.len())
            || region.is_some_and(|(a, b)| a < 0 || a >= b || b > length)
            || !volume.is_finite()
            || trim.abs() > 5000.
            || !trim.is_finite()
            || filter
                .as_ref()
                .is_some_and(|h| ins.is_empty() || h.len() > 8192)
            || anchor.is_some_and(|(_, r, _)| !r.is_finite() || r <= 0.)
        {
            return Err(PyValueError::new_err("invalid audio routing or transport"));
        }
        let mut mix = plan.take()?;
        // Prime expensive histories before publishing. Seeks and coefficient
        // changes leave the device rendering the previous snapshot throughout.
        py.detach(|| {
            let pos = if reamp {
                start.rem_euclid(length)
            } else {
                start.max(0)
            };
            // At unity rate there is no sinc history. Priming the preceding
            // hop would leave the first FFT of an aligned seek on the device.
            mix.frame(if step == 1. { pos } else { (pos - 15).max(0) }, true);
        });
        let clock = Clock {
            pos: start.max(0) as f64,
            played: played as f64,
            laps,
            intro: (intro && mix.intro.is_some()).then_some(0.),
            initial: true,
            done: false,
        };
        let weights = if step == 1. {
            Weights::default()
        } else {
            let cutoff = 0.96 / step.max(1.);
            let mut cached = self.coefficients.lock().unwrap();
            if cached.as_ref().is_none_or(|(key, _)| *key != cutoff) {
                *cached = Some((cutoff, Sampler::coefficients(cutoff)));
            }
            cached.as_ref().unwrap().1.clone()
        };
        let next = Box::new(Graph {
            mix,
            sampler: Sampler::new(weights),
            step,
            length,
            volume,
            ports,
            ins,
            serial,
            clock,
            anchor,
            region,
            single,
            finish,
            reamp,
            wet,
            repeat,
            wet_only,
            trim,
            tape: tape.map(|t| t.0.clone()),
            probe: probe.map(|(s, t)| (s, t.0.clone())),
            monitor,
            filter: filter.map(|h| Monitor::new(h, self.frames)),
        });
        drop(take(&self.retired));
        let stale = self.pending.swap(Box::into_raw(next), AcqRel);
        if !stale.is_null() {
            drop(unsafe { Box::from_raw(stale) })
        }
        Ok(())
    }
    fn collect(&self) {
        drop(take(&self.retired))
    }
}

impl DeviceCallback {
    fn process(
        &self,
        samples: &[f32],
        out: &mut [f32],
        times: &Times,
        start: Instant,
    ) -> Option<bool> {
        // Only PortAudio touches this state. Reject reentrant callbacks immediately.
        let mut guard = self.rt.try_lock().ok()?;
        let r = &mut *guard;
        if let Some(previous) = r.previous_start.replace(start) {
            let interval = start.saturating_duration_since(previous).as_nanos() as u64;
            if interval > self.max_interval_ns.load(Relaxed) {
                self.max_interval_ns.store(interval, Relaxed);
            }
            if interval >= self.budget_ns.saturating_mul(2) {
                self.long_intervals.fetch_add(1, Relaxed);
            }
        }
        if r.previous.is_none() && self.retired.load(Acquire).is_null() {
            if let Some(mut next) = take(&self.pending) {
                if let Some(old) = r.current.take() {
                    let mut fade = 0;
                    if next.serial == old.serial {
                        next.clock = old.clock;
                        if next.mix.intro.is_none() {
                            next.clock.intro = None
                        }
                        fade = self.frames.min(256);
                    } else if let Some((base, ratio, continuous)) = next.anchor {
                        next.clock.pos = ((next.clock.pos + (old.clock.pos - base as f64) * ratio)
                            .round())
                        .clamp(0., next.length as f64);
                        next.clock.played = old.clock.played;
                        // Exact continuation of an immutable prefix already
                        // matches sample for sample; no double render needed.
                        if !continuous {
                            fade = (self.rate * 0.035) as usize;
                        }
                    }
                    if let (Some(a), Some(b)) = (&old.filter, &mut next.filter) {
                        if a.history.len() == b.history.len() {
                            b.history.copy_from_slice(&a.history)
                        }
                    }
                    r.previous = Some(old);
                    r.fade = fade;
                    r.total = fade;
                }
                r.current = Some(next);
            }
        }
        let g = r.current.as_mut()?;
        let delay = *r.delay.get_or_insert_with(|| {
            if g.ins.is_empty() {
                0
            } else {
                (((times.dac - times.adc).clamp(0., 1.) + g.trim / 1000.) * self.rate)
                    .round_ties_even() as i64
            }
        });
        let pos = g.clock.pos as i64;
        if g.tape.is_some() && r.origin.is_none() {
            r.origin = Some(if g.reamp {
                ((pos + g.length - 1) / g.length) * g.length
            } else {
                0
            })
        }
        if let Some(eq) = &mut g.filter {
            eq.run(samples, self.inputs, &g.ins)
        }
        if r.fade > 0 {
            if let Some(old) = &mut r.previous {
                if let Some(eq) = &mut old.filter {
                    eq.run(samples, self.inputs, &old.ins)
                }
            }
        }
        let mut peaks = [0f32; 7];
        let mut bad = false;
        let mut clean = |v: f32| {
            if v.is_finite() {
                v.clamp(-1., 1.)
            } else {
                bad = true;
                0.
            }
        };
        if let (Some(t), Some(start)) = (&g.tape, r.origin) {
            t.write_block(pos - start, samples, self.inputs, &g.ins);
        }
        if g.wet {
            if let Some((start, t)) = &g.probe {
                t.write_block(
                    pos.saturating_sub(*start).saturating_sub(delay),
                    samples,
                    self.inputs,
                    &g.ins,
                );
            }
        }
        out.fill(0.);
        let scope = self.calls.load(Relaxed) as usize * self.frames;
        for (k, y) in out.chunks_exact_mut(self.outputs).enumerate() {
            let x = &samples[k * self.inputs..(k + 1) * self.inputs];
            let mut f = g.render(k, x, r.origin);
            if r.fade > 0 {
                let old = r.previous.as_mut()?.render(k, x, r.origin);
                let blend = |v: f32, u: f32| {
                    v + (u - v) * (r.fade - 1) as f32 / r.total.saturating_sub(1).max(1) as f32
                };
                for c in 0..2 {
                    f.music[c] = blend(f.music[c], old.music[c]);
                    f.click[c] = blend(f.click[c], old.click[c]);
                    f.mine[c] = blend(f.mine[c], old.mine[c]);
                }
                if g.wet && r.previous.as_ref()?.wet {
                    f.send = blend(f.send, old.send)
                }
                r.fade -= 1;
            }
            let main = &g.ports[..g.ports.len() - g.reamp as usize];
            if g.reamp {
                y[g.ports[main.len()]] = clean(f.send);
                peaks[0] = peaks[0].max(f.send.abs());
            }
            for (c, &port) in g.ins.iter().enumerate() {
                let bin = usize::from(g.reamp || g.wet_only || c != 0);
                peaks[bin] = peaks[bin].max(x[port].abs());
            }
            if !g.finish {
                let dst = &self.scope[(scope + k) % self.scope.len()];
                for c in 0..2 {
                    dst[c].store(f.dry[c].to_bits(), Relaxed)
                }
            }
            let mut s = [0.; 2];
            for c in 0..2 {
                s[c] = f.music[c] + f.mine[c] + f.click[c];
                peaks[2 + c] = peaks[2 + c].max(s[c].abs());
                peaks[4 + c] = peaks[4 + c].max(f.mine[c].abs());
                peaks[6] = peaks[6].max(f.click[c].abs());
            }
            if main.len() == 1 {
                y[main[0]] = clean((s[0] + s[1]) * 0.5)
            } else {
                y[main[0]] = clean(s[0]);
                y[main[1]] = clean(s[1])
            }
        }
        if r.fade == 0 {
            if let Some(old) = r.previous.take() {
                self.retired.store(Box::into_raw(old), Release)
            }
        }
        if bad {
            self.errors.fetch_add(1, Relaxed);
        }
        let end = g.clock.pos as i64;
        if g.finish && (!g.reamp || !g.repeat || r.origin.is_some()) {
            let tail = if g.tape.is_some() || g.wet {
                delay.max(0)
            } else {
                0
            };
            g.clock.done = end >= r.origin.unwrap_or(0) + g.length + tail;
        }
        let mut clipped = 0;
        for (c, v) in [peaks[0], peaks[1], peaks[2].max(peaks[3])]
            .into_iter()
            .enumerate()
        {
            if v >= 1. {
                r.clip_until[c] = end + self.rate as i64
            }
            if end < r.clip_until[c] {
                clipped |= 1 << c
            }
        }
        let s = &self.status;
        s.seq.fetch_add(1, AcqRel);
        for (slot, value) in s.values.iter().zip([
            g.serial as i64,
            end,
            g.clock.played as i64,
            g.clock.laps as i64,
            g.clock.done as i64,
            g.clock.intro.map_or(-1, |x| x as i64),
            delay,
            r.origin.unwrap_or(-1),
            clipped,
            (times.dac * 1e9) as i64,
            pos,
        ]) {
            slot.store(value as u64, Relaxed)
        }
        for (slot, value) in s.peaks.iter().zip(peaks) {
            slot.store(value.to_bits(), Relaxed)
        }
        s.seq.fetch_add(1, Release);
        Some(g.finish && g.clock.done)
    }
}
// SAFETY: the stream retains the frozen callback owner through Pa_CloseStream.
// The driver supplies disjoint buffers of the configured interleaved widths.
// No borrowed device memory escapes into Python. A renderer failure aborts
// instead of unwinding through PortAudio or replaying the preceding block.
unsafe extern "C" fn callback(
    input: *const c_void,
    output: *mut c_void,
    frames: c_ulong,
    times: *const Times,
    flags: c_ulong,
    userdata: *mut c_void,
) -> c_int {
    let start = Instant::now();
    let q = unsafe { &*userdata.cast::<DeviceCallback>() };
    if frames as usize != q.frames
        || output.is_null()
        || times.is_null()
        || (q.inputs != 0 && input.is_null())
    {
        q.errors.fetch_add(1, Relaxed);
        return 2; // paAbort
    }
    let out = unsafe { std::slice::from_raw_parts_mut(output.cast::<f32>(), q.frames * q.outputs) };
    let samples = if q.inputs == 0 {
        &[]
    } else {
        unsafe { std::slice::from_raw_parts(input.cast::<f32>(), q.frames * q.inputs) }
    };
    let t = unsafe { &*times };
    if flags & 4 != 0 {
        q.underflows.fetch_add(1, Relaxed);
    }
    if flags & 2 != 0 {
        q.overflows.fetch_add(1, Relaxed);
    }
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        q.process(samples, out, t, start)
    }));
    let elapsed = start.elapsed().as_nanos() as u64;
    q.load
        .store((q.load.load(Relaxed) * 19 + elapsed) / 20, Relaxed);
    q.max_ns.fetch_max(elapsed, Relaxed);
    q.calls.fetch_add(1, Release);
    if elapsed > q.budget_ns {
        q.late.fetch_add(1, Relaxed);
    }
    match result {
        Ok(Some(done)) => i32::from(done), // paContinue or paComplete
        _ => {
            out.fill(0.);
            q.errors.fetch_add(1, Relaxed);
            2
        }
    }
}
