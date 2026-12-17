//! PortAudio ABI for Count-In's interleaved float32 streams. Render synchronously
//! on the device thread: no polling, handoff to a feeder or extra audio period.
use numpy::{PyArray2, PyArrayMethods};
use pyo3::{exceptions::PyValueError, prelude::*};
use std::ffi::{c_int, c_ulong, c_void};
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::time::Instant;

#[repr(C)]
struct Times {
    adc: f64,
    now: f64,
    dac: f64,
}

#[pyclass(frozen)]
pub struct DeviceCallback {
    render: Py<PyAny>,
    input: Option<Py<PyArray2<f32>>>,
    output: Py<PyArray2<f32>>,
    frames: usize,
    inputs: usize,
    outputs: usize,
    budget_ns: u64,
    calls: AtomicU64,
    late: AtomicU64,
    underflows: AtomicU64,
    overflows: AtomicU64,
    max_ns: AtomicU64,
    errors: AtomicU64,
}

#[pymethods]
impl DeviceCallback {
    #[new]
    fn new(
        py: Python<'_>,
        frames: usize,
        inputs: usize,
        outputs: usize,
        rate: f64,
        render: Py<PyAny>,
    ) -> PyResult<Self> {
        if !(1..=8192).contains(&frames)
            || inputs > 128
            || !(1..=128).contains(&outputs)
            || !rate.is_finite()
            || rate <= 0.
        {
            return Err(PyValueError::new_err("invalid device layout"));
        }
        let buffer = |channels| PyArray2::zeros(py, [frames, channels], false).unbind();
        Ok(Self {
            frames,
            inputs,
            outputs,
            render,
            input: (inputs != 0).then(|| buffer(inputs)),
            output: buffer(outputs),
            budget_ns: (frames as f64 * 1e9 / rate) as u64,
            calls: 0.into(),
            late: 0.into(),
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
            self.calls.load(Relaxed),
            self.late.load(Relaxed),
            self.underflows.load(Relaxed),
            self.overflows.load(Relaxed),
            self.max_ns.load(Relaxed),
            self.errors.load(Relaxed),
        )
    }
}

impl DeviceCallback {
    fn process(
        &self,
        py: Python<'_>,
        samples: &[f32],
        out: &mut [f32],
        t: &Times,
        flags: c_ulong,
    ) -> PyResult<bool> {
        if let Some(input) = &self.input {
            input
                .bind(py)
                .try_readwrite()?
                .as_slice_mut()?
                .copy_from_slice(samples);
        }
        let output = self.output.bind(py);
        let done = self
            .render
            .call1(py, (&self.input, output, t.adc, t.now, t.dac, flags))?
            .extract(py)?;
        out.copy_from_slice(output.try_readonly()?.as_slice()?);
        Ok(done)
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
    q.calls.fetch_add(1, Relaxed);
    if flags & 4 != 0 {
        q.underflows.fetch_add(1, Relaxed);
    }
    if flags & 2 != 0 {
        q.overflows.fetch_add(1, Relaxed);
    }
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        Python::try_attach(|py| match q.process(py, samples, out, t, flags) {
            Ok(done) => Some(done),
            Err(err) => {
                err.print(py);
                None
            }
        })
        .flatten()
    }));
    let elapsed = start.elapsed().as_nanos() as u64;
    q.max_ns.fetch_max(elapsed, Relaxed);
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
