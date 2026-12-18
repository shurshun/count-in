use super::*;

type Stem<'p> = (
    Samples<'p>,
    usize,
    usize,
    usize,
    f64,
    f64,
    Option<Samples<'p>>,
);

// The residual in the base mix must survive unless a subset of stems is soloed.
#[pyfunction]
fn mix<'p>(py: Python<'p>, base: Samples, isolated: bool, stems: Vec<Stem>) -> PyResult<Audio<'p>> {
    let base = base.as_array();
    let channels = base.ncols();
    let mut out = if isolated {
        Array2::zeros(base.dim())
    } else {
        base.to_owned()
    };
    for (raw, src, dst, count, gain, pan, coloured) in stems {
        let data = raw.as_array();
        let filtered = coloured.as_ref().map(|a| a.as_array());
        if src > data.nrows()
            || count > data.nrows() - src
            || dst > out.nrows()
            || count > out.nrows() - dst
            || (data.ncols() != 1 && data.ncols() != channels)
            || filtered.is_some_and(|f| f.nrows() != count || f.ncols() != data.ncols())
        {
            return Err(PyValueError::new_err("stem range"));
        }
        // The common case has no per-stem filter. Keep interleaved stereo
        // contiguous so LLVM can vectorize both channels together.
        if channels == 2
            && data.ncols() == 2
            && filtered.is_none()
            && !isolated
            && let (Some(raw), Some(dest)) = (data.as_slice(), out.as_slice_mut())
        {
            let (l, r) = if pan == 0. {
                let d = (1. - gain) as f32;
                (d, d)
            } else {
                (
                    1. - (gain * (1. - pan.max(0.) / 100.)) as f32,
                    1. - (gain * (1. + pan.min(0.) / 100.)) as f32,
                )
            };
            let source = &raw[src * 2..(src + count) * 2];
            let target = &mut dest[dst * 2..(dst + count) * 2];
            for (v, s) in target
                .as_chunks_mut::<2>()
                .0
                .iter_mut()
                .zip(source.as_chunks::<2>().0)
            {
                v[0] -= s[0] * l;
                v[1] -= s[1] * r;
            }
            continue;
        }
        for c in 0..channels {
            let scale = if channels == 2 && pan != 0. {
                let delta = if c == 0 { -pan.max(0.) } else { pan.min(0.) };
                gain * (1. + delta / 100.)
            } else {
                gain
            };
            let diff = if channels == 2 && pan != 0. {
                1. - scale as f32
            } else {
                (1. - scale) as f32
            };
            let channel = c % data.ncols();
            let scale = scale as f32;
            for j in 0..count {
                let sample = data[[src + j, channel]];
                let v = &mut out[[dst + j, c]];
                if isolated {
                    *v += scale * filtered.map_or(sample, |f| f[[j, channel]]);
                } else if let Some(f) = filtered {
                    *v += scale * f[[j, channel]] - sample;
                } else {
                    *v -= diff * sample;
                }
            }
        }
    }
    Ok(out.into_pyarray(py))
}

pub(super) fn ramp(from: f64, to: f64, i: usize, n: usize) -> f32 {
    if n <= 1 || from == to {
        from as f32
    } else {
        (from + (to - from) * (i as f64 / (n - 1) as f64)) as f32
    }
}

// Copy the valid part of a cached EQ window and apply the monitor level and live ticks.
#[pyfunction]
fn segment<'p>(
    py: Python<'p>,
    input: Samples,
    offset: usize,
    n: usize,
    level: (f64, f64),
    ticks: Vec<(isize, PyReadonlyArray1<f32>)>,
    gain: (f32, f32),
) -> PyResult<(Audio<'p>, f32)> {
    let x = input.as_array();
    if offset > x.nrows() || n > x.nrows() - offset {
        return Err(PyValueError::new_err("segment range"));
    }
    let mut y = Array2::zeros((n, x.ncols()));
    for i in 0..n {
        let g = ramp(level.0, level.1, i, n);
        for c in 0..x.ncols() {
            y[[i, c]] = x[[offset + i, c]] * g;
        }
    }
    let mut peak = 0f32;
    for (pos, hit) in ticks {
        for (j, s) in hit
            .as_array()
            .iter()
            .enumerate()
            .skip(pos.saturating_neg().max(0) as usize)
        {
            let i = (pos + j as isize) as usize;
            if i >= n {
                break;
            }
            peak = peak.max(s.abs());
            for c in 0..x.ncols() {
                y[[i, c]] += *s * if c == 0 { gain.0 } else { gain.1 };
            }
        }
    }
    Ok((y.into_pyarray(py), peak))
}

// Interleave the backing and USB send, preserving the send when backing is muted.
#[pyfunction]
fn route(
    mut out: PyReadwriteArray2<f32>,
    backing: Samples,
    main: Vec<usize>,
    level: (f64, f64),
    headroom: f32,
    send: Option<(Samples, usize, f64, f64)>,
) -> PyResult<()> {
    let mut y = out.as_array_mut();
    let x = backing.as_array();
    if !(1..=2).contains(&main.len())
        || main.iter().any(|c| *c >= y.ncols())
        || x.nrows() != y.nrows()
        || x.ncols() == 0
    {
        return Err(PyValueError::new_err("backing route"));
    }
    for i in 0..y.nrows() {
        let g = ramp(level.0, level.1, i, y.nrows());
        if main.len() == 1 {
            let mut sum = 0.;
            for c in 0..x.ncols() {
                sum += x[[i, c]] * headroom * g;
            }
            y[[i, main[0]]] = sum / x.ncols() as f32;
        } else {
            y[[i, main[0]]] = x[[i, 0]] * headroom * g;
            y[[i, main[1]]] = x[[i, x.ncols() - 1]] * headroom * g;
        }
    }
    if let Some((dry, ch, start, end)) = send {
        let d = dry.as_array();
        if ch >= y.ncols() || d.nrows() != y.nrows() || d.ncols() == 0 {
            return Err(PyValueError::new_err("DI send"));
        }
        for i in 0..y.nrows() {
            y[[i, ch]] = d[[i, 0]] * ramp(start, end, i, y.nrows());
        }
    }
    Ok(())
}

#[pyfunction]
fn capture(
    input: Option<Samples>,
    mut out: PyReadwriteArray2<f32>,
    inputs: Vec<usize>,
    outputs: Vec<usize>,
    reamp: bool,
    target: Option<(PyReadwriteArray2<f32>, isize)>,
) -> PyResult<(f64, f64, f64)> {
    let x = input.as_ref().map(|a| a.as_array());
    let mut y = out.as_array_mut();
    if (!reamp && inputs.is_empty())
        || outputs.len() <= reamp as usize
        || outputs.iter().any(|&c| c >= y.ncols())
        || inputs
            .iter()
            .any(|&c| x.is_none_or(|v| c >= v.ncols() || v.nrows() != y.nrows()))
    {
        return Err(PyValueError::new_err("capture route"));
    }
    let mut peaks = [0f32; 3];
    if let Some(x) = x {
        if let Some((mut data, offset)) = target {
            let mut t = data.as_array_mut();
            if t.ncols() != inputs.len() {
                return Err(PyValueError::new_err("capture width"));
            }
            for i in 0..x.nrows() {
                let j = offset.saturating_add(i as isize) as usize;
                if j < t.nrows() {
                    for (k, &c) in inputs.iter().enumerate() {
                        t[[j, k]] = x[[i, c]];
                    }
                }
            }
        }
        for (k, &c) in inputs.iter().enumerate() {
            let peak = &mut peaks[usize::from(reamp || k > 0)];
            for &s in x.column(c) {
                *peak = peak.max(s.abs());
            }
        }
    }
    for (k, &c) in outputs.iter().enumerate() {
        let peak = &mut peaks[if reamp && k == outputs.len() - 1 {
            0
        } else {
            2
        }];
        for &s in y.column(c) {
            *peak = peak.max(s.abs());
        }
    }
    for v in &mut y {
        *v = v.clamp(-1., 1.)
    }
    Ok((peaks[0] as f64, peaks[1] as f64, peaks[2] as f64))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(mix, m)?)?;
    m.add_function(wrap_pyfunction!(segment, m)?)?;
    m.add_function(wrap_pyfunction!(route, m)?)?;
    m.add_function(wrap_pyfunction!(capture, m)?)?;
    Ok(())
}
