//! Count-In's float32 audio engine for Python and NumPy.
use numpy::{
    IntoPyArray, PyArray1, PyArray2, PyReadonlyArray1, PyReadonlyArray2, PyReadwriteArray2,
    ndarray::{Array2, ArrayView2},
};
use pyo3::{exceptions::PyValueError, prelude::*};
use realfft::{ComplexToReal, RealFftPlanner, RealToComplex, num_complex::Complex64 as C};
use std::{cell::RefCell, collections::HashMap, sync::Arc};
mod analysis;
mod device;
mod mixer;
mod rhythm;
mod scene;
mod spectral;
mod stream;
mod stretch;

type Audio<'p> = Bound<'p, PyArray2<f32>>;
type Samples<'p> = PyReadonlyArray2<'p, f32>;
type Filter<'p> = PyReadonlyArray2<'p, C>;
type Bands = Vec<(String, f64, f64, f64)>;

struct Plan {
    forward: Arc<dyn RealToComplex<f64>>,
    inverse: Arc<dyn ComplexToReal<f64>>,
    time: Vec<f64>,
    bins: Vec<C>,
    scratch: Vec<C>,
}
impl Plan {
    fn new(n: usize) -> Self {
        let mut planner = RealFftPlanner::new();
        let forward = planner.plan_fft_forward(n);
        let inverse = planner.plan_fft_inverse(n);
        let scratch = vec![C::default(); forward.get_scratch_len().max(inverse.get_scratch_len())];
        Self {
            forward,
            inverse,
            time: vec![0.; n],
            bins: vec![C::default(); n / 2 + 1],
            scratch,
        }
    }
    fn fft(&mut self) {
        self.forward
            .process_with_scratch(&mut self.time, &mut self.bins, &mut self.scratch)
            .unwrap();
    }
    fn ifft(&mut self) {
        self.bins[0].im = 0.;
        self.bins.last_mut().unwrap().im = 0.;
        self.inverse
            .process_with_scratch(&mut self.bins, &mut self.time, &mut self.scratch)
            .unwrap();
    }
    fn load_channel(&mut self, x: ArrayView2<f32>, ch: usize) {
        if let Some(raw) = x.as_slice().filter(|_| x.ncols() == 2) {
            for (dst, pair) in self.time.iter_mut().zip(raw.as_chunks::<2>().0) {
                *dst = pair[ch] as f64;
            }
        } else {
            for (v, s) in self.time.iter_mut().zip(x.column(ch)) {
                *v = *s as f64;
            }
        }
        self.time[x.nrows()..].fill(0.);
    }
    fn apply(&mut self, filter: &[C]) {
        for (v, h) in self.bins.iter_mut().zip(filter) {
            *v *= *h;
        }
        self.ifft()
    }
    fn store(&self, y: &mut Array2<f32>, ch: usize, pos: usize) {
        let norm = 1. / self.time.len() as f64;
        for (v, t) in y.column_mut(ch).iter_mut().zip(&self.time[pos..]) {
            *v = (*t * norm) as f32;
        }
    }
}
// One reusable scratch area per FFT size per thread. No lock between editor and renderer.
thread_local! {static PLANS: RefCell<HashMap<usize, Plan>> = RefCell::default();}
fn run<T>(n: usize, work: impl FnOnce(&mut Plan) -> T) -> PyResult<T> {
    if !(2..=1 << 22).contains(&n) || !n.is_power_of_two() {
        return Err(PyValueError::new_err("invalid FFT size"));
    }
    Ok(PLANS.with_borrow_mut(|m| work(m.entry(n).or_insert_with(|| Plan::new(n)))))
}

fn magnitude(out: &mut [f64], freq: impl Fn(usize) -> f64, bands: &Bands) {
    out.fill(1.);
    for (kind, hz, db, q) in bands {
        let amp = 10f64.powf(db / 20.);
        let a = amp.sqrt();
        let shape = kind.as_str();
        for (i, y) in out.iter_mut().enumerate() {
            let x = freq(i) / hz;
            let xx = x * x;
            let z = (1. - xx).powi(2);
            let w = (x / q).powi(2);
            let r = match shape {
                "peaking" => (z + amp * w) / (z + w / amp),
                "lowshelf" | "highshelf" => {
                    let low = amp * ((a - xx).powi(2) + a * w) / ((1. - a * xx).powi(2) + a * w);
                    if shape == "highshelf" {
                        amp * amp / low
                    } else {
                        low
                    }
                }
                "highpass" => xx * xx / (z + w),
                "lowpass" => 1. / (z + w),
                "bandpass" => w / (z + w),
                _ => z / (z + w),
            };
            *y *= r.sqrt();
        }
    }
}
#[pyfunction]
fn response<'p>(
    py: Python<'p>,
    freq: PyReadonlyArray1<f64>,
    bands: Bands,
) -> PyResult<Bound<'p, PyArray1<f64>>> {
    let f = freq.as_slice()?;
    let mut res = vec![0.; f.len()];
    magnitude(&mut res, |i| f[i], &bands);
    Ok(res.into_pyarray(py))
}

#[pyfunction]
fn impulse(py: Python<'_>, sr: f64, bands: Bands, r: usize) -> PyResult<Bound<'_, PyArray1<f64>>> {
    if !(1..=32768).contains(&r) {
        return Err(PyValueError::new_err("radius"));
    }
    let n = (2 * r + 1).next_power_of_two();
    let h = py.detach(|| {
        run(n, |p| {
            let step = 1. / (n as f64 * (1. / sr));
            magnitude(&mut p.time[..=n / 2], |i| i as f64 * step, &bands);
            for (z, t) in p.bins.iter_mut().zip(&p.time) {
                *z = C::new(*t, 0.);
            }
            p.ifft();
            let mut h = Vec::with_capacity(2 * r + 1);
            h.extend(
                p.time[n - r..]
                    .iter()
                    .chain(&p.time[..=r])
                    .map(|v| v / n as f64),
            );
            let edge = r / 4;
            for i in 0..edge {
                let gain =
                    0.5 - 0.5 * (std::f64::consts::TAU * i as f64 / (2 * edge - 1) as f64).cos();
                h[i] *= gain;
                h[2 * r - i] *= gain;
            }
            h
        })
    })?;
    Ok(h.into_pyarray(py))
}
#[pyfunction]
fn transfer<'p>(
    py: Python<'p>,
    coeff: PyReadonlyArray1<f64>,
    n: usize,
) -> PyResult<Bound<'p, PyArray2<C>>> {
    let h = coeff.as_slice()?;
    let bins = py.detach(|| {
        run(n, |p| {
            let k = n.min(h.len());
            p.time[..k].copy_from_slice(&h[..k]);
            p.time[k..].fill(0.);
            p.fft();
            p.bins.clone()
        })
    })?;
    Ok(Array2::from_shape_vec((bins.len(), 1), bins)
        .unwrap()
        .into_pyarray(py))
}

#[pyfunction]
fn spectrum<'p>(py: Python<'p>, input: Samples) -> PyResult<Bound<'p, PyArray2<C>>> {
    let x = input.as_array();
    let out = py.detach(|| {
        run(x.nrows(), |p| {
            let mut out = Array2::zeros((x.ncols(), p.bins.len()));
            for (ch, mut row) in out.outer_iter_mut().enumerate() {
                p.load_channel(x, ch);
                p.forward
                    .process_with_scratch(&mut p.time, row.as_slice_mut().unwrap(), &mut p.scratch)
                    .unwrap();
            }
            out
        })
    })?;
    Ok(out.into_pyarray(py))
}
fn size(h: &[C], pos: usize, len: usize) -> PyResult<usize> {
    let n = 2 * h.len().saturating_sub(1);
    if pos > n || len > n - pos {
        return Err(PyValueError::new_err("FFT crop"));
    }
    Ok(n)
}
#[pyfunction]
fn prepare<'p>(
    py: Python<'p>,
    spec: Filter,
    filter: Filter,
    pos: usize,
    len: usize,
) -> PyResult<Audio<'p>> {
    let s = spec.as_array();
    let h = filter.as_slice()?;
    let n = size(h, pos, len)?;
    if s.ncols() != h.len() {
        return Err(PyValueError::new_err("spectrum length"));
    }
    let y = py.detach(|| {
        run(n, |p| {
            let mut y = Array2::zeros((len, s.nrows()));
            for (ch, row) in s.outer_iter().enumerate() {
                for ((dst, src), k) in p.bins.iter_mut().zip(row).zip(h) {
                    *dst = src * k;
                }
                p.ifft();
                p.store(&mut y, ch, pos);
            }
            y
        })
    })?;
    Ok(y.into_pyarray(py))
}
#[pyfunction]
fn parametric<'p>(
    py: Python<'p>,
    input: Samples,
    filter: Filter,
    pos: usize,
    len: usize,
) -> PyResult<Audio<'p>> {
    let x = input.as_array();
    let h = filter.as_slice()?;
    let n = size(h, pos, len)?;
    if x.nrows() > n {
        return Err(PyValueError::new_err("FFT input"));
    }
    let y = py.detach(|| {
        run(n, |p| {
            let mut y = Array2::zeros((len, x.ncols()));
            for ch in 0..x.ncols() {
                p.load_channel(x, ch);
                p.fft();
                p.apply(h);
                p.store(&mut y, ch, pos);
            }
            y
        })
    })?;
    Ok(y.into_pyarray(py))
}

// A stream keeps its plan and history across coefficient changes. Allocate them
// before PortAudio starts, including the workspace for the old EQ during fades.
#[pyclass]
struct WetBuffer {
    plan: Plan,
    history: Array2<f32>,
    prior: Vec<C>,
}

#[pymethods]
impl WetBuffer {
    #[new]
    fn new(size: usize, channels: usize) -> PyResult<Self> {
        if !(2..=65536).contains(&size) || !size.is_power_of_two() || !(1..=64).contains(&channels)
        {
            return Err(PyValueError::new_err("Wet buffer shape"));
        }
        Ok(Self {
            plan: Plan::new(size),
            history: Array2::zeros((size, channels)),
            prior: vec![C::default(); size / 2 + 1],
        })
    }

    fn snapshot<'p>(&self, py: Python<'p>) -> Audio<'p> {
        self.history.clone().into_pyarray(py)
    }

    fn process<'p>(
        &mut self,
        py: Python<'p>,
        input: Samples,
        filter: Filter,
        fade: usize,
        old: Option<Filter>,
    ) -> PyResult<Audio<'p>> {
        let x = input.as_array();
        let h = filter.as_slice()?;
        let old = old.as_ref().map(|a| a.as_slice()).transpose()?;
        let n = self.history.nrows();
        let half = n / 2;
        if h.len() != half + 1
            || old.is_some_and(|v| v.len() != h.len())
            || x.ncols() != self.history.ncols()
        {
            return Err(PyValueError::new_err("Wet filter shape"));
        }
        // Read-only source and EQ snapshots stay borrowed for the entire call.
        // Release the GIL once per block, including both channels and the crossfade.
        let y = py.detach(|| {
            let mut y = Array2::zeros(x.dim());
            let p = &mut self.plan;
            for start in (0..x.nrows()).step_by(half) {
                let len = half.min(x.nrows() - start);
                for ch in 0..x.ncols() {
                    let mut col = self.history.column_mut(ch);
                    for i in 0..len {
                        col[half + i] = x[[start + i, ch]];
                    }
                    for (v, s) in p.time.iter_mut().zip(&col) {
                        *v = *s as f64;
                    }
                    p.fft();
                    if let Some(prev) = old.filter(|_| start == 0) {
                        self.prior.copy_from_slice(&p.bins);
                        p.apply(prev);
                        p.bins.copy_from_slice(&self.prior);
                        // Reuse the column for the previous response, then restore it below.
                        for i in 0..fade.min(len) {
                            y[[start + i, ch]] = (p.time[half + i] / n as f64) as f32;
                        }
                    }
                    p.apply(h);
                    let f = if old.is_some() && start == 0 {
                        fade.min(len)
                    } else {
                        0
                    };
                    for i in 0..len {
                        let dst = &mut y[[start + i, ch]];
                        let value = (p.time[half + i] / n as f64) as f32;
                        if i < f {
                            let weight = if f == 1 {
                                1.
                            } else {
                                1. - i as f64 / (f - 1) as f64
                            };
                            *dst = value + ((*dst as f64 - value as f64) * weight) as f32;
                        } else {
                            *dst = value;
                        }
                    }
                    for i in 0..half {
                        col[i] = col[len + i];
                    }
                }
            }
            y
        });
        Ok(y.into_pyarray(py))
    }
}
#[pymodule]
fn _countin_dsp(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("API_VERSION", 4)?;
    m.add_class::<stretch::Stretch>()?;
    m.add_class::<scene::Clip>()?;
    m.add_class::<scene::MixPlan>()?;
    m.add_class::<scene::Offline>()?;
    m.add_class::<stream::Tape>()?;
    device::register(m)?;
    m.add_class::<stream::DeviceCallback>()?;
    m.add_class::<WetBuffer>()?;
    macro_rules! register { ($($f:ident),*) => {$(m.add_function(wrap_pyfunction!($f,m)?)?;)*}; }
    register!(response, impulse, transfer, spectrum, prepare, parametric);
    m.add_function(wrap_pyfunction!(stretch::stem_sum, m)?)?;
    rhythm::register(m)?;
    spectral::register(m)?;
    analysis::register(m)?;
    mixer::register(m)
}
