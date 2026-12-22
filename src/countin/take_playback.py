"""Build the cue mix off the audio thread, keeping its timeline with the DI."""
from dataclasses import asdict, replace
import math

import numpy as np

from . import loop_audio
from .core import render, tempo, timeline


def snapshot(track, settings):
    return dict(speed=settings.speed, semis=settings.semis, fade=track.cut_fade_ms,
                edits=[asdict(e) for e in loop_audio.audible_edits(track, settings)])


def mapping(duration, pct, state):
    if not isinstance(state, dict):
        raise ValueError("Invalid take timeline")
    speed, fade, semis = state.get("speed", pct/100), state.get("fade", 5.), state.get("semis", 0)
    if not all(isinstance(v, (int, float)) and np.isfinite(v) for v in (speed, fade, semis)) or not (
            .5 <= speed <= 1.5 and 0 <= fade <= 5000 and abs(semis) <= 24 and isinstance(state.get("edits", []), list)):
        raise ValueError("Invalid take timeline")
    return timeline.Timeline(duration, speed, timeline.from_json(state.get("edits"), duration), fade)


def monitor(music, sr, track, settings, clock, start, gain):
    """Time-stretched music and unpitched click voices, in output seconds."""
    entry = clock.output_at(start)
    if entry == 0:
        clicks = loop_audio.edited_clicks(track, settings, clock)
    else:
        clicks = [c for c in loop_audio.song_clicks_for(track, settings, clock) if c.time >= entry]
        if settings.count_enabled:
            section = track.sections[tempo.index(track.sections, start)] if track.sections else None
            period = (section.period if section else 60./track.bpm) / clock.rate_at(start)
            clicks += loop_audio.count_pattern(settings, entry, period, section.meter if section else settings.meter)
    points = [(c, round((c.time-entry)*sr)) for c in clicks if c.time < entry+len(music)/sr]
    # Use the same padded origin as preview_mix and file render. Round each click separately.
    intro = max(0, -math.floor(min(((c.time-entry)*sr for c, _ in points), default=0)))
    hits = render.ClickBus(points, sr) if points and gain is not None else None
    if isinstance(music, render.StreamTrack):
        # A two-bar count-in must not allocate a song-length silent tail.
        end = max((at+len(hit)+intro for lane, _, _tail in hits.lanes for at, hit in lane),
                  default=0) if hits else 0
        music = np.zeros((min(end, intro+len(music)), music.shape[1]), np.float32)
    elif intro:
        music = np.pad(music, ((intro, 0), (0, 0)))
    if hits:
        hits.mix(music, -intro, gain)
    return music, intro


def metronome(settings):
    return replace(settings, click_all=True, fill=False, fill_bars=0)


def pulse(music, sr, track, settings, clock, origin):
    """Render only the audible take interval, with no preroll inside a reamp loop."""
    out = np.zeros(music.shape, np.float32)
    clicks = loop_audio.song_clicks_for(track, metronome(settings), clock)
    points = [(c, round((c.time-origin)*sr)) for c in clicks if origin <= c.time < origin+len(out)/sr]
    if points:
        render.ClickBus(points, sr).mix(out, 0, 1.)
    return out


def passes(music, intro, count, repeat):
    """Intervals of DI to save, excluding every count-in. All indices at device rate."""
    lap = len(music)
    if count == 1:
        return music, (intro,), lap-intro
    tail = music if repeat else music[intro:]
    starts = tuple(intro + i*len(tail) for i in range(count))
    if count > 1:
        music = np.concatenate([music] + [tail]*(count-1))
    return music, starts, lap-intro


def headroom(music):
    # Preserve dynamics and relative click levels. Never change the DI or USB send.
    peak = max(float(music.max()), -float(music.min()))
    return music * (.89/peak) if peak > .89 else music
