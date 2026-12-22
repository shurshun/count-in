import numpy as np
from dataclasses import replace
from .core import render as rd, tempo, timeline, zones as zn
from .session import Settings, Track


def audible_edits(t: Track, s: Settings) -> tuple[timeline.Edit, ...]:
    edits = t.edits
    if s.practice:
        p = s.practice
        edits = timeline.with_edit(edits, p.start, p.end, p.speed)
    if s.training:
        start, end, steps = s.training
        for a, b, rate in timeline.Timeline(t.duration, s.speed, edits).slices(start, end):
            if rate < s.train_limit / 100:
                edits = timeline.with_edit(edits, a, b, min(s.train_limit / 100, rate + steps * s.train_step / 100))
    return edits


def edit_clock(t: Track, s: Settings, duration: float | None = None):
    return timeline.Timeline(t.duration if duration is None else duration, s.speed, audible_edits(t, s), t.cut_fade_ms)


def song_grid_beats(t: Track) -> np.ndarray:
    if t.analysis.manual:
        return np.arange(t.t0, t.duration, 60.0 / t.bpm)
    return t.analysis.beats


def count_pattern(s: Settings, entry: float, period: float, meter: str) -> list[rd.Click]:
    if s.style == "midi" and s.pattern:
        clicks = rd.pattern_grid(s.pattern, entry, period, meter)
    else:
        grid = rd.buildup_grid if s.style == "buildup" else rd.click_grid
        clicks = grid(entry, period, s.bars, meter)
    count_gain = 10 ** (s.volume_db / 20)
    return [replace(c, voice=s.count_voice, gain=c.gain * count_gain) for c in clicks]


def count_clicks(t: Track, s: Settings, clock=None) -> list[rd.Click]:
    period = 60.0 / t.bpm
    if not s.count_enabled:
        return []
    clicks = count_pattern(s, t.t0, period, s.meter)
    pickup = t.sections[0].pickup_start if t.sections else None
    if pickup is None and t.analysis and abs(t.t0 - t.analysis.first_downbeat) < 0.001:
        pickup = t.analysis.pickup_start
    if pickup is not None and pickup < t.t0 and (clock is None or clock.contains(pickup)):
        clicks = rd.before_pickup(clicks, pickup, period * rd.meter_shape(s.meter)[0])
    return clicks


def pause_count(t: Track, s: Settings, start: float, end: float, clock: timeline.Timeline | None) -> list[rd.Click]:
    a, b = (clock.output_at(start), clock.output_at(end)) if clock else (start, end)
    if b >= (clock.length if clock else t.duration) - 1e-8 or b <= a:
        return []
    entry = clock.source_at(b) if clock else end
    section = t.sections[tempo.index(t.sections, entry)] if t.sections else None
    meter, period = (section.meter, section.period) if section else (s.meter, 60.0 / t.bpm)
    if clock:
        period /= clock.rate_at(entry)
    if s.fill_bars:
        s = replace(s, bars=s.fill_bars)
    return [c for c in count_pattern(s, b, period, meter) if a - 1e-8 <= c.time < b]


def song_clicks_for(t: Track, s: Settings, clock: timeline.Timeline | None = None) -> list[rd.Click]:
    def place(clicks):
        return [replace(c, time=clock.output_at(c.time)) for c in clicks if clock.contains(c.time)] if clock else clicks

    period = 60.0 / t.bpm
    song_clicks = []
    native = s.click_all and t.sections and hasattr(rd.tone.native, "metronome")
    if s.click_all and t.sections and not native:
        gain = 10 ** (s.click_db / 20)
        song_clicks = [rd.Click(at, i == 0 and b.accent, gain, s.click_voice) for b in t.bars
                       for i, at in enumerate(b.beats)]
    elif s.click_all and not native and (t.bars or (t.analysis and t.analysis.manual)):
        from .core import daw

        song_clicks = daw.song_clicks(song_grid_beats(t), t.t0, period, rd.meter_shape(s.meter)[0], s.click_voice,
                                      10 ** (s.click_db / 20))
    song_clicks = [replace(c, lane="metronome") for c in song_clicks]
    spans, fills = [], []
    fill_gain = 10 ** (s.fill_db / 20)
    for zone in t.zones or []:
        count_in = zone.count_in if s.fill_bars is None else bool(s.fill_bars) and s.fill
        if not (s.fill or count_in):
            continue
        a, b = zn.bounds(t.bars, zone)
        count = pause_count(t, s, a, b, clock) if count_in else []
        if clock:
            a, b = clock.output_at(a), clock.output_at(b)
        start_count = min((c.time for c in count), default=b)
        if s.fill:
            hats = place(zn.zone_clicks(t.bars, [zone], t.t0, t.bar_db, s.fill_build))
            fills.extend(replace(c, lane="pause", voice=s.fill_voice, gain=c.gain * fill_gain)
                         for c in hats if not count or c.time < start_count - 1e-8)
            spans.append((a, b))
        elif count:
            spans.append((start_count, b))
        fills.extend(count)
    if native:
        ticks = rd.tone.native.metronome([(b.beats, bool(b.accent)) for b in t.bars], spans,
                                         clock.pieces if clock else None, clock.speed if clock else 1.)
        gain = 10 ** (s.click_db / 20)
        result = [rd.Click(at, accent, gain, s.click_voice, "metronome") for at, accent in ticks]
    else:
        result = [c for c in place(song_clicks) if not any(a - 1e-8 <= c.time < b - 1e-8 for a, b in spans)]
    if s.gap:
        from .rhythm_practice import gated
        result = gated(result, t, s, clock)
    return result + fills


def clicks_for(t: Track, s: Settings) -> list[rd.Click]:
    return count_clicks(t, s) + song_clicks_for(t, s)


def entry_beat(t: Track, clock: timeline.Timeline) -> float:
    """A cut edge can be between beats. Use the next surviving pulse, in source time."""
    if clock.contains(t.t0):
        return t.t0
    for bar in t.bars:
        for beat in bar.beats:
            if beat >= t.t0 and clock.contains(beat):
                return beat
    return clock.source_at(0.)


def edited_count(t: Track, s: Settings, clock: timeline.Timeline) -> list[rd.Click]:
    if not s.count_enabled:
        return []
    entry = entry_beat(t, clock)
    rate = clock.rate_at(entry)
    at = clock.output_at(entry)
    if entry != t.t0:
        section = t.sections[tempo.index(t.sections, entry)] if t.sections else None
        period = section.period if section else 60 / t.bpm
        return count_pattern(s, at, period / rate, section.meter if section else s.meter)
    return [replace(c, time=at + (c.time - entry) / rate) for c in count_clicks(t, s, clock)]


def edited_clicks(t: Track, s: Settings, clock: timeline.Timeline) -> list[rd.Click]:
    return edited_count(t, s, clock) + song_clicks_for(t, s, clock)


def edited_downbeat(t: Track, clock: timeline.Timeline) -> float:
    at = clock.output_at(entry_beat(t, clock))
    return at if at < clock.length - .001 else 0.0
