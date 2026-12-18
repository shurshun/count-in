// Work in source seconds throughout. A frame is a vote for both a pulse
// and a grouping. A single dissenting frame need not be a tempo change.
use super::*;

type Frame = (f64, f64, String, bool, bool);
fn compatible(a: &Frame, b: &Frame) -> bool {
    a.2 == b.2 && a.3 == b.3 && a.4 == b.4
}

#[pyfunction]
fn tempo_frames(
    beats: PyReadonlyArray1<'_, f64>,
    downs: PyReadonlyArray1<'_, f64>,
    duration: f64,
    reference: f64,
    default_meter: String,
) -> PyResult<Vec<Frame>> {
    let (beats, downs) = (beats.as_slice()?, downs.as_slice()?);
    let width = (7. * reference).clamp(2., 4.);
    if !duration.is_finite() || duration > 86400. || !(reference > 0.) {
        return Err(PyValueError::new_err("invalid tempo window"));
    }
    let counts: Vec<_> = downs
        .windows(2)
        .map(|w| {
            let pos = |x: f64| beats.partition_point(|&t| t < x - 0.05);
            ((w[0] + w[1]) * 0.5, pos(w[1]).saturating_sub(pos(w[0])))
        })
        .collect();
    let mut groups: Vec<Vec<Frame>> = Vec::new();
    let mut scratch = Vec::new();
    for i in 0..(duration / width).ceil() as usize {
        let at = i as f64 * width;
        let mid = at + width / 2.;
        let lo = beats.partition_point(|&v| v < (mid - width).max(0.));
        let hi = beats.partition_point(|&v| v < mid + width);
        scratch.clear();
        scratch.extend(
            beats[lo..hi]
                .windows(2)
                .map(|w| w[1] - w[0])
                .filter(|d| (0.09..=2.2).contains(d)),
        );
        let raw = if scratch.is_empty() {
            reference
        } else {
            median(&mut scratch)
        };
        let mut p = if raw < reference * 0.63 {
            raw * 2.
        } else if raw > reference * 1.75 {
            raw / 2.
        } else {
            raw
        };
        let stable = scratch.len() >= 4
            && scratch
                .iter()
                .filter(|&&v| (v / raw - 1.).abs() < 0.11)
                .count()
                * 100
                >= 65 * scratch.len();
        let mut hist = [0usize; 13];
        let mut total = 0;
        let start = counts.partition_point(|&(t, _)| t < mid - 2. * width);
        for &(t, k) in &counts[start..] {
            if t > mid + 2. * width {
                break;
            }
            if (1..=12).contains(&k) {
                hist[k] += 1;
                total += 1;
            }
        }
        let mode = (1..=12).max_by_key(|&k| (hist[k], 12 - k)).unwrap();
        let meter = if total >= 3 && 4 * hist[mode] >= 3 * total {
            match mode {
                3 => Some("3/4"),
                4 => Some("4/4"),
                6 if raw * 3. <= 2. => {
                    p = raw * 3.;
                    Some("6/8")
                }
                _ => None,
            }
        } else {
            None
        };
        let f = (
            at,
            (60. / p).clamp(30., 320.),
            meter.unwrap_or(&default_meter).to_owned(),
            stable,
            meter.is_some(),
        );
        if let Some(prev) = groups.last_mut()
            && compatible(&f, &prev[0])
        {
            scratch.clear();
            scratch.extend(prev.iter().map(|x| x.1));
            if !stable || (f.1 / median(&mut scratch) - 1.).abs() < 0.065 {
                prev.push(f);
                continue;
            }
        }
        groups.push(vec![f]);
    }
    let mut concise: Vec<Vec<Frame>> = Vec::new();
    for g in groups {
        if let Some(prev) = concise.last_mut()
            && (g.len() == 1
                || (compatible(&g[0], &prev[0]) && (g[0].1 / prev[0].1 - 1.).abs() < 0.065))
        {
            prev.extend(g);
        } else {
            concise.push(g)
        }
    }
    Ok(concise
        .into_iter()
        .map(|g| {
            let mut f = g[0].clone();
            scratch.clear();
            scratch.extend(g.iter().filter(|x| compatible(x, &f)).map(|x| x.1));
            f.1 = median(&mut scratch);
            f
        })
        .collect())
}

#[pyfunction]
fn opening_grid(
    beats: PyReadonlyArray1<'_, f64>,
    downs: PyReadonlyArray1<'_, f64>,
    period: f64,
    limit: usize,
) -> Option<(f64, f64, f64, f64, usize, f64)> {
    let beats = beats.as_slice().ok()?;
    let downs = downs.as_slice().ok()?;
    if beats.is_empty()
        || downs.len() < 5
        || period <= 0.
        || (beats[0] - downs[0]).abs() > 0.1 * period
    {
        return None;
    }
    let mut points = Vec::with_capacity(8);
    for slot in 0..8 {
        let distance = |x: f64| ((x - beats[0]) / period - slot as f64).abs();
        let &near = beats
            .iter()
            .take(limit)
            .min_by(|&&a, &&b| distance(a).total_cmp(&distance(b)))?;
        if distance(near) < 0.18 {
            points.push((slot as f64, near))
        }
    }
    if points.len() < 7 {
        return None;
    }
    let (p, phase) = line(&points);
    if phase < 0. || (p / period - 1.).abs() > 0.05 || (phase - downs[0]).abs() > 0.06 * p {
        return None;
    }
    let supported = (8..16)
        .filter(|&i| {
            beats
                .iter()
                .take(32)
                .any(|&x| ((x - phase) / p - i as f64).abs() < 0.12)
        })
        .count();
    if supported < 6 {
        return None;
    }
    let mut found = None;
    'width: for width in 2..=8 {
        let mut votes = 0;
        for bar in 1..=4 {
            let (i, gap) = downs
                .iter()
                .take(8)
                .enumerate()
                .skip(1)
                .map(|(i, &x)| (i, ((x - phase) / p - (bar * width) as f64).abs()))
                .min_by(|a, b| a.1.total_cmp(&b.1))?;
            if gap > 0.15 {
                continue 'width;
            }
            votes = i;
        }
        if found.is_some() {
            return None;
        }
        let error = points
            .iter()
            .map(|&(k, t)| (t - (phase + k * p)).powi(2))
            .sum::<f64>();
        found = Some((
            p,
            phase,
            (error / points.len() as f64).sqrt(),
            points.len() as f64 / 8.,
            width,
            4. / votes as f64,
        ));
    }
    found
}

type Section = (f64, f64, bool, String);
#[pyfunction]
fn bridge_offbeats(
    mut times: numpy::PyReadwriteArray1<'_, f64>,
    nominal: PyReadonlyArray1<'_, f64>,
    sections: Vec<Section>,
    detected: PyReadonlyArray1<'_, f64>,
) -> PyResult<()> {
    let (times, nominal, detected) = (
        times.as_slice_mut()?,
        nominal.as_slice()?,
        detected.as_slice()?,
    );
    if times.len() != nominal.len() || sections.is_empty() {
        return Err(PyValueError::new_err("invalid beat grid"));
    }
    let jumps: Vec<_> = times
        .windows(2)
        .enumerate()
        .filter_map(|(i, w)| {
            let gap = (w[1] - w[0]) / nominal[i];
            ((gap - 1.).abs() > 0.35).then_some((i, gap < 1.))
        })
        .collect();
    let section = |t: f64| sections.partition_point(|s| s.0 <= t).saturating_sub(1);
    for pair in jumps.windows(2) {
        let ((i, early), (j, late)) = (pair[0], pair[1]);
        if i < 3 || j + 4 >= times.len() || !(4..=32).contains(&(j - i)) || early == late {
            continue;
        }
        let (a, b) = (times[i - 3], times[j + 4]);
        let step = (times[j + 1] - times[i]) / (j + 1 - i) as f64;
        let left = section(a);
        let right = section(b);
        if left > right
            || step <= 0.
            || sections[left..=right]
                .iter()
                .any(|s| !s.2 || s.3 != sections[left].3 || (s.1 / step - 1.).abs() > 0.04)
        {
            continue;
        }
        let shift = if early { -0.5 } else { 0.5 };
        if (i - 3..=j + 4).any(|k| {
            let expected = if k > i && k <= j { shift } else { 0. };
            ((times[k] - times[i]) / step - (k as f64 - i as f64) - expected).abs() > 0.09
        }) {
            continue;
        }
        let lo = detected.partition_point(|&x| x < a);
        let hi = detected.partition_point(|&x| x < b);
        if hi < lo + j - i
            || detected[lo..hi].iter().any(|&t| {
                let slot = (t - times[i]) / step;
                (slot - (2. * slot).round_ties_even() / 2.).abs() > 0.09
            })
        {
            continue;
        }
        for k in i + 1..=j {
            times[k] = times[i] + (k - i) as f64 * step;
        }
    }
    Ok(())
}

// Only automatic, same-metre boundaries are supplied. Keep the original
// indices until all neighbours have been examined, then drop duplicate ticks.
type Seam = (f64, f64, f64, f64, f64);
#[pyfunction]
fn repair_seams(
    mut times: numpy::PyReadwriteArray1<'_, f64>,
    seams: Vec<Seam>,
) -> PyResult<Vec<usize>> {
    let t = times.as_slice_mut()?;
    let mut removed = Vec::new();
    for (left, start, end, lp, rp) in seams {
        let j = t.partition_point(|x| *x < start - 1e-6);
        if j < 3
            || j + 3 >= t.len()
            || (t[j] - start).abs() > 1e-5
            || t[j - 3] < left
            || t[j + 3] >= end
        {
            continue;
        }
        let p = ((t[j - 2] - t[j - 3]) + (t[j - 1] - t[j - 2])) * 0.5;
        let (prev, gap, next, second) = (
            t[j - 1] - t[j - 2],
            t[j] - t[j - 1],
            t[j + 1] - t[j],
            t[j + 2] - t[j + 1],
        );
        let q = percentile(&mut [next, second, t[j + 3] - t[j + 2]], 0.5);
        if p.min(q) <= 0. || (p / lp - 1.).abs() > 0.35 || (q / rp - 1.).abs() > 0.25 {
            continue;
        }
        let close = (p / q - 1.).abs() < 0.08;
        if close && gap / p > 0.4 && gap / p < 0.6 {
            let stop = (j + 33).min(t.len());
            let run = &mut t[j - 1..stop];
            let short = run
                .windows(2)
                .enumerate()
                .filter(|(_, w)| {
                    let d = (w[1] - w[0]) / q;
                    d > 0.4 && d < 0.6
                })
                .nth(1);
            if let Some((n, _)) = short {
                let step = (run[n + 1] - run[0]) / n as f64;
                if (step / q - 1.).abs() < 0.06
                    && run[n + 1] >= start
                    && run[n + 1] < end
                    && (1..=n).all(|k| ((run[k] - run[0]) / step - (k as f64 - 0.5)).abs() < 0.12)
                {
                    removed.push(j);
                    for k in 2..=n {
                        run[k] = run[0] + step * (k - 1) as f64;
                    }
                    continue;
                }
            }
        }
        if gap + next < 1.18 * q && gap.max(next) < 0.75 * q {
            removed.push(j);
        } else if gap < 0.7 * p && prev + gap < 1.16 * q && prev.max(gap) < 0.8 * q {
            removed.push(j - 1);
        } else if gap < 0.76 * p.min(q) {
            if close
                && t[j..(j + 34).min(t.len())]
                    .windows(2)
                    .any(|w| w[1] - w[0] > 1.35 * q)
            {
                continue;
            }
            if gap < 0.5 * p {
                removed.push(j - 1);
            }
            if gap > 0.2 * p && j >= 4 && t[j - 4] >= left {
                let slots = if removed.contains(&(j - 1)) { 3 } else { 4 };
                let step = (t[j] - t[j - 4]) / slots as f64;
                for k in 1..slots {
                    t[j - 4 + k] = t[j - 4] + step * k as f64;
                }
            }
        } else if next < 0.65 * q && (second / q - 1.).abs() < 0.12 {
            if next < 0.5 * q {
                removed.push(j + 1);
                t[j + 2] = (t[j] + t[j + 3]) * 0.5;
            } else {
                let step = (t[j + 3] - t[j]) / 3.;
                t[j + 1] = t[j] + step;
                t[j + 2] = t[j] + 2. * step;
            }
        }
    }
    Ok(removed)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(repair_seams, m)?)?;
    m.add_function(wrap_pyfunction!(tempo_frames, m)?)?;
    m.add_function(wrap_pyfunction!(opening_grid, m)?)?;
    m.add_function(wrap_pyfunction!(bridge_offbeats, m)?)
}
