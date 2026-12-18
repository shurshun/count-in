//! Shared FFT plans for the live analyser and offline guitar comparison.
use super::*;
use std::f64::consts::TAU;

#[pyfunction]
fn eq_amplitude<'p>(
    py: Python<'p>,
    audio: Samples,
    window: PyReadonlyArray1<f64>,
) -> PyResult<Bound<'p, PyArray1<f64>>> {
    let x = audio.as_array();
    let w = window.as_slice()?;
    let n = w.len();
    if x.nrows() > n || x.ncols() == 0 {
        return Err(PyValueError::new_err("invalid analyser frame"));
    }
    let amp = py.detach(|| {
        run(n, |plan| {
            let mut power = vec![0.; n / 2 + 1];
            for ch in 0..x.ncols() {
                plan.load_channel(x, ch);
                for (sample, weight) in plan.time.iter_mut().zip(&w[n - x.nrows()..]) {
                    *sample *= weight;
                }
                plan.fft();
                for (sum, v) in power.iter_mut().zip(&plan.bins) {
                    *sum += v.norm_sqr();
                }
            }
            for v in &mut power {
                *v = (*v / x.ncols() as f64).sqrt() * 4. / n as f64;
            }
            power
        })
    })?;
    Ok(amp.into_pyarray(py))
}

#[pyfunction]
fn match_bands<'p>(
    py: Python<'p>,
    audio: PyReadonlyArray1<f32>,
    sr: usize,
    frame: usize,
    centers: Vec<f64>,
    gate_db: f64,
) -> PyResult<Bound<'p, PyArray1<f64>>> {
    let x = audio.as_slice()?;
    if sr == 0 {
        return Err(PyValueError::new_err("invalid sample rate"));
    }
    let db = py.detach(|| {
        run(frame, |plan| {
            let hop = frame / 2;
            let count = 1 + x.len().saturating_sub(frame) / hop;
            let samples = |i: usize| &x[i * hop..(i * hop + frame).min(x.len())];
            let rms: Vec<_> = (0..count)
                .map(|i| {
                    let energy = samples(i)
                        .iter()
                        .map(|&s| f64::from(s).powi(2))
                        .sum::<f64>();
                    (energy / frame as f64).sqrt() + 1e-12
                })
                .collect();
            let gate = rhythm::percentile(&mut rms.clone(), 0.95) * 10f64.powf(-gate_db / 20.);
            let window: Vec<_> = (0..frame)
                .map(|i| 0.5 - 0.5 * (TAU * i as f64 / (frame - 1) as f64).cos())
                .collect();
            let mut power = vec![0.; frame / 2 + 1];
            let mut loud = 0usize;
            for (i, &r) in rms.iter().enumerate() {
                if r <= gate {
                    continue;
                }
                let input = samples(i);
                for ((v, &s), w) in plan.time.iter_mut().zip(input).zip(&window) {
                    *v = s as f64 * w;
                }
                plan.time[input.len()..].fill(0.);
                plan.fft();
                for (sum, b) in power.iter_mut().zip(&plan.bins) {
                    *sum += b.norm_sqr();
                }
                loud += 1;
            }
            let k = 2f64.powf(1. / 6.);
            let bin = |hz: f64| ((hz * frame as f64 / sr as f64).ceil() as usize).min(power.len());
            centers
                .iter()
                .map(|hz| {
                    let band = &power[bin(hz / k)..bin(hz * k)];
                    let avg =
                        band.iter().sum::<f64>() / loud.max(1) as f64 / band.len().max(1) as f64;
                    10. * (avg + 1e-20).log10()
                })
                .collect::<Vec<_>>()
        })
    })?;
    Ok(db.into_pyarray(py))
}

// RBJ biquad magnitude evaluated at the analysis band centres. Sign is +1 for low shelf, -1 for high.
fn response(z: C, a: f64, cw: f64, alpha: f64, sign: f64) -> f64 {
    let (num, den) = if sign == 0. {
        let poly = |v: f64| 1. + v - 2. * cw * z + (1. - v) * z * z;
        (poly(alpha * a), poly(alpha / a))
    } else {
        let k = 2. * a.sqrt() * alpha;
        let b = a + 1. - sign * (a - 1.) * cw;
        let d = a + 1. + sign * (a - 1.) * cw;
        (
            a * ((b + k) + sign * 2. * ((a - 1.) - sign * (a + 1.) * cw) * z + (b - k) * z * z),
            (d + k) - sign * 2. * ((a - 1.) + sign * (a + 1.) * cw) * z + (d - k) * z * z,
        )
    };
    10. * (num.norm_sqr() / den.norm_sqr()).log10()
}

type Fit = (Vec<(f64, f64, f64, &'static str)>, f64, Vec<bool>, f64);
#[pyfunction]
fn match_fit(
    py: Python<'_>,
    source: Vec<f64>,
    target: Vec<f64>,
    sr: usize,
    centers: Vec<f64>,
    qs: Vec<f64>,
    edge: usize,
    limit: usize,
    params: (f64, f64, f64, f64),
) -> PyResult<Fit> {
    let n = centers.len();
    let (floor, stop, cap, shelf) = params;
    if n == 0 || source.len() != n || target.len() != n || sr == 0 || qs.is_empty() || !(cap >= 0.)
    {
        return Err(PyValueError::new_err("invalid match input"));
    }
    Ok(py.detach(|| {
        let cutoff = |x: &[f64]| x.iter().copied().fold(f64::NEG_INFINITY, f64::max) - floor;
        let (lo, hi) = (cutoff(&source), cutoff(&target));
        let ok: Vec<_> = (0..n).map(|i| source[i] > lo && target[i] > hi).collect();
        let used: Vec<_> = (0..n).filter(|&i| ok[i]).collect();
        let mut free = ok.clone();
        let diff: Vec<_> = (0..n).map(|i| target[i] - source[i]).collect();
        let mut r: Vec<_> = (0..n)
            .map(|i| 0.25 * (diff[i.saturating_sub(1)] + diff[(i + 1).min(n - 1)]) + 0.5 * diff[i])
            .collect();
        let level = used.iter().map(|&i| r[i]).sum::<f64>() / used.len().max(1) as f64;
        for x in &mut r {
            *x -= level;
        }
        let mut total = vec![level; n];
        let mut moves = vec![];
        let z: Vec<_> = centers
            .iter()
            .map(|&f| C::from_polar(1., -TAU * f / sr as f64))
            .collect();
        for _ in 0..limit {
            let Some(j) = (0..n)
                .filter(|&i| free[i])
                .min_by(|&i, &j| r[j].abs().total_cmp(&r[i].abs()))
            else {
                break;
            };
            if r[j].abs() < stop {
                break;
            }
            free[j.saturating_sub(2)..(j + 3).min(n)].fill(false);
            let gain = r[j].clamp(-cap, cap);
            let a = 10f64.powf(gain / 40.);
            let choices = qs
                .iter()
                .map(|&q| (q, 0., "peak"))
                .chain((j < edge).then_some((shelf, 1., "low")))
                .chain((j >= n.saturating_sub(edge)).then_some((shelf, -1., "high")));
            let mut best = f64::INFINITY;
            let mut selected = (0., "peak");
            let mut curve = vec![0.; n];
            let mut candidate = vec![0.; n];
            for (q, sign, kind) in choices {
                let mut err = 0.;
                for &i in &used {
                    candidate[i] = response(z[i], a, z[j].re, -z[j].im / (2. * q), sign);
                    err += (r[i] - candidate[i]).powi(2);
                }
                if err < best {
                    best = err;
                    selected = (q, kind);
                    std::mem::swap(&mut curve, &mut candidate);
                }
            }
            for &i in &used {
                r[i] -= curve[i];
                total[i] += curve[i];
            }
            moves.push((centers[j], gain, selected.0, selected.1));
        }
        moves.sort_by(|a, b| a.0.total_cmp(&b.0));
        let left = used
            .iter()
            .map(|&i| (diff[i] - total[i]).abs())
            .fold(0., f64::max);
        (moves, level, ok, left)
    }))
}

#[pyfunction]
fn peak_bins<'p>(
    py: Python<'p>,
    audio: Samples,
    indices: PyReadonlyArray1<i64>,
) -> PyResult<Bound<'p, PyArray1<f32>>> {
    let x = audio.as_array();
    let offsets = indices.as_slice()?;
    let channels = x.ncols();
    if channels == 0 || offsets.iter().any(|&i| i < 0 || i as usize >= x.nrows()) {
        return Err(PyValueError::new_err("invalid peak offsets"));
    }
    let peaks = py.detach(|| {
        let raw = x.as_slice();
        offsets
            .iter()
            .enumerate()
            .map(|(i, &start)| {
                let a = start as usize;
                // Like reduceat, repeated boundaries still represent one frame.
                let b = offsets
                    .get(i + 1)
                    .map_or(x.nrows(), |&j| (j as usize).max(a + 1));
                if let Some(v) = raw {
                    v[a * channels..b * channels]
                        .iter()
                        .fold(0f32, |p, s| p.max(s.abs()))
                } else {
                    let mut p = 0f32;
                    for j in a..b {
                        for c in 0..channels {
                            p = p.max(x[[j, c]].abs());
                        }
                    }
                    p
                }
            })
            .collect::<Vec<_>>()
    });
    Ok(peaks.into_pyarray(py))
}

#[pyfunction]
fn stereo_peak(audio: Samples) -> PyResult<(f32, f32)> {
    let x = audio.as_array();
    if x.is_empty() {
        return Err(PyValueError::new_err("empty meter block"));
    }
    let right = 1.min(x.ncols() - 1);
    let mut l = 0f32;
    let mut r = 0f32;
    for i in 0..x.nrows() {
        l = l.max(x[[i, 0]].abs());
        r = r.max(x[[i, right]].abs());
    }
    Ok((l, r))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(eq_amplitude, m)?)?;
    m.add_function(wrap_pyfunction!(match_bands, m)?)?;
    m.add_function(wrap_pyfunction!(match_fit, m)?)?;
    m.add_function(wrap_pyfunction!(peak_bins, m)?)?;
    m.add_function(wrap_pyfunction!(stereo_peak, m)?)
}
