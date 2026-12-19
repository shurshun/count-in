"""Editable rhythm sections in source seconds. A section's beat phase is independent of its edges."""

from bisect import bisect_right
from dataclasses import dataclass, replace
import math

import numpy as np

from .render import meter_shape
from .zones import Bar, _native_pcm
from . import tone


@dataclass(frozen=True)
class Section:
    start: float
    bpm: float  # pulses/minute: dotted quarters in 6/8
    meter: str
    anchor: float  # the unshifted time of a first beat of a bar
    shift: float = 0.0
    certain: bool = True
    meter_known: bool = False
    fixed: bool = False  # manual BPM; pulses follow the exact edited grid
    meter_manual: bool = False
    pickup_start: float | None = None  # source time of the entrance in an imported pickup

    @property
    def period(self):
        return 60 / self.bpm


def constant_tempo(sections, first, bpm):
    """Keep the entrance and metre changes on one pulse grid."""
    result = []
    for s in sections:
        if result and s.meter == result[-1].meter:
            continue
        anchor = first if not result else first + math.ceil((s.start - first) * bpm / 60 - 1e-8) * 60 / bpm
        result.append(replace(s, bpm=bpm, anchor=anchor, shift=0., fixed=True, certain=True))
    return result


def index(sections, t):
    return max(0, bisect_right([s.start for s in sections], t) - 1)


def changed_sections(sections, detected, duration):
    """Include a changed right boundary even when the tempo values match."""
    def intervals(items):
        return zip(items, [s.start for s in items[1:]] + [duration])

    automatic = set(intervals(detected))
    return {i for i, span in enumerate(intervals(sections)) if span not in automatic}


def restore_section(sections, detected, i, duration, *, marker=None):
    """Restore the automatic rhythm inside one section, keeping other edits."""
    start = sections[i].start
    end = sections[i + 1].start if i + 1 < len(sections) else duration
    first = index(detected, start)
    restored = [replace(detected[first], start=start),
                *(s for s in detected[first + 1:] if s.start < end)]
    # A local BPM reset keeps a manually placed "1" (also used by attack trim).
    # The count-in and the first metronome accent must share that same anchor.
    if marker is not None and start <= marker < end:
        at = index(restored, marker)
        restored[at] = replace(restored[at], anchor=marker)
    automatic_edges = {s.start for s in detected}
    out = []
    for sec in [*sections[:i], *restored, *sections[i + 1:]]:
        if (out and sec.start in (start, end) and sec.start not in automatic_edges
                and replace(sec, start=out[-1].start) == out[-1]):
            continue
        out.append(sec)
    return out


def split(sections, t, duration):
    if t <= 1e-6 or t >= duration - 1e-6 or any(abs(s.start - t) < 1e-6 for s in sections):
        return list(sections)
    i = index(sections, t)
    return [*sections[:i + 1], replace(sections[i], start=t), *sections[i + 1:]]


def tapped_bpm(taps, speed):
    """Monotonic audible-time taps, at the practice speed, converted to original-song pulse BPM."""
    if len(taps) < 3 or speed <= 0:
        return None
    intervals = np.diff(taps)
    period = float(np.median(intervals))
    if period <= 0 or np.mean(np.abs(intervals - period) <= .22 * period) < .67:
        return None
    bpm = 60 / (period * speed)
    return bpm if 30 <= bpm <= 320 else None


def edit_span(sections, a, b, duration, bpm=None, meter=None, grid=()):
    """Split at source-time edges; the right-hand remainder retains its previous phase and pulse."""
    out = split(split(sections, a, duration), b, duration)
    for i, sec in enumerate(out):
        if a - 1e-6 <= sec.start < b - 1e-6:
            # Keep the closest existing bar phase rather than projecting a new BPM from far outside the span.
            bar = sec.period * meter_shape(sec.meter)[0]
            anchor = sec.anchor + sec.shift
            if sec.start > 0:
                anchor += round((sec.start - anchor) / bar) * bar
                nearby = [x.start for x in grid if x.accent and abs(x.start - sec.start) < bar]
                if nearby:
                    anchor = min(nearby, key=lambda x: abs(x - sec.start))
            out[i] = replace(sec, bpm=bpm if bpm is not None else sec.bpm, meter=meter or sec.meter,
                             anchor=anchor if bpm is not None else sec.anchor, shift=0.0 if bpm is not None else sec.shift,
                             fixed=sec.fixed or bpm is not None, certain=sec.certain or bpm is not None,
                             meter_known=sec.meter_known or meter is not None, meter_manual=sec.meter_manual or meter is not None)
    return out


def from_json(rows, duration):
    """Return a complete validated map or None; callers can still restore the rest of a song."""
    if not isinstance(rows, list) or not rows:
        return None
    try:
        out = [Section(**row) for row in rows]
        if out[0].start != 0 or any(not .5 <= s.bpm <= 5120
                                    or not all(math.isfinite(x) for x in (s.start, s.anchor, s.shift))
                                    or not 0 <= s.start < duration or abs(s.anchor) > duration + 30
                                    or abs(s.shift) > duration + 30
                                    or (s.pickup_start is not None and not 0 <= s.pickup_start < duration)
                                    for s in out):
            return None
        for sec in out:
            if not isinstance(sec.meter, str):
                return None
            meter_shape(sec.meter)
        return out if all(a.start < b.start for a, b in zip(out, out[1:])) else None
    except (KeyError, TypeError, ValueError):
        return None


def candidates(beats, downs, duration, first, default_meter):
    """Estimate local pulse and grouping in short overlapping windows. Require sustained changes.

    The predominant interval provides an octave reference through sparse and double-counted passages.
    A two-pulse bar alone cannot identify compound meter. Six consistent subdivisions can support 6/8.
    """
    beats, downs = np.asarray(beats), np.asarray(downs)
    delta = np.diff(beats)
    good = delta[(delta >= 60 / 320) & (delta <= 2)]
    if len(good) < 3:
        return [Section(0.0, 120.0, default_meter, first, certain=False)]
    ordered = np.sort(good)
    reference = float(ordered[np.searchsorted(np.cumsum(ordered), ordered.sum() / 2)])
    # Grouping is estimated per downbeat interval, independently of missing/extra individual detections.
    positions = np.searchsorted(beats, downs - .05)
    counts = np.diff(positions)
    width = max(2.0, min(4.0, 7 * reference))
    if hasattr(tone.native, "tempo_frames") and duration <= 86400:
        frames = tone.native.tempo_frames(np.ascontiguousarray(beats, dtype=float),
                                         np.ascontiguousarray(downs, dtype=float),
                                         duration, reference, default_meter)
    else:
        frames = _tempo_frames(beats, downs, counts, width, duration, reference, default_meter)
    out = []
    for t, bpm, meter, stable, known in frames:
        if not out:
            edge, anchor = 0.0, first
        else:
            near = downs[np.abs(downs - t) <= width]
            edge = float(near[np.argmin(abs(near - t))]) if len(near) else t
            if known and stable:
                n = {"3/4": 3, "4/4": 4, "6/8": 6}[meter]
                pulse = np.diff(downs) / meter_shape(meter)[0]
                fits = (counts == n) & (np.abs(pulse * bpm / 60 - 1) < .12)
                starts = downs[:-1][fits & ~np.r_[False, fits[:-1]]]
                near = starts[np.abs(starts - t) <= 2 * width]
                if len(near):
                    edge = float(near[np.argmin(abs(near - t))])
            if not out[-1].start + .1 < edge < duration:
                continue
            anchor = edge
        # Six subdivisions support a compound pulse but do not by themselves distinguish 6/8 from 6/4.
        out.append(Section(edge, bpm, meter, anchor, certain=stable, meter_known=known and meter != "6/8"))
    return out


def _tempo_frames(beats, downs, counts, width, duration, reference, default_meter):
    centers = (downs[1:] + downs[:-1]) / 2
    frames = []
    for t in np.arange(0, duration, width):
        mid = t + width / 2
        l, r = np.searchsorted(beats, (max(0, mid - width), mid + width))
        ds = np.diff(beats[l:r])
        valid = ds[(ds >= .09) & (ds <= 2.2)]
        raw_period = float(np.median(valid)) if len(valid) else reference
        p = raw_period
        if p < reference * .63:
            p *= 2
        elif p > reference * 1.75:
            p /= 2
        ratios = valid / raw_period
        stable = len(valid) >= 4 and np.mean(np.abs(ratios - 1) < .11) >= .65
        near = counts[(centers >= mid - 2 * width) & (centers <= mid + 2 * width)]
        near = near[(near >= 1) & (near <= 12)]
        n = int(np.bincount(near).argmax()) if len(near) >= 3 else 0
        known = n in (3, 4, 6) and np.mean(near == n) >= .75
        meter = {3: "3/4", 4: "4/4", 6: "6/8"}[n] if known else default_meter
        if known and n == 6:
            # Six detected subdivisions, two compound pulses. A very slow candidate is ambiguous.
            if raw_period * 3 <= 2:
                p = raw_period * 3
            else:
                known, meter = False, default_meter
        frames.append((float(t), float(np.clip(60 / p, 30, 320)), meter, bool(stable), bool(known)))
    groups = []
    for f in frames:
        if groups:
            prev = groups[-1]
            typical = float(np.median([x[1] for x in prev]))
            if f[2:] == prev[-1][2:] and (not f[3] or abs(f[1] / typical - 1) < .065):
                prev.append(f)
                continue
        groups.append([f])
    # Isolated windows often contain a fill or missing beat. Require two windows for a new interpretation.
    concise = []
    for g in groups:
        if concise and len(g) == 1:
            concise[-1].extend(g)
        elif concise and g[0][2:] == concise[-1][0][2:] and abs(g[0][1] / concise[-1][0][1] - 1) < .065:
            concise[-1].extend(g)
        else:
            concise.append(g)
    for g in concise:
        t, _, meter, stable, known = g[0]
        bpm = float(np.median([f[1] for f in g if f[2:] == g[0][2:]]))
        yield t, bpm, meter, stable, known


def _fit_pulse(points, period):
    """Estimate a pulse from the elapsed time over whole and half beats."""
    if len(points) < 9:
        return None
    if tone.native is not None:
        return tone.native.fit_pulse(np.ascontiguousarray(points, dtype=np.float64), period)
    steps = np.rint(np.diff(points) * 2 / period)
    if np.any(steps < 1) or np.count_nonzero(steps == 2) < 3:
        return None
    slots = np.r_[0., np.cumsum(steps)] * .5
    if slots[-1] < 7:
        return None
    slope, phase = np.polyfit(slots, points, 1)
    error = np.abs(points - (phase + slots * slope))
    if abs(slope / period - 1) > .2 or np.percentile(error, 95) > .075 * slope:
        return None
    return float(slope)


def _attacks(audio, hop, lag, scale):
    if _native_pcm(audio):
        return tone.native.attacks(audio, hop, lag, scale)
    blocks = audio[:len(audio)//hop*hop].reshape(len(audio)//hop, -1)
    power = np.mean(blocks * blocks, axis=1)
    energy = np.log1p(scale * power) if scale else np.log(1e-8 + power)
    return energy[lag:] - energy[:-lag]


def _drum_attacks(drums, start, end, step, lag, scale):
    """Retain small onset vectors only for the life of this drum reader."""
    cache = getattr(drums, "features", None)
    key = (start, end, step, lag, scale)
    if cache is not None and key in cache:
        drums.check()
        return cache[key]
    read = getattr(drums, "pcm_page", drums) if hasattr(tone.native, "attacks_i16") else drums
    sample = read(start, end)
    if sample is None:
        return None
    audio, sr = sample
    hop = max(1, round(step * sr))
    if len(audio) // hop <= lag:
        return None
    extractor = tone.native.attacks_i16 if audio.dtype == np.int16 and hasattr(tone.native, "attacks_i16") else _attacks
    result = extractor(audio, hop, lag, scale), len(audio), sr, hop
    if cache is not None and len(cache) < 256:
        cache[key] = result
    return result


def _drum_support(attacks, length, sr, hop, period):
    """Check the pulse and its subdivisions against the drum attack envelope.

    Return None for a quiet or inconclusive recording. A strong competing
    rhythm vetoes the merge, but never defines the bar grouping on its own.
    """
    if length < max(3 * sr, 6 * period * sr):
        return None
    onset = np.maximum(0., attacks)
    if onset.max() < .1:
        return None
    spectrum = np.abs(np.fft.rfft(onset - onset.mean(), 8192))
    ratio = np.fft.rfftfreq(8192, hop / sr) * period
    band = (ratio > .75) & (ratio < 5.)
    peak = spectrum[band].max()
    if peak < 5 * np.median(spectrum[band]):
        return None
    for multiple in (1, 2, 4):
        nearby = np.abs(ratio / multiple - 1) < .015
        if spectrum[nearby].max(initial=0) >= .55 * peak:
            return True
    return False


def _automatic(s):
    return not (s.fixed or s.shift or s.meter_manual or s.pickup_start is not None or s.meter == "6/8")


def _resolve_octaves(sections, beats):
    """A brief change in subdivision is not a new tempo if the old bar clock survives."""
    out = list(sections)
    for i in range(1, len(sections) - 1):
        a, mid, b = sections[i-1:i+2]
        if not all(_automatic(s) and s.meter == a.meter for s in (a, mid, b)):
            continue
        p = (a.period + b.period) / 2
        if abs(a.period - b.period) > .04 * p or not .92 < min(mid.period / p, p / mid.period) * 2 < 1.08:
            continue
        count = (b.start - mid.start) / p
        if not 4 <= count <= 32 or abs(count - round(count)) > .08:
            continue
        if abs((mid.start - a.anchor) / p - round((mid.start - a.anchor) / p)) > .08:
            continue
        lo, hi = np.searchsorted(beats, [mid.start - .025, b.start - .025])
        slots = (beats[lo:hi] - mid.start) / p
        if len(slots) < 3 or np.max(abs(slots * 2 - np.rint(slots * 2))) > .16:
            continue
        # Trust an independently identified meter at a sustained new rate.
        if mid.certain and mid.meter_known:
            continue
        out[i] = replace(mid, bpm=60 / p)
    # A transition can be labelled late when the detector initially marks
    # every other beat. Extend the new clock backwards only by complete bars.
    for i in range(1, len(out)):
        left, right = out[i-1:i+1]
        if (not _automatic(left) or not _automatic(right) or left.meter != right.meter
                or left.certain
                or right.start != right.anchor or not 1.4 < left.period / right.period < 2.2):
            continue
        p = right.period
        width = 2 * meter_shape(right.meter)[0]
        start = right.start - width * p
        if start < left.start + 2 * left.period:
            continue
        lo, hi = np.searchsorted(beats, [start - .1 * p, right.start + .1 * p])
        if hi - lo < 5 or beats[lo] >= right.start:
            continue
        slots = (beats[lo:hi] - right.start) * width / (right.start - beats[lo])
        steps = np.diff(np.rint(slots))
        if (np.max(abs(slots - np.rint(slots))) < .12
                and round(slots[0]) == -width and round(slots[-1]) == 0
                and np.all((steps == 1) | (steps == 2)) and np.count_nonzero(steps == 2) >= 2):
            out[i] = replace(right, start=float(beats[lo]), anchor=float(beats[lo]))
    return out


def _drum_period(attacks, length, sr, hop, period):
    """Find a nearby periodic attack train. Ignore weak peaks and unrelated tempi."""
    n = length // hop
    if n * hop < max(3., 7 * period) * sr:
        return None
    flux = np.maximum(0., attacks)
    if flux.max() < .5:
        return None
    spectrum = np.abs(np.fft.rfft((flux - flux.mean()) * np.hanning(len(flux)), 16384))
    candidates = np.linspace(.88, 1.12, 481) / period
    freq = np.fft.rfftfreq(16384, hop / sr)
    peaks = np.interp(candidates[:, None] * (1, 2, 4), freq, spectrum)
    score = peaks.sum(axis=1)
    best = np.argmax(score)
    if score[best] < 2.5 * np.median(score) or abs(candidates[best] * period - 1) > .035:
        return None
    return period if abs(candidates[best] * period - 1) < .001 else 1. / candidates[best]


def _refine_from_drums(sections, duration, drums):
    # Read bounded excerpts throughout long sections, including the final bars.
    out = []
    for i, sec in enumerate(sections):
        end = sections[i+1].start if i+1 < len(sections) else duration
        if _automatic(sec) and end - sec.start >= 4:
            periods = []
            bounds = np.linspace(sec.start, end, math.ceil((end - sec.start) / 8) + 1)
            for a, b in zip(bounds, bounds[1:]):
                sample = _drum_attacks(drums, a, b, .005, 2, 1e5)
                if sample is None:
                    continue
                p = _drum_period(*sample, sec.period)
                if p is not None:
                    periods.append(p)
            if periods and len(periods) * 2 >= len(bounds) - 1:
                period = float(np.median(periods))
                if abs(period / sec.period - 1) >= .001 and np.median(np.abs(np.asarray(periods) / period - 1)) < .01:
                    sec = replace(sec, bpm=60 / period)
        out.append(sec)
    return out


def _near_pulses(times, targets, radius):
    idx = np.searchsorted(times, targets).clip(1, len(times) - 1)
    return np.minimum(abs(times[idx] - targets), abs(times[idx - 1] - targets)) < radius


def _entry_clock(sections, beats, downs):
    """Use the same first pulse for the count-in and the metronome."""
    if len(sections) < 2 or not all(_automatic(s) for s in sections[:2]):
        return sections
    intro, main = sections[:2]
    if main.anchor != main.start or intro.meter != main.meter:
        return sections
    span = main.start - intro.anchor
    if abs(span) < .12 * main.period:
        # A detected edge a few ms before the fitted marker would otherwise
        # be dropped by the playback cutoff, skipping the first accent.
        if len(sections) > 2 and sections[2].start <= intro.anchor:
            return sections
        return [replace(main, start=intro.start, anchor=intro.anchor), *sections[2:]]
    if len(downs) < 5 or len(beats) < 16:
        return sections
    # Sparse opening chords followed by dense subdivisions can produce a
    # spurious short tempo island. Bridge it only between consistent clocks.
    if (len(sections) > 2 and not main.certain and intro.meter == "4/4"
            and abs(main.period / intro.period - 1) > .06):
        after = sections[2]
        bars = round((after.start - intro.anchor) / (4 * intro.period))
        if (4 <= bars <= 12 and _automatic(after) and after.meter == intro.meter
                and after.anchor == after.start and abs(intro.period / after.period - 1) < .03):
            step = (after.start - intro.anchor) / (bars * 4)
            predicted = intro.anchor + np.arange(4 * bars) * step
            if (abs(step / intro.period - 1) < .02
                    and np.mean(_near_pulses(downs, predicted[::4], .15 * step)) >= .7
                    and np.mean(_near_pulses(beats, predicted, .15 * step)) >= .7):
                return [replace(intro, bpm=60 / step, certain=False), *sections[2:]]
    if intro.certain or not main.certain or span <= 0 or intro.meter not in ("3/4", "4/4"):
        return sections
    # Echoes can create several peaks per pulse. Test whole-bar lengths
    # against both sets of observations, using the next stable rate as a prior.
    n = meter_shape(intro.meter)[0]
    bars = round(span / (n * main.period))
    if not 4 <= bars <= 16:
        return sections
    step = span / (bars * n)
    if abs(step / main.period - 1) > .1 or abs(step / intro.period - 1) < .1:
        return sections
    predicted = intro.anchor + np.arange(bars * n) * step
    if (np.all(_near_pulses(downs, predicted[::n], .16 * step))
            and np.mean(_near_pulses(beats, predicted, .16 * step)) >= .8):
        return [replace(intro, bpm=60 / step), *sections[1:]]
    return sections


def _bar_runs(sections, beats, downs, duration):
    """Recover sustained rate or bar-phase changes hidden by a long section median."""
    downs = np.asarray(downs)
    sections = _entry_clock(sections, beats, downs)
    if len(downs) < 5 or len(beats) < 16:
        return sections
    out = []
    for i, section in enumerate(sections):
        out.append(section)
        if not _automatic(section) or section.meter not in ("4/4", "3/4"):
            continue
        end = sections[i + 1].start if i + 1 < len(sections) else duration
        n = meter_shape(section.meter)[0]
        p = section.period
        lo, hi = np.searchsorted(downs, [section.anchor - .12*p, end + .12*p])
        marks = downs[lo:hi]
        if len(marks) < 5:
            continue
        steps = np.diff(marks) / n
        windows = np.lib.stride_tricks.sliding_window_view(steps, 4)
        typical = np.median(windows, axis=1)
        valid = (abs(typical / p - 1) < .1) & (np.max(abs(windows / typical[:, None] - 1), axis=1) < .035)
        j = 0
        while j < len(valid):
            if not valid[j]:
                j += 1
                continue
            start = j
            while j + 1 < len(valid) and valid[j + 1] and abs(typical[j + 1] / typical[start] - 1) < .022:
                j += 1
            j += 4
            step = float(np.median(steps[start:j]))
            edge = float(marks[start])
            previous = out[-1]
            entry = previous == section and abs(edge - section.anchor) < .12*p
            rate_change = abs(step / previous.period - 1) >= .025
            if not entry and edge - previous.anchor < (4*n - .25) * previous.period:
                continue
            if not rate_change and (entry or j - start < 6):
                continue

            # Verify intermediate pulses as well as bar lines. A steady run of
            # mislabelled syncopations alone is not sufficient evidence.
            expected = marks[start:j, None] + steps[start:j, None] * np.arange(n)
            if np.mean(_near_pulses(beats, expected, .1 * step)) < .8:
                continue
            if not rate_change:
                # Correct only accents when six successive bars land on the
                # same non-zero beat of the existing grid.
                pulses = _pulses(previous, previous.anchor, min(end, marks[start + 5] + step / 2), beats)
                if not pulses:
                    continue
                times, slots = np.asarray(pulses).T
                check = marks[start:start + 6]
                idx = np.searchsorted(times, check - .10 * step).clip(max=len(times) - 1)
                if (np.any(abs(times[idx] - check) > .10 * step) or slots[idx[0]] % n == 0
                        or np.any(np.diff(slots[idx]) != n)):
                    continue
                edge, step = float(times[idx[0]]), previous.period
            if entry:
                out[-1] = replace(section, bpm=60 / step)
            else:
                out.append(replace(section, start=edge, anchor=edge, bpm=60 / step))
    return out


def refine(sections, beats, duration, drums=None, *, downs=()):
    primary = _refine_pulses(sections, beats, duration, drums)
    return _bar_runs(primary, np.asarray(beats), downs, duration)


def _refine_pulses(sections, beats, duration, drums):
    """Join consistent automatic windows even when the detector changed subdivision."""
    beats = np.asarray(beats)
    sections = _resolve_octaves(sections, beats)
    if len(sections) < 2:
        return _refine_from_drums(sections, duration, drums) if drums else sections
    edges = [s.start for s in sections] + [duration]
    indices = np.searchsorted(beats, np.asarray(edges) - .025)

    def fit(i, end):
        return _fit_pulse(beats[indices[i]:indices[end]], sections[i].period)

    periods = [
        fit(i, i + 1) if _automatic(s) else None
        for i, s in enumerate(sections)
    ]

    def compatible(i, j):
        return (0 <= j < len(sections) and sections[j].meter == sections[i].meter
                and periods[j] is not None and abs(periods[j] - periods[i]) < .01 * min(periods[i], periods[j]))

    # Avoid decoding drums for stable sections with no potential neighbour.
    for i, sec in enumerate(sections):
        if drums is None or periods[i] is None:
            continue
        if sec.certain and not (compatible(i, i - 1) or compatible(i, i + 1)):
            continue
        sample = _drum_attacks(drums, sec.start, edges[i + 1], .005, 2, 0.)
        if sample is not None and _drum_support(*sample, periods[i]) is False:
            periods[i] = None

    out = []
    i = 0
    while i < len(sections):
        left = sections[i]
        period = periods[i]
        end = i + 1
        if period:
            while compatible(i, end) and compatible(end - 1, end):
                end += 1
            # A local BPM match is insufficient. The whole region must fit
            # one clock and land on the next bar without a fractional beat.
            while end > i + 1:
                combined = fit(i, end)
                if combined:
                    bars = (edges[end] - left.anchor) / combined / meter_shape(left.meter)[0]
                    if end == len(sections) or abs(bars - round(bars)) < .02:
                        left = replace(left, bpm=60 / combined, certain=True)
                        break
                end -= 1
            if end == i + 1 and not left.certain:
                left = replace(left, bpm=60 / period)
        out.append(left)
        i = end
    return _refine_from_drums(out, duration, drums) if drums else out


def propose(beats, downs, duration, first, default_meter):
    return refine(candidates(beats, downs, duration, first, default_meter), beats, duration, downs=downs)


def _returns_to_pulse(detected, at, step, direction, limit):
    """Keep the original phase through a temporary run of offbeat detections."""
    span = min(32 * step, direction * (limit - at))
    lo, hi = sorted((at, at + direction * span))
    i, j = np.searchsorted(detected, [lo, hi])
    offsets = direction * (detected[i:j][::direction] - at) / step
    # Require sustained return, with only subdivisions in the intervening fill.
    slots = np.rint(offsets * 2)
    invalid = np.flatnonzero(np.abs(offsets * 2 - slots) > .18)
    if len(invalid):
        slots = slots[:invalid[0]]
    full = slots[(slots >= 4) & (slots % 2 == 0)]
    return len(full) >= 4 and np.any(full[3:] - full[:-3] == 6)


def _pulses(sec, lo, hi, detected):
    """(time, index in the bar grid), followed from the same anchor on both sides of a split."""
    p = sec.period
    start, stop = lo - sec.shift, hi - sec.shift
    if sec.fixed or not len(detected):
        first = math.ceil((start - sec.anchor) / p - 1e-8)
        last = math.ceil((stop - sec.anchor) / p - 1e-8)
        return [(sec.anchor + k * p + sec.shift, k) for k in range(first, last)]
    if tone.native is not None:
        return tone.native.pulses(np.ascontiguousarray(detected, dtype=np.float64), sec.anchor, p,
                                  start, stop, sec.shift, _automatic(sec))
    out = []
    for direction in (-1, 1):
        at, step, k = sec.anchor, p, 0
        predicted = 0
        if direction == 1 and start - 1e-8 <= at < stop - 1e-8:
            out.append((at + sec.shift, k))
        limit = start if direction < 0 else stop
        while direction * (limit - at) > 1e-8:
            target = at + direction * step
            snapped = False
            j = int(np.searchsorted(detected, target))
            candidates = detected[max(0, j - 1):j + 1]
            if len(candidates):
                near = float(candidates[np.argmin(np.abs(candidates - target))])
                if abs(near - target) < step / 4:
                    # Spread accumulated clock drift over missing detections
                    # instead of shortening just the first reacquired beat.
                    if predicted >= 4 and abs(near - target) > .15 * step and _automatic(sec) and start <= near < stop:
                        count = min(predicted, 6)
                        correction = (near - target) / (count + 1)
                        for n in range(count):
                            previous, slot = out[n - count]
                            out[n - count] = (previous + (n + 1) * correction, slot)
                    snapped = True
                    target = near
                    step = float(np.clip(.8 * step + .2 * abs(target - at), .85 * p, 1.15 * p))
                elif abs(near - target) <= step / 2:
                    # A fill can move the beat train outside the normal snap
                    # window. Require four consecutive pulses at the local tempo
                    # before changing phase. A single offbeat must not move it.
                    idx = j - 1 if near < target else j
                    run = detected[idx::direction][:4]
                    if len(run) == 4 and direction * (limit - run[-1]) > 0:
                        intervals = direction * np.diff(run)
                        if np.all(np.abs(intervals - step) < .12 * step):
                            if abs(near - target) > .4 * step and _returns_to_pulse(detected, at, p, direction, limit):
                                step = p
                                target = at + direction * step
                            else:
                                snapped = True
                                target = near
                                step = float(np.median(intervals))
            at, k = target, k + direction
            if start - 1e-8 <= at < stop - 1e-8:
                out.append((at + sec.shift, k))
                predicted = 0 if snapped else predicted + 1
            else:
                predicted = 0
    return sorted(out)


def _bridge_offbeats(times, nominal, sections, detected):
    """A temporary half-beat slip can straddle two automatic tempo sections."""
    if hasattr(tone.native, "bridge_offbeats"):
        return tone.native.bridge_offbeats(times, np.ascontiguousarray(nominal, dtype=float),
                                            [(s.start, s.period, _automatic(s), s.meter) for s in sections],
                                            np.ascontiguousarray(detected, dtype=float))
    gaps = np.diff(times) / nominal[:-1]
    jumps = np.flatnonzero(np.abs(gaps - 1) > .35)
    for i, j in zip(jumps, jumps[1:]):
        if i < 3 or j + 4 >= len(times) or not 4 <= j - i <= 32:
            continue
        if (gaps[i] < 1) == (gaps[j] < 1):
            continue
        a, b = times[i - 3], times[j + 4]
        region = sections[index(sections, a):index(sections, b) + 1]
        if any(s.fixed or s.shift or s.meter_manual or s.pickup_start is not None
               or s.meter != region[0].meter or s.meter == "6/8" for s in region):
            continue
        # The two jumps must cancel exactly. Check three beats on each side
        # and require the intervening detections to lie on the same subdivision.
        step = (times[j + 1] - times[i]) / (j + 1 - i)
        if any(abs(s.period / step - 1) > .04 for s in region):
            continue
        k = np.arange(-3, j - i + 5)
        phase = (times[i - 3:j + 5] - times[i]) / step - k
        shift = -.5 if gaps[i] < 1 else .5
        expected = np.where((k > 0) & (k <= j - i), shift, 0.)
        if np.max(np.abs(phase - expected)) > .09:
            continue
        lo, hi = np.searchsorted(detected, [a, b])
        slots = (detected[lo:hi] - times[i]) / step
        if len(slots) < j - i or np.any(np.abs(slots - np.rint(2 * slots) / 2) > .09):
            continue
        times[i + 1:j + 1] = times[i] + np.arange(1, j - i + 1) * step


def _repair_seams(grid, times, sections):
    """Reconcile the last predicted beat with the next automatic downbeat."""
    if hasattr(tone.native, "repair_seams"):
        seams = [(l.start, r.start, sections[i+2].start if i+2 < len(sections) else float("inf"), l.period, r.period)
                 for i, (l, r) in enumerate(zip(sections, sections[1:]))
                 if l.meter == r.meter and _automatic(l) and _automatic(r) and r.anchor == r.start]
        removed = set(tone.native.repair_seams(times, seams)) if seams else set()
    else:
        removed = _seam_indices(times, sections)
    if not removed:
        return times
    pos = 0
    for bar in grid:
        end = pos + len(bar.beats)
        bar.beats = [t for k, t in enumerate(bar.beats, pos) if k not in removed]
        pos = end
    grid[:] = [bar for bar in grid if bar.beats]
    return np.delete(times, sorted(removed))


def _seam_indices(times, sections):
    removed = set()
    for i, (left, right) in enumerate(zip(sections, sections[1:])):
        if (left.meter != right.meter or not _automatic(left) or not _automatic(right)
                or right.start != right.anchor):
            continue
        j = int(np.searchsorted(times, right.start - 1e-6))
        if j < 3 or j + 3 >= len(times) or abs(times[j] - right.start) > 1e-5:
            continue
        if times[j-3] < left.start or (i+2 < len(sections) and times[j+3] >= sections[i+2].start):
            continue
        before, after = np.diff(times[j-3:j+1]), np.diff(times[j:j+4])
        p = float(np.median(before[:2]))
        q = float(np.median(after))
        if min(p, q) <= 0 or abs(p / left.period - 1) > .35 or abs(q / right.period - 1) > .25:
            continue
        gap = before[-1]
        # A pair of half steps adds one beat. Restore phase between the two.
        if abs(p / q - 1) < .08 and .4 < gap / p < .6:
            run = times[j-1:j+33]
            gaps = np.diff(run) / q
            short = np.flatnonzero((gaps < .6) & (gaps > .4))
            if len(short) >= 2:
                n = short[1]
                step = (run[n+1] - run[0]) / n
                if (abs(step / q - 1) < .06
                        and np.all(abs((run[1:n+1]-run[0]) / step - np.arange(.5, n)) < .12)
                        and index(sections, run[n+1]) == i + 1):
                    removed.add(j)
                    run[2:n+1] = run[0] + step * np.arange(1, n)
                    continue
        if gap + after[0] < 1.18 * q and max(gap, after[0]) < .75 * q:
            removed.add(j)
        elif gap < .7 * p and before[1] + gap < 1.16 * q and max(before[1], gap) < .8 * q:
            removed.add(j-1)
        elif gap < .76 * min(p, q):
            # Keep real transitions, including a sustained change of phase.
            # Never bridge an ambiguous offbeat run that returns later.
            if abs(p / q - 1) < .08 and np.any(np.diff(times[j:j+34]) > 1.35 * q):
                continue
            if gap < .5 * p:
                removed.add(j-1)
            if gap > .2 * p and j >= 4 and times[j-4] >= left.start:
                slots = 3 if j-1 in removed else 4
                times[j-3:j-4+slots] = np.linspace(times[j-4], times[j], slots + 1)[1:-1]
        elif after[0] < .65 * q and abs(after[1] / q - 1) < .12:
            if after[0] < .5 * q:
                removed.add(j+1)
                times[j+2] = (times[j] + times[j+3]) / 2
            else:
                times[j+1:j+3] = np.linspace(times[j], times[j+3], 4)[1:-1]
    return removed


def _align_drum_attacks(times, drums):
    """Correct local jitter only if eleven strong drum hits form a steady pulse."""
    if len(times) < 11:
        return
    windows = np.lib.stride_tricks.sliding_window_view(np.diff(times), 10)
    periods = np.median(windows, axis=1)
    errors = np.max(np.abs(windows[:, 4:6] / periods[:, None] - 1), axis=1)
    weights = np.zeros_like(times)
    offsets = np.zeros_like(times)
    k = np.arange(11)
    # Blend back to the original grid at both ends. Overlapping windows
    # compete by distance to the centre instead of accumulating offsets.
    blend = np.minimum(1., (5 - abs(k - 5)) / 3)
    for i in np.flatnonzero(errors > .085):
        w = times[i:i + 11]
        period = periods[i]
        radius = .18 * period
        start, end = w[0] - radius, w[-1] + radius
        if start < 0 or end - start > 8 or np.any(np.abs(windows[i] / period - 1) > .2):
            continue
        sample = _drum_attacks(drums, start, end, .0025, 3, 1e5)
        if sample is None:
            continue
        attacks, length, sr, hop = sample
        count = length // hop
        if tone.native is not None:
            fitted = tone.native.drum_line(np.asarray(attacks, dtype=np.float64), w.tolist(),
                                           start, hop, int(sr), period)
            if fitted is None:
                continue
        else:
            at = start + np.arange(3, count) * hop / sr
            edges = np.searchsorted(at, w[:, None] + [-radius, radius])
            if np.any(edges[:, 1] <= edges[:, 0]):
                continue
            peaks = [a + np.argmax(attacks[a:b]) for a, b in edges]
            if np.min(attacks[peaks]) < 1.:
                continue
            # A nearby subdivision can be louder than the beat. Fit the
            # dominant line, then require an actual attack at every slot.
            step = np.median(np.diff(at[peaks]))
            phase = np.median(at[peaks] - step * k)
            close = np.abs(at[peaks] - (phase + k * step)) < .025 * period
            if close.sum() < 9:
                continue
            step, phase = np.polyfit(k[close], at[peaks][close], 1)
            fitted = phase + k * step
            if abs(step / period - 1) > .04 or np.any(np.abs(fitted - w) > radius):
                continue
            bounds = np.searchsorted(at, fitted[:, None] + np.array([-.015, .015]) * period)
            if any(attacks[a:b].max(initial=0.) < max(1., .65 * attacks[peak])
                   for (a, b), peak in zip(bounds, peaks)):
                continue
        sl = slice(i, i + 11)
        offsets[sl] = np.where(blend > weights[sl], (fitted - w) * blend, offsets[sl])
        weights[sl] = np.maximum(weights[sl], blend)
    times += offsets


def grid_differences(current, automatic):
    """Compare actual ticks, including phase drift even where the displayed BPM agrees."""
    x = np.asarray([t for b in current for t in b.beats], dtype=np.float64)
    y = np.asarray([t for b in automatic for t in b.beats], dtype=np.float64)
    if hasattr(tone.native, "grid_differences"):
        return tone.native.grid_differences(x, y)
    if len(x) < 2 or len(y) < 2 or np.array_equal(x, y):
        return []
    j = np.searchsorted(y, x).clip(1, len(y) - 1)
    nearest = np.where(abs(y[j-1] - x) <= abs(y[j] - x), j-1, j)
    offsets = x - y[nearest]
    rows = []
    for i in range(0, len(x)-1, 16):
        end = min(i+16, len(x)-1)
        lo, hi = nearest[i], nearest[end]
        if hi <= lo:
            continue
        p = float(np.median(np.diff(x[i:end+1])))
        q = float(np.median(np.diff(y[lo:hi+1])))
        if min(p, q) <= 0:
            continue
        shift = abs(offsets[i:end+1])
        # A single short seam matters even if the following ticks line up.
        if (np.median(shift) > max(.025, .07 * q) or max(shift) > .24 * q
                or abs(p / q - 1) > .04 or abs(hi - lo - (end - i)) >= 2):
            k = i + int(np.argmax(shift))
            rows.append((x[k], 60 / p, 60 / q, offsets[k]))
    return rows


def bars(sections, detected, first, duration, drums=None):
    """The effective song beats. Preserve pulse phase of both neighbours even at partial section boundaries."""
    out = []
    detected = np.asarray(detected)
    for i, sec in enumerate(sections):
        following = sections[i + 1] if i + 1 < len(sections) else None
        end = following.start if following else duration
        # A predicted beat just before the end can duplicate the next
        # downbeat or produce a sub-millisecond bar at the end of the song.
        stop = end
        if len(detected) and not (sec.fixed or sec.shift):
            if following and following.start == following.anchor and not (following.fixed or following.shift):
                stop -= min(.025, .1 * min(sec.period, following.period))
            elif not following and detected[-1] < end - .025:
                stop -= min(.025, .1 * sec.period)
        own = out[-1] if out and out[-1].meter == sec.meter else None
        pulses = _pulses(sec, max(first, sec.start), stop, detected)
        if (i == 0 and following and not sec.certain and _automatic(sec) and _automatic(following)
                and first == sec.anchor and following.anchor == end and len(detected) >= 2):
            # Bounded intro fits must land on the verified next bar. Repeated
            # echoes can pull a recursive tracker one or more beats off course.
            count = (end - first) / sec.period
            if (abs(count - round(count)) < 1e-6 and 12 <= round(count) <= 64
                    and round(count) % meter_shape(sec.meter)[0] == 0 and len(pulses) != round(count)):
                targets = first + np.arange(round(count)) * sec.period
                idx = np.searchsorted(detected, targets).clip(1, len(detected) - 1)
                left, right = detected[idx - 1], detected[idx]
                nearest = np.where(abs(left - targets) < abs(right - targets), left, right)
                use = abs(nearest - targets) < .1 * sec.period
                use[0] = False
                pulses = [(float(t), k) for k, t in enumerate(np.where(use, nearest, targets))]
        for t, k in pulses:
            strong = k % meter_shape(sec.meter)[0] == 0
            if own is None or strong:
                if out:
                    out[-1].end = t
                own = Bar(t, end, [], meter=sec.meter, accent=strong, pulse=sec.period)
                out.append(own)
            own.beats.append(t)
            own.end = end
    if len(detected) and len(out) > 1:
        times = np.asarray([t for bar in out for t in bar.beats], dtype=float)
        nominal = np.asarray([bar.pulse for bar in out for _ in bar.beats])
        _bridge_offbeats(times, nominal, sections, detected)
        times = _repair_seams(out, times, sections)
        if drums is not None and not any(s.fixed or s.shift or s.meter_manual or s.pickup_start is not None
                                         or s.meter != sections[0].meter for s in sections):
            _align_drum_attacks(times, drums)
        pos = 0
        for bar in out:
            bar.start = float(times[pos])
            bar.beats = times[pos:pos + len(bar.beats)].tolist()
            pos += len(bar.beats)
            if pos < len(times):
                bar.end = float(times[pos])
    return out
