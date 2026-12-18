use super::*;

// Source intervals are half-open. At a cut both edges have the same output
// time; only the right edge can contribute a metronome hit.
#[pyfunction]
fn metronome(
    bars: Vec<(Vec<f64>, bool)>,
    mut spans: Vec<(f64, f64)>,
    pieces: Option<Vec<Piece>>,
    speed: f64,
) -> Vec<(f64, bool)> {
    spans.sort_unstable_by(|a, b| a.0.total_cmp(&b.0));
    let mut right = f64::NEG_INFINITY;
    for (_, end) in &mut spans {
        right = right.max(*end);
        *end = right;
    }
    let mut out = Vec::with_capacity(bars.len() * 4);
    for (times, strong) in bars {
        for (i, t) in times.into_iter().enumerate() {
            let time = match &pieces {
                None => t,
                Some(_) if t < 0. => t / speed,
                Some(p) => {
                    let Some(&(a, _, rate, start, _)) = p.get(p.partition_point(|s| s.1 <= t))
                    else {
                        continue;
                    };
                    if t < a {
                        continue;
                    }
                    start + (t - a) / rate
                }
            };
            let j = spans.partition_point(|s| s.0 - 1e-8 <= time);
            if j == 0 || time >= spans[j - 1].1 - 1e-8 {
                out.push((time, strong && i == 0));
            }
        }
    }
    out
}

type Region = (i64, i64, f64, i64, i64, i64);

#[pyfunction]
fn stretch_regions(
    pieces: Vec<Piece>,
    duration: f64,
    speed: f64,
    fade_ms: f64,
    sr: f64,
    start: f64,
    end: f64,
) -> PyResult<Vec<Region>> {
    if !(sr > 0. && sr <= 1e6 && speed > 0. && start.abs() < 1e9 && end.abs() < 1e9)
        || pieces
            .iter()
            .any(|p| p.2 <= 0. || p.3.abs() > 1e9 || p.4.abs() > 1e9)
    {
        return Err(PyValueError::new_err("invalid audio region"));
    }
    let offset = (start * sr).round_ties_even();
    let mut spans: Vec<_> = pieces
        .iter()
        .copied()
        .filter(|p| p.0.max(start).max(0.) < p.1.min(end))
        .collect();
    if duration.max(start) < end {
        let length = pieces.last().map_or(0., |s| s.4);
        spans.push((
            duration,
            end,
            speed,
            length,
            length + (end - duration) / speed,
        ));
    }
    let mut out = Vec::with_capacity(spans.len());
    for (k, &(left, right, rate, origin, _)) in spans.iter().enumerate() {
        let (a, b) = (left.max(start).max(0.), right.min(end));
        // Rounding absolute positions rather than individual durations keeps
        // the edit timeline and the exported waveform sample-aligned.
        let frame = |x: f64| ((origin + (x - left) / rate) * sr).round_ties_even();
        let n = (frame(b) - frame(a)) as i64;
        let fade = (n / 2).min((fade_ms * sr / 1000.).round_ties_even() as i64);
        let up = if k == 0 && pieces.first().is_some_and(|p| a == p.0) && a > 0. {
            fade.min((0.002 * sr / rate).round_ties_even() as i64)
        } else if k > 0 && a > spans[k - 1].1 + 1e-8 {
            fade
        } else {
            0
        };
        let down = if k + 1 < spans.len() && b < spans[k + 1].0 - 1e-8 {
            fade
        } else {
            0
        };
        out.push((
            (a * sr).round_ties_even() as i64 - offset as i64,
            (b * sr).round_ties_even() as i64 - offset as i64,
            rate,
            n,
            up,
            down,
        ));
    }
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(metronome, m)?)?;
    m.add_function(wrap_pyfunction!(stretch_regions, m)?)
}
