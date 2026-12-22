import logging
import math
from pathlib import Path
import numpy as np
from dataclasses import dataclass, replace
from .core import playback_cache, render as rd, timeline, tone
from .i18n import _
from .diagnostics import metrics
from .jobs import Job
from .loop_audio import audible_edits, clicks_for, edited_clicks, edited_count
from .separation import _covers, _stems, cloud_on
from .session import Settings, Track

log = logging.getLogger("countin")


PREVIEW_AFTER = 10.0  # seconds of song after the downbeat while the excerpt gets separated on its own


PREVIEW_FROM = 30.0  # seconds played from a point in that case


STARTER_CACHE_LIMIT = 128 * 1024**2


STARTER_SECONDS = 12.0


def full_render_seconds(duration, signals):
    """Conservative time allowance for a continuous pass over all signals."""
    return duration * .012 * signals


@dataclass
class PreviewState:
    start: float
    sound: tuple
    stem_cache: tuple | None
    extra: np.ndarray | None
    clock: timeline.Timeline | None = None
    origin: float = 0.0
    input_span: tuple[int, int] = (0, 0)
    clipped: int = 0
    starter: bool = False
    cache_write: tuple | None = None
    lead: np.ndarray | None = None
    training: tuple[float, float, int] | None = None

    loop_span: tuple[float, float] | None = None
    estimate: tuple | None = None
    lead_path: Path | None = None
    lead_frames: int = 0
    original_only: bool = False
    prefix: bool = False
    stream: rd.StreamTrack | None = None
    fades: tuple[timeline.Fade, ...] = ()

    def seconds_at(self, source: float) -> float:
        return self.clock.output_at(source) - self.origin if self.clock else (source - self.start) / self.sound[0]

    def source_at(self, seconds: float) -> float:
        return self.clock.source_at(self.origin + seconds) if self.clock else self.start + seconds * self.sound[0]

    def sample_at(self, source: float, sr: int, frames: int) -> int | None:
        left, right = self.input_span
        if self.starter and right > left and (source >= right / sr or (left and source < left / sr)):
            return None
        sample = round(self.seconds_at(source) * sr)
        if self.stream is not None:
            pad = frames - len(self.stream)
            if sample >= pad + self.stream.batch.ready:
                return None
        return sample if 0 <= sample < frames else None


def render_live_clicks(job: Job, track: Track, settings: Settings, state: PreviewState, source, sr: int):
    base, stems = source
    clicks = clicks_for(track, settings)
    points = ((c, c.time - state.origin) for c in edited_clicks(track, settings, state.clock)) if state.clock else (
        (c, state.seconds_at(c.time)) for c in clicks)
    bus = rd.ClickBus(((c, round(seconds * sr)) for c, seconds in points), sr)
    job.check_cancel()
    return (base, {**stems, "click": (bus, 0)}), clicks


def _thin_lead(job, pcm, part, sr, prepared=None):
    from .core.lead_guitar import cached_lead

    if part is None or "guitar" not in part:
        return pcm, part
    guitar = part["guitar"]
    lead = prepared[1] if prepared is not None and prepared[0] is guitar else cached_lead(guitar, sr, job.check_cancel)
    return pcm - lead, {**part, "guitar": part["guitar"] - lead}


def prepare_lead_job(job, guitar, sr, prepared, state, *, urgent=False):
    from .core.lead_guitar import cached_lead

    lead = prepared if prepared is not None else cached_lead(guitar, sr, job.check_cancel)
    if state is None:
        return lead, None
    start, end = state.input_span
    first = state.stem_cache[0]
    segment = timeline.faded(lead[start - first:end - first], sr, start, state.fades)
    job.check_cancel()
    speed, semis = state.sound[:2]
    if state.lead_path is not None:
        hit = playback_cache.read(state.lead_path, (), segment.shape[1], state.lead_frames)
        if hit is not None:
            return lead, hit[0]
    if state.clock:
        segment, = state.clock.audio([segment], sr, start / sr, end / sr, semis, check_cancel=job.check_cancel,
                                     urgent=urgent)
    elif speed != 1.0 or semis:
        segment, = rd.stretch_many([segment], sr, speed, semis, check_cancel=job.check_cancel, urgent=urgent)
    if state.lead_path is not None:
        playback_cache.write(state.lead_path, segment, {}, job.check_cancel)
    return lead, segment


def cache_playback_job(job, path, song, parts):
    playback_cache.write(path, song, parts, job.check_cancel)


def _prefix_frames(frames, sr, speed, cursor, channels, signals):
    """Only use prefixes with the same STFT input offsets as a full render.

    python-stretch 0.3.1 rounds its output length in float32. Scaling both
    lengths by the same power of two preserves every intermediate rounding
    in Signalsmith's output-to-input mapping. Never play the flushed tail.
    """
    workers, budget = rd._dsp_budget(True, False)
    footprint = frames * channels * 4 * (1 + 1 / speed)
    if workers < 2 or footprint > budget or speed <= .5 or frames >= 2**24:
        return None
    def native_length(n):
        return math.floor(float(np.float32(n) / np.float32(speed)) + .5)

    length = native_length(frames)
    if length >= 2**24:
        return None
    # Leave enough playback time for the uninterrupted pass on all signals.
    reserve = max(8., full_render_seconds(frames / sr, signals))
    minimum = (max(0., cursor) + reserve * speed) * sr
    for divisor in (64, 32, 16, 8, 4, 2):
        size, remainder = divmod(frames, divisor)
        if (not remainder and size >= minimum and native_length(size) * divisor == length
                and size * channels * 4 * (1 + signals) / speed <= STARTER_CACHE_LIMIT * 2):
            return size
    return None


def audio_key(pcm, cached, extra, sr, i0, i1, s, edits, fade):
    # Gain, click and marker changes do not affect the stretched source.
    return (id(pcm), id(cached), id(extra), sr, i0, i1, s.speed, s.semis, edits, fade)


def playback_entry(track, sr, i0, i1, s, edits, names, clock, cached, memo, check_cancel):
    cache_key = (sr, i0, i1, s.speed, s.semis, edits, track.cut_fade_ms, names)
    if tone.native is not None:
        cache_key += ("signalsmith-strict-v1",)
    if clock and clock.pieces and clock.pieces[0][0] > 0:
        cache_key += ("leading-fade-v1",)
    disk = playback_cache.entry(track.key, cache_key, cached if names else None, memo, check_cancel)
    length = (round(clock.output_at(i1 / sr) * sr) - round(clock.output_at(i0 / sr) * sr)
              if clock else round((i1 - i0) / s.speed))
    return disk, length


def preview_job(job: Job, track: Track, s: Settings, pcm: np.ndarray, sr: int, cached, separate: bool,
                at: float | None = None, audio_memo=None, starter_at: float | None = None,
                starter_from_count: bool = False, prepared_lead=None, original_only=False, prefix_at=None):
    """The whole song from the count-in, with stems kept apart so the player can mix them live, rendered at
    s.speed; the player then jumps anywhere in it at once. Only when the parts have yet to be separated for it,
    it runs from song time `at` (or the count-in) and stops PREVIEW_FROM seconds after `at` (PREVIEW_AFTER after
    the downbeat).

    Returns (song with clicks, {stem: (array, output offset)}, sr, original-song time of the first sample, new
    stem cache, clipped samples, preview state). Output time runs at s.speed.
    """
    clicks = clicks_for(track, s)
    layer = getattr(track, "fx", None)
    if layer:
        pcm = layer[0]
        original_only = False
    dur = len(pcm) / sr
    edits = audible_edits(track, s)
    clock = timeline.Timeline(dur, s.speed, edits, track.cut_fade_ms) if edits else None
    count_in = min((c.time for c in clicks), default=0.) if s.count_enabled else 0.
    if clock and s.count_enabled:
        count_in = clock.source_at(min((c.time for c in edited_count(track, s, clock)), default=0.))
    if not separate or _covers(cached, int(max(0.0, min(count_in, at or count_in) - 0.5) * sr), len(pcm)):
        first, end = min(count_in, at if at is not None else count_in), dur
    else:
        first = count_in if at is None else at
        end = (max(track.t0, clock.source_at(0) if clock else 0) + PREVIEW_AFTER
               if at is None else at + PREVIEW_FROM)
    bounded = s.loop_span if not separate and (clock or s.speed != 1.0 or s.semis) else None
    if bounded:
        first, end = bounded[0] - 5., min(end, bounded[1] + .5)
    # An intro may be longer than the count-in. Keep its original time
    # origin for a full preview, just as in the file and the seek bar.
    i0 = 0 if not bounded and end >= dur and not separate else int(max(0.0, first - 0.5) * sr)
    # Round-tripping an exact frame count through seconds can drop the
    # final frame and change Signalsmith's phase throughout the last edit.
    i1 = len(pcm) if end >= dur else int(end * sr)
    audio_memo = {} if audio_memo is None else audio_memo
    stretch = bool(clock or s.speed != 1.0 or s.semis)
    original_only = bool(original_only and stretch and not separate and prepared_lead is None
                         and not (s.levels or s.pans or s.suppress_lead))
    mix_cache = None if original_only else cached
    names = tuple(sorted(cached[1])) if _covers(mix_cache, i0, i1) else ()
    disk = None
    full_audio = None
    full_key = audio_key(pcm, mix_cache, track.extra, sr, i0, i1, s, edits, track.fade_key)
    loops = audio_memo.setdefault("loops", {}) if bounded else {}
    memo = loops.get(full_key, audio_memo.get("audio"))
    if memo is not None and memo[0] == full_key:
        full_audio = memo[1:3]
        metrics.record("audio-ram-hit")
    if stretch and full_audio is None and track.key and not layer and not track.fades and track.extra is None and not separate:
        # Prefix and full render must use the same floating-point contract.
        disk, length = playback_entry(track, sr, i0, i1, s, edits, names, clock, cached, audio_memo, job.check_cancel)
        if audio_memo.get("miss") != disk:
            full_audio = playback_cache.read(disk, names, pcm.shape[1], length)
            metrics.record("audio-disk-hit" if full_audio is not None else "audio-disk-miss")
            audio_memo["miss"] = disk if full_audio is None else None
    prefix = None
    if (prefix_at is not None and stretch and not (clock or bounded or separate or i0)
            and track.extra is None and full_audio is None and prepared_lead is None
            and (not mix_cache or names)):
        prefix = _prefix_frames(i1 - i0, sr, s.speed, prefix_at, pcm.shape[1], 1 + len(names))
        # A seek late in the song must not stretch all preceding minutes.
        if starter_at is not None and prefix and prefix > (STARTER_SECONDS + 5.5) * sr:
            prefix = None
        if prefix:
            i1 = prefix
            end = prefix / sr
            if disk is not None:
                disk = disk.with_suffix(f".prefix-{prefix}.npy")
                length = round(prefix / s.speed)
                full_audio = playback_cache.read(disk, names, pcm.shape[1], length)
    starter = starter_at is not None and stretch and full_audio is None and not prefix
    live_prefix = bool(prefix and starter_at is not None and tone.native is not None)
    short_audio = None
    cache_write = None
    if starter:
        starter_from_count = starter_from_count or starter_at <= count_in
        if not starter_from_count:
            first = max(first, starter_at - 5.0)
        end = min(end, max(0., starter_at) + STARTER_SECONDS)
        i0 = int(max(0.0, first - 0.5) * sr)
        i1 = len(pcm) if end >= dur else int(end * sr)
        minimum_end = min(i1, int((starter_at + STARTER_SECONDS / 2) * sr))
        recent = audio_memo.setdefault("starters", [])
        cache_limit = min(STARTER_CACHE_LIMIT, rd._dsp_budget(rd._limited_dsp.get(), True)[1] // 3)
        while recent and sum(row[-1] for row in recent) > cache_limit:
            recent.pop(0)
        # Don't let the cache keep a superseded producer alive.
        recent[:] = [row for row in recent if not isinstance(row[4][0], rd.StreamTrack)
                     or row[4][0].batch.ready >= len(row[4][0])]
        for index, (key, left, right, original_first, bundle, _size) in reversed(list(enumerate(recent))):
            if key == full_key and left <= i0 and right >= minimum_end:
                short_audio = bundle[:2]
                i0, i1 = left, right
                first, end = original_first, i1 / sr
                recent.append(recent.pop(index))
                break
    part, new_cache = None, None
    if _covers(mix_cache, i0, i1):
        c0, st = cached
        part = {k: st[k][i0 - c0 : i1 - c0] for k in sorted(st)}
    elif separate and not cloud_on():  # with the cloud the whole song is on its way; the excerpt plays as is
        part, _overlap, _cached = _stems(job, pcm[i0:i1], sr, _("Разделяю отрывок"), urgent=True)
        new_cache = (i0, part)

    job.report(_("Сборка отрывка"))
    lo_t = i0 / sr
    origin = round(clock.output_at(lo_t) * sr) / sr if clock else lo_t / s.speed
    if clock:
        limit = clock.output_at(min(end, dur))
        first_out = clock.output_at(first)
        lower = origin if (bounded and i0) or (starter and not starter_from_count) else first_out - .35 if at is not None else -math.inf
        all_clicks = edited_clicks(track, s, clock)
        win = [replace(c, time=c.time - origin) for c in all_clicks
               if lower <= c.time < limit]
    else:
        win = [replace(c, time=(c.time - lo_t) / s.speed) for c in clicks if first - 0.35 <= c.time < end]
    song, part = pcm[i0:i1], dict(part or {})
    if layer:
        part.update({k: x[i0:i1] for k, x in layer[1].items()})
    if track.extra is not None:
        song = song + track.extra[i0:i1]
    if full_audio is None and short_audio is None:
        song, part = timeline.fade_tracks(song, part, sr, i0, track.fades)
    if stretch:

        # Finish the disk entry before audio takes exclusive access. A speed change
        # can then discard RAM immediately without losing the previous render.
        stream = disk is not None and job.work is not None and not starter and not live_prefix and not bounded
        if stream and full_audio is None:
            full_audio = _render_to_cache(job, disk, length, song, part, clock, sr, lo_t, i1 / sr, s)
            if full_audio is not None:
                audio_memo.pop("miss", None)
        if full_audio is not None:
            song, part = full_audio
        elif short_audio is not None:
            song, part = short_audio
        else:
            stream_at = None
            if starter or live_prefix:
                cursor = clock.output_at(starter_at) if clock else starter_at / s.speed
                stream_at = max(0., cursor - origin)
            song, part = stretch_preview(song, part, clock, sr, lo_t, i1 / sr, s.speed, s.semis,
                                         job.check_cancel, urgent=stream_at is not None, stream_at=stream_at)
            job.check_cancel()
            if starter:
                size = song.nbytes + sum(v.nbytes for v in part.values())
                if size <= cache_limit:
                    recent.append((full_key, i0, i1, first, (song, part, pcm, cached, track.extra), size))
                    while len(recent) > 5 or sum(row[-1] for row in recent) > cache_limit:
                        recent.pop(0)
            elif disk is not None and not stream and not live_prefix:
                cache_write = disk, song, part
        # Retain source references so an identity cannot be recycled while the memo is in use.
        if not starter and not prefix and new_cache is None:
            audio_memo["audio"] = (full_key, song, part, pcm, cached, track.extra)
            if bounded:
                loops.pop(full_key, None)
                loops[full_key] = audio_memo["audio"]
                while len(loops) > 3 or sum(row[1].nbytes * (1 + len(row[2])) for row in loops.values()) > STARTER_CACHE_LIMIT:
                    loops.pop(next(iter(loops)))
    job.check_cancel()
    if prefix:
        # The final windows use zero padding and flush. Discard them entirely.
        i1 -= round(.4 * sr)
        keep = round(i1 / s.speed)
        def prefix_view(x):
            if isinstance(x, rd.StreamTrack):
                return rd.StreamTrack(x.batch, x.lane, min(keep, len(x)), x.shape[1])
            return x[:keep]

        song = prefix_view(song)
        part = {k: prefix_view(v) for k, v in part.items()}
        starter = True
    out, click, offset, clipped = rd.preview_mix(song, sr, win, lazy=True)

    # Stems play at the output positions of the song samples they came from.
    a = int(round(offset * sr))
    stems_out = {k: (v, a) for k, v in part.items()}
    stems_out["click"] = (click, 0)
    state = PreviewState(lo_t - offset * s.speed, (s.speed, s.semis, clicks, edits, track.fade_key),
                         new_cache if new_cache is not None else cached, track.extra, clock, origin - offset, (i0, i1),
                         clipped, starter, cache_write, training=s.training, loop_span=bounded, fades=track.fades)
    if isinstance(song, rd.StreamTrack):
        state.stream = song
    state.original_only = original_only
    state.prefix = bool(prefix)
    if disk is not None and not starter and "guitar" in stems_out:
        state.lead_path = disk.with_suffix(".lead.npy")
        state.lead_frames = len(song)
    if prepared_lead is True:
        prepared_lead = None
        if state.stem_cache and "guitar" in stems_out:
            guitar = state.stem_cache[1]["guitar"]
            estimate, _unused = prepare_lead_job(job, guitar, sr, None, None)
            state.estimate = prepared_lead = (guitar, estimate)
    if (prepared_lead is not None and state.stem_cache is not None and "guitar" in stems_out
            and state.stem_cache[1]["guitar"] is prepared_lead[0]):
        lead_key = (id(prepared_lead[1]), state.input_span, s.speed, s.semis, edits, track.fade_key)
        recent_lead = audio_memo.setdefault("lead", {})
        if lead_key not in recent_lead:
            try:
                _estimate, segment = prepare_lead_job(job, prepared_lead[0], sr, prepared_lead[1], state, urgent=starter)
            except (RuntimeError, ValueError, OSError):
                log.warning("could not prepare lead reduction alongside preview", exc_info=True)
            else:
                recent_lead[lead_key] = (prepared_lead[1], segment)
                while len(recent_lead) > 3 or (len(recent_lead) > 1
                                               and sum(v[1].nbytes for v in recent_lead.values()) > 64 * 1024**2):
                    recent_lead.pop(next(iter(recent_lead)))
        if lead_key in recent_lead:
            state.lead = recent_lead[lead_key][1]
    return track, out, stems_out, sr, state.source_at(0.0), new_cache, clipped, state


def _render_to_cache(job, path, length, song, parts, clock, sr, start, end, settings):
    """Render batches within the DSP memory budget, writing completed stems to disk."""
    names = tuple(parts)
    total = len(names) + 1

    def populate(put):
        def render(batch):
            job.check_cancel()
            if clock:
                return clock.audio(batch, sr, start, end, settings.semis, check_cancel=job.check_cancel)
            return rd.stretch_many(batch, sr, settings.speed, settings.semis, check_cancel=job.check_cancel)

        job.report(_("Сборка отрывка"), 0, total)
        residual = song.copy() if parts else song
        for stem in parts.values():
            job.check_cancel()
            for offset in range(0, len(song), 262144):
                job.check_cancel()
                residual[offset:offset+262144] -= stem[offset:offset+262144]
        # Keep the same subtraction and addition order as the serial renderer.
        # Parallelise independent signals only when both fit in the DSP budget.
        workers, budget = rd._dsp_budget(True, False)
        # A multi-piece timeline also allocates a destination for concatenation.
        copies = 2 if clock and len(clock.pieces) > 1 else 1
        footprint = song.nbytes + copies * length * song.strides[0]
        width = 2 if workers >= 2 and 2 * footprint <= budget else 1
        tracks = [residual, *parts.values()]
        del residual
        for first in range(0, total, width):
            outputs = render(tracks[first:first + width])
            tracks[0] = None
            for index, audio in enumerate(outputs, first):
                if index == 0:
                    base = audio
                    continue
                job.report(_("Сборка отрывка"), index, total)
                put(index, audio)
                for i in range(0, length, 262144):
                    job.check_cancel()
                    base[i:i + 262144] += audio[i:i + 262144]
            del outputs, audio
        put(0, base)
        job.report(_("Сборка отрывка"), total, total)

    if playback_cache.store(path, (total, length, song.shape[1]), populate, job.check_cancel):
        return playback_cache.read(path, names, song.shape[1], length)


def stretch_preview(song, part, clock, sr, start, end, speed, semis, check_cancel=None, *,
                    urgent=False, stream_at=None, device_rate=0, offline=False):
    # Stretch phases separately and rebuild the result so live stem subtraction still cancels.
    tracks = [*part.values(), song]
    native = (bool(part) and hasattr(tone.native, "stem_sum") and rd._native_tracks(tracks, sr)
              and all(x.flags.c_contiguous for x in tracks))
    if part and not native:
        tracks[-1] = song.copy()
        for stem in part.values():
            tracks[-1] -= stem
    if urgent and stream_at is not None:
        regions = (list(clock.stretch_regions(sr, start, end)) if clock else
                   [(0, len(song), speed, round(len(song) / speed), 0, 0)])
        streaming = rd.stream_preview(tracks, sr, semis, regions, stream_at, check_cancel,
                                      subtract_stems=native, device_rate=device_rate, offline=offline)
        if streaming is not None:
            return streaming[0], dict(zip(part, streaming[1]))
    if native:
        tracks[-1] = tone.native.stem_sum(song, tracks[:-1], True)
    *slow, rest = (clock.audio(tracks, sr, start, end, semis, check_cancel=check_cancel, urgent=urgent) if clock else
                   rd.stretch_many(tracks, sr, speed, semis, check_cancel=check_cancel, urgent=urgent))
    part = dict(zip(part, slow))
    if native and rest.flags.c_contiguous and all(x.flags.c_contiguous for x in slow):
        return tone.native.stem_sum(rest, slow, False), part
    if part and np.shares_memory(rest, song):
        rest = rest.copy()
    for stem in part.values():
        rest += stem
    return rest, part


def tap_audio_job(job, t, pcm, sr, a, b, clock, speed):
    job.report(_("Готовлю воспроизведение…"))
    lo, hi = round(a * sr), round(b * sr)
    source = [timeline.faded(pcm[lo:hi], sr, lo, t.fades)]
    prepared, = (clock.audio(source, sr, lo / sr, hi / sr, 0., check_cancel=job.check_cancel) if clock
                 else rd.stretch_many(source, sr, speed, check_cancel=job.check_cancel))
    return t, t.sections, a, b, speed, prepared
