//! Offline analysis. Reuse bounded FFT scratch, never materialize a song's spectrogram.
use super::*;
use std::f64::consts::TAU;

fn hann(n: usize) -> Vec<f32> {
    (0..n)
        .map(|i| (0.5 - 0.5 * (TAU * i as f64 / (n - 1) as f64).cos()) as f32)
        .collect()
}

fn notes(n: usize, sr: usize, lo: f64, hi: f64) -> Vec<(usize, usize)> {
    (1..=n / 2)
        .filter_map(|i| {
            let hz = i as f64 * sr as f64 / n as f64;
            (lo..=hi).contains(&hz).then(|| {
                let note = (69. + 12. * (hz / 440.).log2()).round_ties_even() as usize;
                (i, note % 12)
            })
        })
        .collect()
}

#[pyfunction]
fn detect_key(
    py: Python<'_>,
    mono: PyReadonlyArray1<f32>,
    major: [f64; 12],
    minor: [f64; 12],
) -> PyResult<(usize, bool, f64)> {
    let x = mono.as_slice()?;
    const N: usize = 8192;
    py.detach(|| {
        run(N, |plan| {
            let window = hann(N);
            let bins = notes(N, 11025, 55., 2000.);
            let mut profile = [0.; 12];
            for frame in x.windows(N).step_by(N / 2) {
                for ((v, s), w) in plan.time.iter_mut().zip(frame).zip(&window) {
                    *v = (s * w) as f64;
                }
                plan.fft();
                let mut power = [0.; 12];
                for &(i, k) in &bins {
                    power[k] += plan.bins[i].norm_sqr();
                }
                let total = power.iter().sum::<f64>() + 1e-12;
                for (dst, p) in profile.iter_mut().zip(power) {
                    *dst += p / total;
                }
            }
            score_key(profile, major, minor)
        })
    })
}

// Unit-length, mean-centred profiles turn each Pearson correlation into a dot product.
fn score_key(profile: [f64; 12], major: [f64; 12], minor: [f64; 12]) -> (usize, bool, f64) {
    fn normalized(mut p: [f64; 12]) -> [f64; 12] {
        let mean = p.iter().sum::<f64>() / 12.;
        let norm = p.iter().map(|v| (v - mean).powi(2)).sum::<f64>().sqrt();
        if norm > 0. {
            for v in &mut p {
                *v = (*v - mean) / norm;
            }
        }
        p
    }
    if profile.iter().all(|v| *v == profile[0]) {
        return (0, false, 0.);
    }
    let x = normalized(profile);
    let mut best = (-2., 0, false);
    let mut second = -2.;
    for (is_minor, template) in [(false, major), (true, minor)] {
        let p = normalized(template);
        for tonic in 0..12 {
            let value = (0..12).map(|i| x[(i + tonic) % 12] * p[i]).sum::<f64>();
            if (value, tonic, is_minor) > best {
                second = best.0;
                best = (value, tonic, is_minor);
            } else if value > second {
                second = value;
            }
        }
    }
    (
        best.1,
        best.2,
        ((best.0 - second) * 5. + best.0 * 0.5).clamp(0., 1.),
    )
}

fn chord(mut chroma: [f64; 12]) -> Option<usize> {
    let mut sorted = chroma;
    sorted.sort_unstable_by(f64::total_cmp);
    let floor = (sorted[5] + sorted[6]) * 0.5;
    for v in &mut chroma {
        *v = (*v - floor).max(0.);
    }
    let mass = chroma.iter().sum::<f64>();
    if mass < 0.0008 {
        return None;
    }
    let mut choice = 0;
    let (mut best, mut runner) = (0., 0.);
    for i in 0..24 {
        let third = if i < 12 { 4 } else { 3 };
        let score = chroma[i % 12] + 0.87 * chroma[(i + third) % 12] + 0.9 * chroma[(i + 7) % 12];
        if score > best {
            runner = best;
            best = score;
            choice = i;
        } else if score > runner {
            runner = score;
        }
    }
    let root = choice % 12;
    let third = chroma[(root + if choice < 12 { 4 } else { 3 }) % 12];
    let fifth = chroma[(root + 7) % 12];
    if best < 0.50 * mass || chroma[root] < 0.11 * mass {
        return None;
    }
    if third < 0.10 * mass || best - runner < 0.022 * mass {
        return (fifth > 0.12 * mass && chroma[root] + fifth > 0.49 * mass).then_some(24 + root);
    }
    Some(choice)
}

#[pyfunction]
fn chord_labels(
    py: Python<'_>,
    samples: Samples,
    sr: usize,
    hop: usize,
    check: &Bound<'_, PyAny>,
) -> PyResult<Vec<Option<usize>>> {
    let x = samples.as_array();
    if !(1000..=384000).contains(&sr) || hop == 0 || hop > sr / 4 || x.ncols() == 0 {
        return Err(PyValueError::new_err("invalid chord analysis input"));
    }
    let n = (0.36 * sr as f64).round_ties_even() as usize;
    // This window depends on the sample rate. Keep non-power-of-two plans local.
    let mut plan = Plan::new(n);
    let window = hann(n);
    let bins = notes(n, sr, 75., 1600.);
    let mut labels = Vec::with_capacity(x.nrows().div_ceil(hop));
    for start in (0..x.nrows()).step_by(12 * hop) {
        check.call0()?;
        py.detach(|| {
            for pos in (start..x.nrows()).step_by(hop).take(12) {
                let centre = pos + hop / 2;
                let left = centre.saturating_sub(n / 2);
                let pad = (n / 2).saturating_sub(centre);
                let len = (n - pad).min(x.nrows() - left);
                plan.time[..pad].fill(0.);
                plan.time[pad + len..].fill(0.);
                for j in 0..len {
                    let s = x[[left + j, 0]];
                    let v = if x.ncols() > 1 {
                        (s + x[[left + j, 1]]) * 0.5
                    } else {
                        s
                    };
                    plan.time[pad + j] = (v * window[pad + j]) as f64;
                }
                plan.fft();
                let mut power = [0.; 12];
                for (j, &(i, k)) in bins.iter().enumerate() {
                    let v = plan.bins[i].norm_sqr();
                    if v > plan.bins[bins[(j + bins.len() - 1) % bins.len()].0].norm_sqr()
                        && v >= plan.bins[bins[(j + 1) % bins.len()].0].norm_sqr()
                    {
                        power[k] += v;
                    }
                }
                labels.push(chord(power.map(|v| v.sqrt() / n as f64)));
            }
        });
    }
    // Bridge a single conflicting frame, then reject isolated changes.
    let mut smooth = labels.clone();
    for (i, w) in labels.windows(3).enumerate() {
        if w[0] == w[2] {
            smooth[i + 1] = w[0];
        }
    }
    for i in 1..smooth.len().saturating_sub(1) {
        if smooth[i] != smooth[i - 1] && smooth[i] != smooth[i + 1] {
            smooth[i] = None;
        }
    }
    Ok(smooth)
}

#[pyfunction]
fn lead_estimate<'p>(
    py: Python<'p>,
    guitar: Samples,
    sr: usize,
    check: &Bound<'_, PyAny>,
) -> PyResult<Audio<'p>> {
    const N: usize = 2048;
    const HOP: usize = N / 4;
    const B: usize = N / 2 + 1;
    let x = guitar.as_array();
    if sr == 0 || x.ncols() != 2 {
        return Err(PyValueError::new_err(
            "expected stereo guitar and positive sample rate",
        ));
    }
    let mut out = Array2::<f32>::zeros((x.nrows(), 2));
    let window = hann(N);
    // With three padded frames at each boundary every output sample has full overlap.
    let norm: Vec<f64> = (0..HOP)
        .map(|i| {
            window[i..]
                .iter()
                .step_by(HOP)
                .map(|w| (w * w) as f64)
                .sum()
        })
        .collect();
    let band: Vec<_> = (0..B)
        .map(|i| {
            let hz = i as f64 * sr as f64 / N as f64;
            ((hz - 170.) / 250.).clamp(0., 1.) * ((4800. - hz) / 2700.).clamp(0., 1.) * 0.9
                / N as f64
        })
        .collect();
    let mut left = vec![C::default(); B];
    let mut mid = vec![0.; B];
    let mut plan = Plan::new(N);
    let frames = x.nrows() / HOP + 4;
    for batch in (0..frames).step_by(128) {
        check.call0()?;
        py.detach(|| {
            for frame in batch..(batch + 128).min(frames) {
                let start = (frame * HOP).saturating_sub(N - HOP);
                let pad = (N - HOP).saturating_sub(frame * HOP);
                let len = (N - pad).min(x.nrows() - start);
                for ch in 0..2 {
                    plan.time[..pad].fill(0.);
                    plan.time[pad + len..].fill(0.);
                    for i in 0..len {
                        plan.time[pad + i] = (x[[start + i, ch]] * window[pad + i]) as f64;
                    }
                    plan.fft();
                    if ch == 0 {
                        left.copy_from_slice(&plan.bins);
                    }
                }
                for i in 0..B {
                    mid[i] = (left[i] + plan.bins[i]).norm_sqr() * 0.25;
                }
                for i in 0..B {
                    let power = (left[i].norm_sqr() + plan.bins[i].norm_sqr()) * 0.5;
                    let neighbours = (mid[(i + B - 2) % B] + mid[(i + 2) % B]) * 0.5;
                    let peak = (1. - neighbours / mid[i].max(1e-10)).clamp(0., 1.);
                    let mask = band[i] * peak * (2. * mid[i] / power.max(1e-10) - 1.).clamp(0., 1.);
                    left[i] *= mask;
                    plan.bins[i] *= mask;
                }
                for ch in [1, 0] {
                    if ch == 0 {
                        plan.bins.copy_from_slice(&left);
                    }
                    plan.ifft();
                    for i in 0..len {
                        out[[start + i, ch]] +=
                            (plan.time[pad + i] * window[pad + i] as f64 / norm[i % HOP]) as f32;
                    }
                }
            }
        });
    }
    Ok(out.into_pyarray(py))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(detect_key, m)?)?;
    m.add_function(wrap_pyfunction!(chord_labels, m)?)?;
    m.add_function(wrap_pyfunction!(lead_estimate, m)?)?;
    Ok(())
}
