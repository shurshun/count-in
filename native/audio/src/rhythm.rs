//! Editing and beat tracking run outside the device callback. All positions
//! stay in source seconds until the final conversion to sample indices.
use super::*;
mod detection;
mod edits;

fn returns_to_pulse(beats: &[f64], at: f64, step: f64, dir: f64, limit: f64) -> bool {
    let end = at + dir * (32. * step).min(dir * (limit - at));
    let lo = beats.partition_point(|&x| x < at.min(end));
    let hi = beats.partition_point(|&x| x < at.max(end));
    let mut full = Vec::new();
    for i in lo..hi {
        let x = beats[if dir > 0. { i } else { hi - 1 - (i - lo) }];
        let u = dir * (x - at) / step * 2.;
        let slot = u.round_ties_even();
        if (u - slot).abs() > 0.18 {
            break;
        }
        if slot >= 4. && slot % 2. == 0. {
            let n = full.len();
            if n >= 3 && slot - full[n - 3] == 6. {
                return true;
            }
            full.push(slot);
        }
    }
    false
}

#[pyfunction]
fn pulses(
    beats: PyReadonlyArray1<'_, f64>,
    anchor: f64,
    p: f64,
    start: f64,
    stop: f64,
    shift: f64,
    automatic: bool,
) -> PyResult<Vec<(f64, i64)>> {
    let beats = beats.as_slice()?;
    if !(p.is_finite() && p > 0. && anchor.is_finite() && start.is_finite() && stop.is_finite()) {
        return Err(PyValueError::new_err("invalid tempo"));
    }
    let mut out: Vec<(f64, i64)> = Vec::new();
    for d in [-1i64, 1] {
        let dir = d as f64;
        let (mut at, mut step, mut k, mut predicted) = (anchor, p, 0, 0usize);
        if d > 0 && start - 1e-8 <= at && at < stop - 1e-8 {
            out.push((at + shift, k));
        }
        let limit = if d < 0 { start } else { stop };
        while dir * (limit - at) > 1e-8 {
            let mut target = at + dir * step;
            let mut snapped = false;
            let j = beats.partition_point(|&x| x < target);
            let idx = if j > 0 && (j == beats.len() || target - beats[j - 1] <= beats[j] - target) {
                j - 1
            } else {
                j
            };
            if let Some(&near) = beats.get(idx) {
                let diff = (near - target).abs();
                if diff < step / 4. {
                    if predicted >= 4
                        && diff > 0.15 * step
                        && automatic
                        && start <= near
                        && near < stop
                    {
                        let count = predicted.min(6);
                        let delta = (near - target) / (count + 1) as f64;
                        let from = out.len() - count;
                        for (n, beat) in out[from..].iter_mut().enumerate() {
                            beat.0 += (n + 1) as f64 * delta;
                        }
                    }
                    snapped = true;
                    target = near;
                    step = (0.8 * step + 0.2 * (target - at).abs()).clamp(0.85 * p, 1.15 * p);
                } else if diff <= step / 2.
                    && let Some(&last) = beats.get((idx as i64 + 3 * d) as usize)
                    && dir * (limit - last) > 0.
                {
                    let mut gaps = [0.; 3];
                    for (i, g) in gaps.iter_mut().enumerate() {
                        let pos = idx as i64 + i as i64 * d;
                        *g = dir * (beats[(pos + d) as usize] - beats[pos as usize]);
                    }
                    // A fill on eighth notes must not permanently shift the grid.
                    if gaps.iter().all(|g| (g - step).abs() < 0.12 * step) {
                        if diff > 0.4 * step && returns_to_pulse(beats, at, p, dir, limit) {
                            step = p;
                            target = at + dir * p;
                        } else {
                            snapped = true;
                            target = near;
                            gaps.sort_by(f64::total_cmp);
                            step = gaps[1];
                        }
                    }
                }
            }
            if dir * (target - at) <= 0. || !target.is_finite() {
                return Err(PyValueError::new_err("invalid beat step"));
            }
            at = target;
            k += d;
            if start - 1e-8 <= at && at < stop - 1e-8 {
                out.push((at + shift, k));
                predicted = if snapped { 0 } else { predicted + 1 };
            } else {
                predicted = 0;
            }
        }
        if d < 0 {
            out.reverse();
        }
    }
    Ok(out)
}

#[pyfunction]
fn count_grid(
    first: f64,
    step: f64,
    bars: usize,
    per: usize,
    ramp: bool,
    low: f64,
    high: f64,
) -> PyResult<Vec<(f64, bool, f64)>> {
    let n = bars
        .checked_mul(per)
        .filter(|&n| n <= 1_000_000 && per > 0)
        .ok_or_else(|| PyValueError::new_err("invalid count-in"))?;
    let half = if ramp { per / 2 } else { 0 };
    let len = n + half;
    if n == 0 {
        return Ok(Vec::new());
    }
    Ok((0..len)
        .map(|k| {
            let offset = if k < n - half {
                (n - k) as f64
            } else {
                (len - k) as f64 / 2.
            };
            let gain = if ramp {
                low * (high / low).powf(k as f64 / (len - 1).max(1) as f64)
            } else {
                1.
            };
            (first - offset * step, offset % per as f64 == 0., gain)
        })
        .collect())
}

#[pyfunction]
fn quiet(heads: Vec<f64>, tails: Vec<f64>, threshold: f64) -> PyResult<Vec<usize>> {
    if heads.len() != tails.len() {
        return Err(PyValueError::new_err("pause levels"));
    }
    let mut result = Vec::new();
    for (i, level) in heads.iter().enumerate() {
        if *level < threshold
            || (i + 1 < heads.len() && heads[i + 1] < threshold && tails[i] < threshold)
        {
            result.push(i);
        }
    }
    let mut end = heads.len();
    while end > 0 && result.last() == Some(&(end - 1)) {
        result.pop();
        end -= 1;
    }
    Ok(result)
}

#[pyfunction]
#[pyo3(signature=(audio, spans, subtract=None))]
fn levels(
    py: Python<'_>,
    audio: Samples,
    spans: Vec<(usize, usize)>,
    subtract: Option<Vec<(Samples, f32)>>,
) -> PyResult<Vec<f64>> {
    let channels = audio.as_array().ncols();
    let x = audio.as_slice()?;
    let frames = audio.as_array().nrows();
    let mut lanes = Vec::new();
    for (part, amount) in subtract.iter().flatten() {
        if part.as_array().dim() != audio.as_array().dim() {
            return Err(PyValueError::new_err("stem length or channels"));
        }
        lanes.push((part.as_slice()?, *amount));
    }
    Ok(py.detach(|| {
        spans
            .into_iter()
            .map(|(a, b)| {
                let (a, b) = (a.min(frames) * channels, b.min(frames) * channels);
                if a >= b {
                    return f64::INFINITY;
                }
                let mut sums = [0f64; 8];
                // Subtract the muted stems in cache-sized tiles. Never allocate
                // a second song just to locate silent bars.
                let mut scratch = [0f32; 2048];
                let mut tail = 0.;
                for lo in (a..b).step_by(scratch.len()) {
                    let hi = b.min(lo + scratch.len());
                    let mut block = &x[lo..hi];
                    if !lanes.is_empty() {
                        let dst = &mut scratch[..hi - lo];
                        dst.copy_from_slice(block);
                        for &(part, amount) in &lanes {
                            for (v, &s) in dst.iter_mut().zip(&part[lo..hi]) {
                                *v -= s * amount;
                            }
                        }
                        block = dst;
                    }
                    let (chunks, rest) = block.as_chunks::<8>();
                    for chunk in chunks {
                        for i in 0..8 {
                            sums[i] += (chunk[i] as f64).powi(2);
                        }
                    }
                    tail += rest.iter().map(|&v| (v as f64).powi(2)).sum::<f64>();
                }
                let total = sums.iter().sum::<f64>() + tail;
                20. * ((total / (b - a) as f64).sqrt() + 1e-12).log10()
            })
            .collect()
    }))
}

#[pyfunction]
fn attacks<'p>(
    py: Python<'p>,
    audio: Samples,
    hop: usize,
    lag: usize,
    scale: f64,
) -> PyResult<Bound<'p, PyArray1<f64>>> {
    attack_envelope(py, audio, hop, lag, scale, 1.)
}

#[pyfunction]
fn attacks_i16<'p>(
    py: Python<'p>,
    audio: PyReadonlyArray2<'_, i16>,
    hop: usize,
    lag: usize,
    scale: f64,
) -> PyResult<Bound<'p, PyArray1<f64>>> {
    // Scale once per block. PCM16 values are exact powers-of-two fractions.
    attack_envelope(py, audio, hop, lag, scale, 1. / (32768. * 32768.))
}

fn attack_envelope<'p, T: numpy::Element + Copy + Sync + Into<f64>>(
    py: Python<'p>,
    audio: PyReadonlyArray2<'_, T>,
    hop: usize,
    lag: usize,
    scale: f64,
    normalization: f64,
) -> PyResult<Bound<'p, PyArray1<f64>>> {
    let width = hop
        .checked_mul(audio.as_array().ncols())
        .filter(|&n| n > 0)
        .ok_or_else(|| PyValueError::new_err("invalid hop"))?;
    let data = audio.as_slice()?;
    let mut e = py.detach(|| {
        data.chunks_exact(width)
            .map(|frame| {
                let mut sums = [0f64; 8];
                // Independent accumulators allow vector loads without changing
                // the reduction order at non-integral millisecond rates.
                let (chunks, tail) = frame.as_chunks::<8>();
                for chunk in chunks {
                    for i in 0..8 {
                        sums[i] += chunk[i].into().powi(2);
                    }
                }
                for (sum, &v) in sums.iter_mut().zip(tail) {
                    *sum += v.into().powi(2);
                }
                let mean = sums.iter().sum::<f64>() * normalization / width as f64;
                if scale == 0. {
                    (1e-8 + mean).ln()
                } else {
                    (scale * mean).ln_1p()
                }
            })
            .collect::<Vec<_>>()
    });
    let n = e.len().saturating_sub(lag);
    for i in 0..n {
        e[i] = e[i + lag] - e[i];
    }
    e.truncate(n);
    Ok(e.into_pyarray(py))
}

type Piece = (f64, f64, f64, f64, f64);
#[pyfunction]
fn timeline(
    duration: f64,
    speed: f64,
    edits: Vec<(f64, f64, Option<f64>)>,
) -> PyResult<Vec<Piece>> {
    let mut edges = vec![0., duration];
    for &(a, b, _) in &edits {
        edges.extend([a, b]);
    }
    edges.sort_by(f64::total_cmp);
    edges.dedup();
    let mut pieces: Vec<Piece> = Vec::new();
    let mut at = 0.;
    for w in edges.windows(2) {
        let (a, b) = (w[0], w[1]);
        let mut active = edits.iter().filter(|&&(lo, hi, _)| lo <= a && a < hi);
        let Some(rate) = active.next().map_or(Some(speed), |v| v.2) else {
            continue;
        };
        if active.any(|v| v.2.is_none()) {
            continue;
        }
        if !rate.is_finite() || rate <= 0. {
            return Err(PyValueError::new_err("invalid speed"));
        }
        let end = at + (b - a) / rate;
        if let Some(last) = pieces.last_mut()
            && last.1 == a
            && last.2 == rate
        {
            last.1 = b;
            last.4 = end;
        } else {
            pieces.push((a, b, rate, at, end));
        }
        at = end;
    }
    Ok(pieces)
}

pub(super) fn percentile(x: &mut [f64], q: f64) -> f64 {
    x.sort_unstable_by(f64::total_cmp);
    let i = (x.len() - 1) as f64 * q;
    let a = x[i.floor() as usize];
    a + i.fract() * (x[i.ceil() as usize] - a)
}

fn line(points: &[(f64, f64)]) -> (f64, f64) {
    let n = points.len() as f64;
    let mean_x = points.iter().map(|p| p.0).sum::<f64>() / n;
    let mean_y = points.iter().map(|p| p.1).sum::<f64>() / n;
    let mut xx = 0.;
    let mut xy = 0.;
    for &(x, y) in points {
        xx += (x - mean_x).powi(2);
        xy += (x - mean_x) * (y - mean_y);
    }
    let slope = xy / xx;
    (slope, mean_y - mean_x * slope)
}

/// Beat slots can have gaps when an onset is missing. Fit in source seconds.
fn median(values: &mut [f64]) -> f64 {
    values.sort_unstable_by(f64::total_cmp);
    let mid = values.len() / 2;
    (values[(values.len() - 1) / 2] + values[mid]) * 0.5
}

#[pyfunction]
fn grid_differences(
    current: PyReadonlyArray1<'_, f64>,
    automatic: PyReadonlyArray1<'_, f64>,
) -> PyResult<Vec<(f64, f64, f64, f64)>> {
    let (x, y) = (current.as_slice()?, automatic.as_slice()?);
    let mut rows = Vec::new();
    if x.len() < 2 || y.len() < 2 || x == y {
        return Ok(rows);
    }
    let mut scratch = Vec::with_capacity(17);
    // Windows share one endpoint so a change at the seam is visible on both sides.
    for i in (0..x.len() - 1).step_by(16) {
        let end = (i + 16).min(x.len() - 1);
        let mut lo = 0;
        let mut hi = 0;
        let mut peak = (x[i], 0.0_f64);
        scratch.clear();
        for (k, &time) in x[i..=end].iter().enumerate() {
            let j = y.partition_point(|&v| v < time).clamp(1, y.len() - 1);
            hi = if (time - y[j - 1]).abs() <= (time - y[j]).abs() {
                j - 1
            } else {
                j
            };
            if k == 0 {
                lo = hi;
            }
            let offset = time - y[hi];
            if offset.abs() > peak.1.abs() {
                peak = (time, offset);
            }
            scratch.push(offset.abs());
        }
        if hi <= lo {
            continue;
        }
        let shift = median(&mut scratch);
        let mut period = |times: &[f64]| {
            scratch.clear();
            scratch.extend(times.windows(2).map(|w| w[1] - w[0]));
            median(&mut scratch)
        };
        let p = period(&x[i..=end]);
        let q = period(&y[lo..=hi]);
        if p > 0.
            && q > 0.
            && (shift > 0.025_f64.max(0.07 * q)
                || peak.1.abs() > 0.24 * q
                || (p / q - 1.).abs() > 0.04
                || (hi - lo).abs_diff(end - i) >= 2)
        {
            rows.push((peak.0, 60. / p, 60. / q, peak.1));
        }
    }
    Ok(rows)
}

#[pyfunction]
fn grid_line(
    slots: PyReadonlyArray1<'_, f64>,
    beats: PyReadonlyArray1<'_, f64>,
) -> PyResult<(f64, f64, f64)> {
    let (slots, beats) = (slots.as_slice()?, beats.as_slice()?);
    if slots.len() != beats.len() || slots.len() < 3 || slots.first() == slots.last() {
        return Err(PyValueError::new_err("invalid beat slots"));
    }
    let points: Vec<_> = slots.iter().copied().zip(beats.iter().copied()).collect();
    let (slope, phase) = line(&points);
    let variance = points
        .iter()
        .map(|&(x, y)| (y - (phase + x * slope)).powi(2))
        .sum::<f64>()
        / points.len() as f64;
    Ok((slope, phase, variance.sqrt()))
}

// Include half beats, but require at least three whole intervals as evidence.
#[pyfunction]
fn fit_pulse(points: PyReadonlyArray1<'_, f64>, period: f64) -> Option<f64> {
    let beats = points.as_slice().ok()?;
    if beats.len() < 9 || !period.is_finite() || period <= 0. {
        return None;
    }
    let mut pairs = Vec::with_capacity(beats.len());
    pairs.push((0., beats[0]));
    let mut slot = 0.;
    let mut whole = 0;
    for w in beats.windows(2) {
        let step = ((w[1] - w[0]) * 2. / period).round_ties_even();
        if !step.is_finite() || step < 1. {
            return None;
        }
        if step == 2. {
            whole += 1;
        }
        slot += step * 0.5;
        pairs.push((slot, w[1]));
    }
    if whole < 3 || slot < 7. {
        return None;
    }
    let (slope, phase) = line(&pairs);
    let mut errors: Vec<_> = pairs
        .iter()
        .map(|&(x, y)| (y - (phase + x * slope)).abs())
        .collect();
    ((slope / period - 1.).abs() <= 0.2 && percentile(&mut errors, 0.95) <= 0.075 * slope)
        .then_some(slope)
}

// First sustained rise after a low noise floor. Reject isolated pick transients.
#[pyfunction]
fn attack_edge(audio: Samples, center: usize, ms: usize) -> Option<(usize, bool)> {
    let a = audio.as_array();
    if ms == 0 || center < 2 || center >= a.nrows() || a.ncols() == 0 || ms > a.nrows() / 13 {
        return None;
    }
    let mut sum = 0.;
    let mut energy = Vec::with_capacity(a.nrows() + 1);
    energy.push(0.);
    for row in a.rows() {
        sum += row.iter().map(|&v| (v * v) as f64).sum::<f64>() / row.len() as f64;
        energy.push(sum);
    }
    let width = 4 * ms;
    let db: Vec<_> = energy[width..]
        .iter()
        .zip(&energy)
        .map(|(hi, lo)| 10. * ((hi - lo) / width as f64 + 1e-12).log10())
        .collect();
    let floor = percentile(&mut db[..(18 * ms).min(center / 2)].to_vec(), 0.5).max(-65.);
    let left = center.saturating_sub(25 * ms);
    let right = (center + 25 * ms).min(db.len());
    if !db
        .get(left..right)?
        .iter()
        .any(|&v| v >= (-46_f64).max(floor + 6.))
    {
        return None;
    }
    let mut consecutive = 0;
    for i in left..db.len() {
        if db[i] >= floor + 2. {
            consecutive += 1;
        } else {
            consecutive = 0;
        }
        if consecutive >= 9 * ms {
            let at = i + 1 - 9 * ms;
            if at >= right {
                break;
            }
            if db[at] > floor + 3. {
                return (at > left).then_some((at + 2 * ms, floor <= -55.));
            }
        }
    }
    None
}

// A louder subdivision may win a local search. Only accept a stable line
// supported by all eleven attacks, including the two outliers allowed in the fit.
#[pyfunction]
fn drum_line(
    attacks: PyReadonlyArray1<'_, f64>,
    times: Vec<f64>,
    start: f64,
    hop: usize,
    sr: usize,
    period: f64,
) -> Option<Vec<f64>> {
    let flux = attacks.as_slice().ok()?;
    if times.len() != 11 || sr == 0 || hop == 0 || period <= 0. {
        return None;
    }
    let radius = 0.18 * period;
    let at = |i: usize| start + (i + 3) as f64 * hop as f64 / sr as f64;
    let edge = |time: f64| {
        let mut lo = 0;
        let mut hi = flux.len();
        while lo < hi {
            let mid = (lo + hi) / 2;
            if at(mid) < time {
                lo = mid + 1;
            } else {
                hi = mid;
            }
        }
        lo
    };
    let mut peaks = [0.; 11];
    let mut strength = [0.; 11];
    for (i, &time) in times.iter().enumerate() {
        let mut best = 1.;
        let mut peak = None;
        for j in edge(time - radius)..edge(time + radius) {
            if flux[j] > best || (peak.is_none() && flux[j] == best) {
                best = flux[j];
                peak = Some(j);
            }
        }
        peaks[i] = at(peak?);
        strength[i] = best;
    }
    let mut gaps = std::array::from_fn::<_, 10, _>(|i| peaks[i + 1] - peaks[i]);
    let step = percentile(&mut gaps, 0.5);
    let mut origins = std::array::from_fn::<_, 11, _>(|i| peaks[i] - i as f64 * step);
    let phase = percentile(&mut origins, 0.5);
    let close: Vec<_> = peaks
        .iter()
        .enumerate()
        .map(|(i, &t)| (i as f64, t))
        .filter(|&(x, y)| (y - (phase + x * step)).abs() < 0.025 * period)
        .collect();
    if close.len() < 9 {
        return None;
    }
    let (step, phase) = line(&close);
    if (step / period - 1.).abs() > 0.04 {
        return None;
    }
    let mut fitted = Vec::with_capacity(11);
    for (i, t) in times.iter().enumerate() {
        let beat = phase + i as f64 * step;
        let range = edge(beat - 0.015 * period)..edge(beat + 0.015 * period);
        if (beat - t).abs() > radius
            || !flux[range]
                .iter()
                .any(|&v| v >= (0.65 * strength[i]).max(1.))
        {
            return None;
        }
        fitted.push(beat);
    }
    Some(fitted)
}

/// Symmetric RGBA waveform. Avoid a second full-sized comparison mask.
#[pyfunction]
fn wave_pixels<'p>(
    py: Python<'p>,
    half: PyReadonlyArray1<'_, f32>,
    colors: PyReadonlyArray1<'_, u32>,
    height: usize,
) -> PyResult<Bound<'p, PyArray2<u32>>> {
    let half = half.as_slice()?;
    let colors = colors.as_slice()?;
    let w = half.len();
    if w == 0
        || height == 0
        || !(colors.len() == 1 || colors.len() == w)
        || w.saturating_mul(height) > isize::MAX as usize / 4
    {
        return Err(PyValueError::new_err("invalid waveform dimensions"));
    }
    let pixels = py.detach(|| {
        let mut buf = vec![0u32; w * height];
        let solid = colors[0];
        for y in 0..height.div_ceil(2) {
            let d = (height - 1 - 2 * y) as f32 * 0.5;
            let row = &mut buf[y * w..(y + 1) * w];
            if colors.len() == 1 {
                for (px, &amplitude) in row.iter_mut().zip(half) {
                    *px = if amplitude >= d { solid } else { 0 };
                }
            } else {
                for ((px, &amplitude), &color) in row.iter_mut().zip(half).zip(colors) {
                    *px = if amplitude >= d { color } else { 0 };
                }
            }
            if y != height - 1 - y {
                buf.copy_within(y * w..(y + 1) * w, (height - 1 - y) * w);
            }
        }
        Array2::from_shape_vec((height, w), buf).unwrap()
    });
    Ok(pixels.into_pyarray(py))
}

#[pyfunction]
fn peaks_ms<'p>(py: Python<'p>, audio: Samples, sr: usize) -> PyResult<Bound<'p, PyArray1<f32>>> {
    let channels = audio.as_array().ncols();
    if sr < 1000 || channels == 0 {
        return Err(PyValueError::new_err("invalid rate or channels"));
    }
    let x = audio.as_slice()?;
    let bins = audio.as_array().nrows() * 1000 / sr;
    let peaks = py.detach(|| {
        (0..bins)
            .map(|i| {
                let start = i * sr / 1000 * channels;
                let end = if i + 1 == bins {
                    x.len()
                } else {
                    (i + 1) * sr / 1000 * channels
                };
                x[start..end].iter().fold(0f32, |peak, s| peak.max(s.abs()))
            })
            .collect::<Vec<_>>()
    });
    Ok(peaks.into_pyarray(py))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    detection::register(m)?;
    edits::register(m)?;
    m.add_function(wrap_pyfunction!(peaks_ms, m)?)?;
    m.add_function(wrap_pyfunction!(wave_pixels, m)?)?;
    m.add_function(wrap_pyfunction!(grid_differences, m)?)?;
    m.add_function(wrap_pyfunction!(grid_line, m)?)?;
    m.add_function(wrap_pyfunction!(fit_pulse, m)?)?;
    m.add_function(wrap_pyfunction!(attack_edge, m)?)?;
    m.add_function(wrap_pyfunction!(drum_line, m)?)?;
    m.add_function(wrap_pyfunction!(pulses, m)?)?;
    m.add_function(wrap_pyfunction!(count_grid, m)?)?;
    m.add_function(wrap_pyfunction!(quiet, m)?)?;
    m.add_function(wrap_pyfunction!(levels, m)?)?;
    m.add_function(wrap_pyfunction!(attacks, m)?)?;
    m.add_function(wrap_pyfunction!(attacks_i16, m)?)?;
    m.add_function(wrap_pyfunction!(timeline, m)?)
}
