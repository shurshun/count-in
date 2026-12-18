//! Last stage before a device write. All writes honour strided channel views.
use super::*;

// Return the pre-limiter peaks and count a corrupt block only once.
#[pyfunction]
fn finish(mut output: PyReadwriteArray2<f32>, volume: f32) -> (f32, f32, bool) {
    let mut y = output.as_array_mut();
    let mut peaks = [0f32; 2];
    let mut bad = false;
    for mut row in y.rows_mut() {
        for (ch, v) in row.iter_mut().enumerate() {
            let mut s = *v * volume;
            if !s.is_finite() {
                bad = true;
                s = if s.is_nan() { 0. } else { s.signum() };
            }
            if ch < 2 {
                peaks[ch] = peaks[ch].max(s.abs());
            }
            *v = s.clamp(-1., 1.);
        }
    }
    (
        peaks[0],
        if y.ncols() == 1 { peaks[0] } else { peaks[1] },
        bad,
    )
}

// Mono DI fans out to stereo before panning. Crossfade both gains over one block.
#[pyfunction]
fn guitar<'p>(
    py: Python<'p>,
    input: Samples,
    from: Option<(f32, f32)>,
    to: (f32, f32),
) -> PyResult<(Audio<'p>, (f32, f32))> {
    let x = input.as_array();
    if !(1..=2).contains(&x.ncols()) {
        return Err(PyValueError::new_err("guitar channels"));
    }
    let mut y = Array2::zeros((x.nrows(), 2));
    let mut peaks = [0f32; 2];
    let start = from.unwrap_or(to);
    for i in 0..x.nrows() {
        let left = mixer::ramp(start.0.into(), to.0.into(), i, x.nrows());
        let right = mixer::ramp(start.1.into(), to.1.into(), i, x.nrows());
        let a = x[[i, 0]] * left;
        let b = x[[i, x.ncols() - 1]] * right;
        y[[i, 0]] = a;
        y[[i, 1]] = b;
        peaks[0] = peaks[0].max(a.abs());
        peaks[1] = peaks[1].max(b.abs());
    }
    Ok((y.into_pyarray(py), (peaks[0], peaks[1])))
}

#[pyfunction]
fn add_monitor(
    mut output: PyReadwriteArray2<f32>,
    input: Samples,
    main: Vec<usize>,
    volume: f32,
) -> PyResult<()> {
    let mut out = output.as_array_mut();
    let x = input.as_array();
    if x.nrows() != out.nrows()
        || x.ncols() == 0
        || !(1..=2).contains(&main.len())
        || main.iter().any(|&ch| ch >= out.ncols())
    {
        return Err(PyValueError::new_err("monitor channels"));
    }
    for i in 0..x.nrows() {
        if main.len() == 1 {
            out[[i, main[0]]] += x.row(i).sum() / x.ncols() as f32 * volume;
        } else {
            out[[i, main[0]]] += x[[i, 0]] * volume;
            out[[i, main[1]]] += x[[i, 1 % x.ncols()]] * volume;
        }
    }
    Ok(())
}

#[pyfunction]
fn crossfade(mut output: PyReadwriteArray2<f32>, old: Samples) -> PyResult<()> {
    let mut y = output.as_array_mut();
    let x = old.as_array();
    if y.dim() != x.dim() {
        return Err(PyValueError::new_err("crossfade shape"));
    }
    let denom = y.nrows().saturating_sub(1).max(1) as f64;
    for i in 0..y.nrows() {
        let t = (i as f64 / denom) as f32;
        for ch in 0..y.ncols() {
            let prev = x[[i, ch]];
            y[[i, ch]] = prev + (y[[i, ch]] - prev) * t;
        }
    }
    Ok(())
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(crossfade, m)?)?;
    m.add_function(wrap_pyfunction!(finish, m)?)?;
    m.add_function(wrap_pyfunction!(guitar, m)?)?;
    m.add_function(wrap_pyfunction!(add_monitor, m)?)?;
    Ok(())
}
