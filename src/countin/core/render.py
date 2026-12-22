"""Count-in grid and sample-accurate mixing."""

from bisect import bisect_left
from contextvars import ContextVar
import math
import mmap
import sys
import threading
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import numpy as np
import soundfile as sf
import soxr

from . import tone
from .io import resource
from .stems import balanced

# Meter -> (beats per bar as the detector counts them, clicks per beat).
# 6/8 counts six eighths over two dotted-quarter beats.
METERS = {"4/4": (4, 1), "3/4": (3, 1), "6/8": (2, 3)}


def meter_parts(meter: str) -> tuple[int, int]:
    num, den = (int(part) for part in meter.split("/"))
    if not 1 <= num <= 32 or den not in (1, 2, 4, 8, 16, 32, 64):
        raise ValueError(f"Unsupported meter: {meter}")
    return num, den


def meter_shape(meter: str) -> tuple[int, int]:
    num, den = meter_parts(meter)
    sub = 3 if den == 8 and num >= 6 and num % 3 == 0 else 1
    return num // sub, sub


SILENCE_DB = -60.0

# The closing hits of a pause build-up, about +4 dB.
BUILDUP_GAIN = 1.6

# The build-up count-in swells from -4 dB to +3 dB, where the louder stick sample reaches full scale.
BUILDUP_FROM, BUILDUP_TO = 0.6, 1.45

# Clicks fit under this peak; one gets turned down by at most LIMIT_DB to fit.
CEILING = 0.98
LIMIT_DB = 12.0

# A sample starts at its first value above this share of the peak (-40 dB).
ONSET_LEVEL = 0.01


@dataclass
class Click:
    time: float  # seconds, relative to the original song start
    accent: bool  # first click of a bar
    gain: float = 1.0
    voice: str = "stick"  # a VOICES key: stick for count-ins, hihat for the beats that fill pauses

    lane: str = "count"


def click_grid(first_downbeat: float, period: float, bars: int, meter: str) -> list[Click]:
    """Clicks over `bars` bars, ending one click before the first downbeat."""
    beats, sub = meter_shape(meter)
    per_bar = beats * sub
    step = period / sub
    if tone.native is not None and bars > 0:
        return [Click(*v) for v in tone.native.count_grid(first_downbeat, step, bars, per_bar, False, 1., 1.)]
    n = bars * per_bar
    return [Click(first_downbeat - (n - k) * step, k % per_bar == 0) for k in range(n)]


def buildup_grid(first_downbeat: float, period: float, bars: int, meter: str) -> list[Click]:
    """Plain clicks up to the middle of the last bar, twice as dense over its second half, louder click by click
    up to full scale on the last one, so the band hears the intro coming."""
    beats, sub = meter_shape(meter)
    per_bar = beats * sub
    step = period / sub
    n = bars * per_bar
    if tone.native is not None and bars > 0:
        return [Click(*v) for v in tone.native.count_grid(first_downbeat, step, bars, per_bar, True,
                                                         BUILDUP_FROM, BUILDUP_TO)]
    half = per_bar // 2

    # Positions in clicks before the downbeat: -n .. -(half+1) plain, then -half .. -0.5 in half steps.
    pos = [-float(k) for k in range(n, half, -1)] + [-half + j / 2 for j in range(2 * half)]
    ramp = np.geomspace(BUILDUP_FROM, BUILDUP_TO, len(pos))
    return [Click(first_downbeat + q * step, q.is_integer() and int(q) % per_bar == 0, float(g))
            for q, g in zip(pos, ramp)]


def before_pickup(clicks: list[Click], pickup: float | None, bar: float) -> list[Click]:
    """End the count-in before the entry while keeping the original grid and bar accents."""
    if pickup is None or not clicks:
        return clicks
    cutoff = pickup - 0.012  # leave room for small differences between the fitted grid and the attack
    before = [c for c in clicks if c.time < cutoff]
    if before:
        return before
    shift = (math.floor((clicks[-1].time - cutoff) / bar) + 1) * bar
    return [replace(c, time=c.time - shift) for c in clicks]


def _quantize(beat: float) -> float:
    """A played note on the nearest sixteenth or eighth-note triplet, whichever is closer."""
    return min((round(beat * d) / d for d in (4, 3)), key=lambda q: abs(q - beat))


def pattern_grid(midi_path: str | Path, first_downbeat: float, period: float, meter: str) -> list[Click]:
    """The MIDI pattern laid on the song's grid. Only the notes count: the file's own tempo is ignored, each
    note is read in beats (ticks / ticks per quarter) and quantized to sixteenths or eighth-note triplets, so a
    pattern played in by hand at any tempo lands on the song's beats. Notes at the same spot become one click
    with the loudest velocity, empty bars at the start are dropped, and the pattern fills whole bars ending at
    the downbeat."""
    import mido

    mid = mido.MidiFile(str(midi_path))
    tick = 0
    hits: dict[float, float] = {}
    for msg in mido.merge_tracks(mid.tracks):
        tick += msg.time
        if msg.type == "note_on" and msg.velocity > 0:
            q = _quantize(tick / mid.ticks_per_beat)
            hits[q] = max(hits.get(q, 0.0), msg.velocity / 127)
    if not hits:
        raise ValueError(f"no notes in {midi_path}")

    # MIDI beats are quarter notes regardless of the score’s pulse unit.
    beats, _ = meter_shape(meter)
    num, den = meter_parts(meter)
    quarters_per_bar = num * 4 / den
    sec_per_quarter = period * beats / quarters_per_bar
    lead = math.floor(min(hits) / quarters_per_bar + 1e-9) * quarters_per_bar  # empty bars before the first note
    notes = sorted((b - lead, v) for b, v in hits.items())
    bars = max(1, math.floor(notes[-1][0] / quarters_per_bar + 1e-9) + 1)
    start = first_downbeat - bars * quarters_per_bar * sec_per_quarter
    return [Click(start + b * sec_per_quarter, math.isclose(b % quarters_per_bar, 0, abs_tol=1e-6), v)
            for b, v in notes]


def load_samples(sr: int, folder: Path | None = None) -> tuple[np.ndarray, np.ndarray]:
    """(hi, lo) mono samples at `sr`, each starting at its attack."""
    folder = folder or resource("samples")
    out = []
    for name in ("stick_hi.wav", "stick_lo.wav"):
        x, file_sr = sf.read(folder / name, dtype="float32", always_2d=True)
        x = x.mean(axis=1)
        if file_sr != sr:
            x = soxr.resample(x, file_sr, sr).astype(np.float32)

        # Silence before the attack would delay every click by its length.
        out.append(x[np.argmax(np.abs(x) > ONSET_LEVEL * np.abs(x).max()):])
    return out[0], out[1]


# Six detuned square waves plus noise through a high band-pass: the analog drum-machine hi-hat recipe.
# Synthesized, so no sample license is involved.
HIHAT_FREQS = (205.3, 304.4, 369.6, 522.7, 540.0, 800.0)


@lru_cache(maxsize=4)
def hihat_samples(sr: int) -> tuple[np.ndarray, np.ndarray]:
    """(accent, plain) closed hi-hat hits; the downbeat one is a little longer and louder."""
    rng = np.random.default_rng(0)

    def hit(decay: float, peak: float) -> np.ndarray:
        n = int(sr * decay * 6)
        t = np.arange(n) / sr
        x = sum(np.sign(np.sin(2 * np.pi * f * t)) for f in HIHAT_FREQS) / len(HIHAT_FREQS)
        x = x + 0.8 * rng.standard_normal(n)
        spec = np.fft.rfft(x)
        freqs = np.fft.rfftfreq(n, 1 / sr)
        lo_hz, hi_hz = min(7000.0, 0.3 * sr), min(16000.0, 0.48 * sr)  # low sample rates have no 7-16 kHz band
        spec[(freqs < lo_hz) | (freqs > hi_hz)] = 0
        x = np.fft.irfft(spec, n) * np.exp(-t / decay)
        x[: int(0.001 * sr)] *= np.linspace(0, 1, int(0.001 * sr))  # 1 ms attack, no click from the onset step
        return (x / np.abs(x).max() * peak).astype(np.float32)

    return hit(0.06, 0.55), hit(0.035, 0.42)


def _tone(sr: int, parts: tuple[tuple[float, float], ...], decay: float, peak: float, square: bool = False) -> np.ndarray:
    """A struck tone: (frequency, weight) partials, sine or square, with an exponential decay."""
    t = np.arange(int(sr * decay * 6)) / sr
    wave = (lambda f: np.sign(np.sin(2 * np.pi * f * t))) if square else (lambda f: np.sin(2 * np.pi * f * t))
    x = sum(w * wave(f) for f, w in parts) * np.exp(-t / decay)
    x[: int(0.001 * sr)] *= np.linspace(0, 1, int(0.001 * sr))
    return (x / np.abs(x).max() * peak).astype(np.float32)


@lru_cache(maxsize=16)
def voice_samples(voice: str, sr: int) -> tuple[np.ndarray, np.ndarray]:
    """(accent, plain) hits of a click voice. All but the stick are synthesized, so no sample license applies."""
    if voice == "hihat":
        return hihat_samples(sr)
    if voice == "beep":  # electronic metronome: a higher tone on the downbeat
        return _tone(sr, ((1760, 1),), 0.03, 0.9), _tone(sr, ((1320, 1),), 0.025, 0.8)
    if voice == "cowbell":  # two detuned square waves, the drum-machine recipe
        bell = ((587, 1), (845, 1))
        return _tone(sr, bell, 0.09, 0.8, square=True), _tone(sr, bell, 0.06, 0.6, square=True)
    if voice == "ping":  # a short high tone
        return _tone(sr, ((2500, 1),), 0.03, 0.9), _tone(sr, ((2000, 1),), 0.025, 0.75)
    hi, lo = load_samples(sr)
    return hi, lo


# Sounds the song click can use, with their names in the app.
VOICES = {"beep": "Метроном", "stick": "Палочки", "cowbell": "Ковбелл", "ping": "Пинг", "hihat": "Хай-хэт"}


def leading_silence(pcm: np.ndarray, sr: int) -> float:
    level = 10 ** (SILENCE_DB / 20)
    for start in range(0, len(pcm), 4096):
        loud = np.any(np.abs(pcm[start:start+4096]) > level, axis=1)
        if loud.any():
            return (start + int(loud.argmax())) / sr
    return len(pcm) / sr


@dataclass
class Rendered:
    pcm: np.ndarray
    offset: float  # original-song time t maps to output time t / speed + offset
    click_samples: list[int]  # click onsets in the output
    clipped: int  # samples that hit full scale
    click: np.ndarray | None = None  # the clicks alone, mono, as they went into pcm


class ClickBus:
    """Sparse immutable click lanes. The audio thread only touches hits in the current block."""

    def __init__(self, points, sr):
        samples = {}
        lanes = {}
        for click, at in points:
            key = click.voice, click.accent, click.gain
            if key not in samples:
                samples[key] = voice_samples(click.voice, sr)[0 if click.accent else 1] * click.gain
            lanes.setdefault(click.lane, []).append((at, samples[key]))
        self.lanes = []
        for events in lanes.values():
            events.sort(key=lambda pair: pair[0])
            self.lanes.append((events, [at for at, hit in events], max(len(hit) for at, hit in events)))

    def hits(self, start, end):
        """Yield only clicks intersecting this block, including tails from earlier beats."""
        for events, offsets, tail in self.lanes:
            for i in range(bisect_left(offsets, start - tail + 1), bisect_left(offsets, end)):
                at, hit = events[i]
                if at + len(hit) > start:
                    yield at, hit

    def mix(self, out, start, gain=1.):
        end = start + len(out)
        peak = 0.
        for at, hit in self.hits(start, end):
            lo, hi = max(at, start), min(at + len(hit), end)
            samples = hit[lo-at:hi-at]
            if len(samples):
                out[lo-start:hi-start] += samples[:, None] * gain
                peak = max(peak, float(samples.max()), -float(samples.min()))
        return peak

    def render(self, frames):
        out = np.zeros((frames, 1), np.float32)
        self.mix(out, 0)
        return out


class StreamTrack:
    """A bounded preview. The audio thread reads the same pages via Clip."""

    dtype = np.dtype("float32")
    ndim = 2

    def __init__(self, batch, lane, frames, channels, offset=0):
        self.offset = offset
        self.batch, self.lane = batch, lane
        self.shape = frames, channels
        self.nbytes = frames * channels * self.dtype.itemsize

    def __len__(self):
        return self.shape[0]

    def window(self, span):
        a, b, step = span.indices(len(self))
        if step != 1:
            raise ValueError("non-contiguous audio window")
        return StreamTrack(self.batch, self.lane, max(0, b-a), self.shape[1], self.offset+a)

    def clip(self):
        return self.batch.clip(self.lane, self.offset, self.offset + len(self))

    def __array__(self, dtype=None, copy=None):
        data = self[:]
        return data.astype(dtype, copy=False) if dtype else data

    def __getitem__(self, index):
        # Non-native consumers (analysis, old playback path) can request a
        # slice without materialising the whole song. Never used by PortAudio.
        rows = index[0] if isinstance(index, tuple) else index
        if isinstance(rows, slice) and rows.step in (1, None):
            a, b, _ = rows.indices(len(self))
            b = max(a, b)
            rest = (slice(None), *index[1:]) if isinstance(index, tuple) else slice(None)
        else:
            a, b, rest = 0, len(self), index
        a, b = a + self.offset, b + self.offset
        _wait_stretch(self.batch, b, None)
        return self.batch.read(self.lane, a, b)[rest]


def _wait_stretch(batch, frames, check_cancel):
    while not batch.wait(frames):
        if check_cancel:
            check_cancel()
    if check_cancel:
        check_cancel()


def _native_tracks(parts, sr):
    return (tone.native is not None and 1000 <= sr <= 384000 and 0 < len(parts) <= 16
            and parts[0].ndim == 2 and 1 <= parts[0].shape[1] <= 8
            and all(x.shape == parts[0].shape and x.dtype == np.float32 for x in parts))


def stream_preview(parts, sr, semis, regions, cursor, check_cancel, *, subtract_stems=False, device_rate=0,
                   offline=False):
    frames = sum(region[3] for region in regions)
    if (not frames or not _native_tracks(parts, sr)
            or not semis and all(region[2] == 1 for region in regions)):
        return None
    workers, budget = _dsp_budget(_limited_dsp.get(), True, bool(device_rate), not device_rate and not offline)
    channels = parts[0].shape[1]
    required = (parts[0].nbytes + frames * channels * 4) * len(parts)
    if device_rate and device_rate != sr:
        required += round(frames * device_rate / sr) * channels * 4 * len(parts)
    if required > budget:
        return None
    batch = (tone.native.Stretch(parts, sr, semis, regions, workers, subtract_stems=True)
             if subtract_stems else tone.native.Stretch(parts, sr, semis, regions, workers))
    # FileMix waits for the exact pages of each block. It can open the encoder
    # and build the click bus while the first block is still being stretched.
    if not offline:
        at = round(cursor * sr)
        # Playback promises a third of a second at the new cursor, even if
        # the producer's first throughput probe succeeds earlier.
        lead = sr * 7 // 4 if _limited_dsp.get() or workers == 1 else sr // 3
        _wait_stretch(batch, min(frames, at + lead), check_cancel)
        while not batch.prime(at):
            if check_cancel:
                check_cancel()
    if check_cancel:
        check_cancel()
    # The extra lane sums the residual and the stems in their original order.
    song = StreamTrack(batch, len(parts) if len(parts) > 1 else 0, frames, channels)
    return song, [StreamTrack(batch, i, frames, channels) for i in range(len(parts)-1)]


def _pump_studio(sink, tracks, sr, rate, semis, regions, workers):
    # One continuous HQ filter per lane. No Python work on the device thread.
    filters = ([soxr.ResampleStream(sr, rate, tracks[0].shape[1], dtype="float32")
                for _ in tracks] if sr != rate else None)

    def convert(i, page, last):
        return filters[i].resample_chunk(page, last=last) if filters else page

    try:
        sink.pump(tracks, sr, semis, regions, workers, convert)
    except Exception:
        import logging
        logging.getLogger("countin").exception("Studio audio preparation failed")


def studio_stream(song, parts, sr, rate, semis, regions, check_cancel, cursor=0.):
    """Render immutable input views directly into a single device-rate cache."""
    import logging
    import time
    from ..diagnostics import metrics

    tracks = [*parts.values(), song]
    if (sr < 8000 or not _native_tracks(tracks, sr) or song.shape[1] > 2
            or not all(x.flags.c_contiguous for x in tracks)):
        return None
    n = sum(piece[3] for piece in regions)
    if n < 3 * sr:
        return None
    frames = int(n * rate / sr + .5)
    workers, budget = _dsp_budget(_limited_dsp.get(), True, True)
    required = frames * song.shape[1] * 4 * len(tracks)
    # Even the serial fallback keeps every output lane. Bound scratch space
    # separately so memory pressure cannot force a larger double render.
    label = f"studio {sr}->{rate}Hz {len(tracks)} lanes {workers} workers {required>>20}/{budget>>20}MiB"
    if required > max(budget, 768 << 20):
        logging.getLogger("countin").info("%s full render", label)
        metrics.record("studio-full")
        return None
    if check_cancel:
        check_cancel()
    begin = time.monotonic()
    batch, sink = tone.native.Stretch.converted(song.shape[1], rate, frames, len(tracks))
    threading.Thread(target=_pump_studio, args=(sink, tracks, sr, rate, semis, regions, workers),
                     name="countin-studio").start()
    del sink
    while not batch.prime(round(cursor*rate)):
        if check_cancel:
            check_cancel()
    if check_cancel:
        check_cancel()
    metrics.record("studio-prime", begin)
    logging.getLogger("countin").info("%s streaming %.1fms", label, (time.monotonic()-begin)*1000)
    converted = [StreamTrack(batch, i, frames, song.shape[1]) for i in range(len(tracks))]
    return converted[0], dict(zip(parts, converted[1:]))


def _convert_pages(sink, tracks, sr, rate):
    # The converters retain their filter histories across page boundaries.
    # The Rust reader only exposes complete pages shared by all tracks.
    converters = [soxr.ResampleStream(sr, rate, x.shape[1], dtype="float32") for x in tracks]
    for start in range(0, len(tracks[0]), 32768):
        stop = min(start + 32768, len(tracks[0]))
        for lane, (x, converter) in enumerate(zip(tracks, converters)):
            if sink.cancelled:
                return
            block = converter.resample_chunk(x[start:stop], last=stop == len(x))
            sink.push(lane, block)


def studio_convert(music, parts, sr, rate, check_cancel, cursor=0):
    """Feed device-rate pages ahead of the duplex cursor, off the audio thread."""
    tracks = [music, *parts.values()]
    frames = int(len(music) * rate / sr + .5)
    channels = music.shape[1]
    if (sr == rate or sr < 8000 or channels > 2 or len(music) < sr * 3
            or not hasattr(getattr(tone.native, "Stretch", None), "converted")
            or not _native_tracks(tracks, sr)):
        return None
    _, budget = _dsp_budget(_limited_dsp.get(), True, True)
    if frames * channels * 4 * len(tracks) > budget:
        return None
    batch, sink = tone.native.Stretch.converted(channels, rate, frames, len(tracks))
    threading.Thread(target=_convert_pages, args=(sink, tracks, sr, rate),
                     name="countin-device-rate", daemon=True).start()
    del sink
    while not batch.prime(round(cursor*rate)):
        if check_cancel:
            check_cancel()
    if check_cancel:
        check_cancel()
    converted = [StreamTrack(batch, i, frames, channels) for i in range(len(tracks))]
    return converted[0], dict(zip(parts, converted[1:]))


class Preroll:
    """A long playback buffer with implicit leading silence, read in callback-sized slices."""

    def __init__(self, song, pad):
        self.song, self.pad = song, pad
        self.dtype = song.dtype
        self.shape = (len(song) + pad, song.shape[1])

    def __len__(self):
        return self.shape[0]

    def block(self, start, end):
        if start >= self.pad:
            return self.song[start - self.pad:end - self.pad].copy()
        out = np.zeros((end - start, self.shape[1]), self.song.dtype)
        if end > self.pad:
            out[self.pad - start:] = self.song[:end - self.pad]
        return out


def click_positions(clicks, sr):
    pad = max(0, -math.floor(min((c.time for c in clicks), default=0.) * sr))
    return pad, [round(c.time*sr) + pad for c in clicks]


def preview_mix(song, sr, clicks, *, lazy=False):
    """The base stays dry. Only a negative count-in needs a padded copy."""
    pad, starts = click_positions(clicks, sr)
    if lazy and pad and (isinstance(song, StreamTrack) or song.nbytes >= 16 * 1024**2):
        base = Preroll(song, pad)
    else:
        base = np.pad(song, ((pad, 0), (0, 0))) if pad else song
    bus = ClickBus(zip(clicks, starts), sr)
    return base, bus, pad / sr, 0


def stretch(x: np.ndarray, sr: int, speed: float, semis: float = 0.0) -> np.ndarray:
    """(n, channels) audio played at speed (0.8 = 20% slower) with its pitch kept, shifted by semis semitones
    without changing its length, through Signalsmith Stretch (MIT). Transients stay on time within about a
    millisecond. The result has round(n / speed) samples."""
    if (speed == 1.0 and not semis) or not len(x):
        return x
    if _native_tracks([x], sr):
        return stretch_many([x], sr, speed, semis)[0]
    return _reference_stretch(x, sr, speed, semis)


def _reference_stretch(x, sr, speed, semis=0.):
    import python_stretch as ps

    st = ps.Signalsmith.Stretch()
    st.preset(x.shape[1], sr)
    st.setTimeFactor(speed)
    if semis:
        st.setTransposeSemitones(semis)
    y = np.asarray(st.process(np.ascontiguousarray(x.T, dtype=np.float32))).T
    n = int(round(len(x) / speed))
    return np.ascontiguousarray(y[:n] if len(y) >= n else np.pad(y, ((0, n - len(y)), (0, 0))), dtype=np.float32)


_limited_dsp = ContextVar("limited_dsp", default=False)
_stretch_pools = {}
_stretch_pool_lock = threading.Lock()
_stretch_memory_ready = threading.Condition()
_stretch_memory_in_use = 0
_STRETCH_MEMORY_LIMIT = 1536 * 1024**2
_URGENT_MEMORY_RESERVE = 192 * 1024**2


def _shared_stretch(name, source_shape, target_shape, source_at, target_at, sr, speed, semis):
    from multiprocessing.shared_memory import SharedMemory

    storage = SharedMemory(name=name)
    source = np.ndarray(source_shape, np.float32, buffer=storage.buf, offset=source_at)
    target = np.ndarray(target_shape, np.float32, buffer=storage.buf, offset=target_at)
    try:
        target[:] = stretch(source, sr, speed, semis)
    finally:
        del source, target
        storage.close()


def _return_stretch_memory(size):
    global _stretch_memory_in_use
    with _stretch_memory_ready:
        _stretch_memory_in_use -= size
        _stretch_memory_ready.notify_all()


def _release_stretch_storage(storage, futures):
    def release():
        size = storage.size
        try:
            storage.unlink()
        except FileNotFoundError:
            pass
        finally:
            try:
                storage.close()
            finally:
                _return_stretch_memory(size)

    if not futures:
        release()
        return
    lock = threading.Lock()
    remaining = len(futures)

    def finished(_future):
        nonlocal remaining
        with lock:
            remaining -= 1
            if not remaining:
                release()

    # Queued work can be cancelled immediately. Running workers keep their mapping
    # until they finish, without making the thread that cancelled the render wait.
    for future in futures:
        future.add_done_callback(finished)


def _stretch_storage(parts, speed, check_cancel, urgent):
    from multiprocessing.shared_memory import SharedMemory

    global _stretch_memory_in_use
    spans = []
    offset = 0
    for part in parts:
        target_shape = (round(len(part) / speed), part.shape[1])
        target_at = offset + part.size * np.dtype(np.float32).itemsize
        spans.append((part.shape, target_shape, offset, target_at))
        offset = target_at + math.prod(target_shape) * np.dtype(np.float32).itemsize
    size = math.ceil(offset / mmap.PAGESIZE) * mmap.PAGESIZE
    limit = _STRETCH_MEMORY_LIMIT - (0 if urgent else _URGENT_MEMORY_RESERVE)
    if not 4 * 1024**2 <= size <= limit:
        return None, ()
    with _stretch_memory_ready:
        while _stretch_memory_in_use + size > limit:
            check_cancel()
            _stretch_memory_ready.wait(.05)
        check_cancel()
        try:
            storage = SharedMemory(create=True, size=size)
        except OSError:
            return None, ()
        _stretch_memory_in_use += storage.size
    return storage, spans


# Updated only on the control side when a native output or recording starts/stops.
_live_streams = set()


def _dsp_budget(limited, urgent, studio=False, preview=False):
    """Reserve capacity for audio/UI. Constrain the number of live processes on small machines."""
    import os

    cores = os.cpu_count() or 2
    workers = min(3 if urgent else 6, max(1, cores - 1))
    # During a Play switch each stem needs the same prefix at the new speed.
    # Reserve three cores and let Stretch.prime throttle after the initial lead.
    if preview and not limited and cores >= 8:
        workers = min(6, cores - 3)
    if not urgent and _live_streams:
        workers = 1
    studio = studio and not limited and not _stretch_memory_in_use
    budget = 384
    if limited:
        workers = min(workers, 1 if cores <= 4 else 2)
    try:
        if sys.platform == "win32":
            import ctypes as c

            class MemoryStatus(c.Structure):
                _fields_ = [("length", c.c_uint32), ("load", c.c_uint32), ("total", c.c_uint64),
                            ("available", c.c_uint64), ("rest", c.c_uint64 * 5)]

            status = MemoryStatus()
            status.length = c.sizeof(status)
            if c.windll.kernel32.GlobalMemoryStatusEx(c.byref(status)):
                if studio:
                    budget = min(2048, status.total // (8 * 1024**2))
                budget = min(budget, status.available // (4 * 1024**2))
                workers = min(workers, max(1, status.available // (768 * 1024**2)))
        elif (sys.platform == "darwin" and cores >= 8 and
              os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") >= 16 * 1024**3):
            budget = 2048 if studio else 512
        elif os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") <= 8 * 1024**3:
            workers, budget = min(workers, 2), 192
    except (OSError, AttributeError, ValueError):
        pass
    if sys.platform == "darwin":
        import ctypes as c
        # Sample current VM pressure on job admission. Older kernels may not expose it.
        try:
            value = c.c_int()
            length = c.c_size_t(c.sizeof(value))
            if c.CDLL(None).sysctlbyname(b"kern.memorystatus_vm_pressure_level",
                                         c.byref(value), c.byref(length), None, 0) == 0:
                if value.value >= 4:
                    workers, budget = 1, 96
                elif value.value >= 2:
                    workers, budget = min(workers, 2), min(budget, 192)
        except (AttributeError, OSError):
            pass
    if _stretch_memory_in_use:
        budget = max(64, budget - _stretch_memory_in_use // 1024**2)
        workers = min(workers, 2)
    return workers, max(1, budget) * 1024**2


def _stretch_windows(data, sr, speed, semis, check_cancel, urgent, capacity):
    """Bound native scratch space when even one signal exceeds the DSP budget."""
    # The binding pads each call. Discard the padding region and blend the two
    # valid interiors, using absolute sample positions to avoid cumulative drift.
    guard = round(.5 * sr)
    blend = round(.04 * sr / speed)
    step = max(2 * sr, capacity - 3 * guard)
    frames = round(len(data) / speed)
    result = np.empty((frames, data.shape[1]), np.float32)
    for start in range(0, len(data), step):
        if check_cancel:
            check_cancel()
        end = min(start + step, len(data))
        left = max(0, start - guard)
        right = min(len(data), end + guard)
        first, last = round(start / speed), round(end / speed)
        n = min(blend, last - first) if start else 0
        extra = min(blend, frames - last)
        piece, = stretch_many([data[left:right]], sr, speed, semis, check_cancel=check_cancel,
                              urgent=urgent, _windowed=True)
        offset = first - round(left / speed)
        piece = piece[offset:offset + last - first + extra]
        if len(piece) < last - first + extra:
            piece = np.pad(piece, ((0, last - first + extra - len(piece)), (0, 0)))
        if n:
            fade = np.linspace(0, 1, n, dtype=np.float32)[:, None]
            result[first:first + n] *= 1 - fade
            result[first:first + n] += piece[:n] * fade
        result[first + n:last + extra] = piece[n:]
        del piece
    return result


def stretch_many(parts: list[np.ndarray], sr: int, speed: float, semis: float = 0.0, *,
                 check_cancel=None, urgent=False, _windowed=False) -> list[np.ndarray]:
    """Use native workers, retaining the process pool for source-only installs."""
    if (speed == 1.0 and not semis) or not parts:
        return list(parts)
    # Keep a continuous DSP stream whenever a single channel fits the budget.
    limited = _limited_dsp.get()
    per_part = max(1, int(parts[0].nbytes * (1 + 1 / speed)))
    workers, budget = _dsp_budget(limited, urgent)
    if limited and per_part > budget and not _windowed:
        capacity = int(len(parts[0]) * budget / per_part)
        return [_stretch_windows(x, sr, speed, semis, check_cancel, urgent, capacity) for x in parts]
    group = min(workers, max(1, budget // per_part))
    if len(parts) > group:
        return [y for i in range(0, len(parts), group)
                for y in stretch_many(parts[i:i + group], sr, speed, semis,
                                      check_cancel=check_cancel, urgent=urgent)]
    if _native_tracks(parts, sr):
        frames = round(len(parts[0]) / speed)
        if not frames:
            return [x[:0] for x in parts]
        if check_cancel:
            check_cancel()
        batch = tone.native.Stretch(parts, sr, semis, [(0, len(parts[0]), speed, frames, 0, 0)], workers)
        if not urgent and _live_streams:
            batch.background()
        _wait_stretch(batch, frames, check_cancel)
        return [batch.read(i, 0, frames) for i in range(len(parts))]

    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor, wait
    from concurrent.futures.process import BrokenProcessPool
    pending = []
    pool = None
    storage = None
    try:
        with _stretch_pool_lock:
            pool = _stretch_pools.get(urgent)
            if pool is None:
                import atexit

                # Cursor renders can run while an obsolete full-song DSP call is finishing.
                pool = _stretch_pools[urgent] = ProcessPoolExecutor(workers, mp_context=mp.get_context("spawn"))
                atexit.register(pool.shutdown, wait=False, cancel_futures=True)
        if check_cancel and sys.platform in ("darwin", "win32"):
            storage, spans = _stretch_storage(parts, speed, check_cancel, urgent)
        for i, part in enumerate(parts):
            if check_cancel:
                check_cancel()
            if storage is None:
                pending.append(pool.submit(stretch, part, sr, speed, semis))
                continue
            source_shape, target_shape, source_at, target_at = spans[i]
            source = np.ndarray(source_shape, np.float32, buffer=storage.buf, offset=source_at)
            try:
                for start in range(0, len(part), 262144):
                    check_cancel()
                    end = start + 262144
                    source[start:end] = part[start:end]
            finally:
                del source
            pending.append(pool.submit(_shared_stretch, storage.name, source_shape, target_shape,
                                       source_at, target_at, sr, speed, semis))
        if check_cancel:
            remaining = set(pending)
            while remaining:
                check_cancel()
                _, remaining = wait(remaining, timeout=.05)
            check_cancel()
        result = [future.result() for future in pending]
        if storage is not None:
            result = []
            for _, shape, _, offset in spans:
                check_cancel()
                result.append(np.ndarray(shape, np.float32, buffer=storage.buf, offset=offset).copy())
        return result
    except (BrokenProcessPool, OSError):
        with _stretch_pool_lock:
            if _stretch_pools.get(urgent) is pool:
                _stretch_pools.pop(urgent, None)
        result = []
        for part in parts:
            if check_cancel:
                check_cancel()
            result.append(stretch(part, sr, speed, semis))
        return result
    finally:
        for future in pending:
            future.cancel()
        if storage is not None:
            _release_stretch_storage(storage, pending)


def render(pcm: np.ndarray, sr: int, clicks: list[Click], first_downbeat: float,
           pre_roll: str = "keep", volume_db: float = 0.0,
           samples: tuple[np.ndarray, np.ndarray] | None = None, speed: float = 1.0, semis: float = 0.0,
           click_pan: int = 0, limit_click=True) -> Rendered:
    """Mix clicks into the song. Audio before the downbeat stays and gets the clicks on top.

    trim cuts leading silence first, never past the downbeat.
    Silence gets prepended when the song starts too late to hold the count-in.
    With speed below 1 the song gets slower with its pitch kept (stretch) and the clicks land on the slowed
    grid as they are, so they stay crisp.
    """
    if first_downbeat >= len(pcm) / sr:
        raise ValueError(f"downbeat {first_downbeat:.3f} s is past the end of the song")
    hi, lo = samples or load_samples(sr)

    cut = min(int(leading_silence(pcm, sr) * sr), int(first_downbeat * sr)) if pre_roll == "trim" else 0
    earliest = min((c.time for c in clicks), default=cut / sr)

    # Each click rounds from its own float time, so error never accumulates.
    pad = max(0, -math.floor((earliest * sr - cut) / speed))
    starts = [int(round((c.time * sr - cut) / speed)) + pad for c in clicks]

    song = stretch_many([pcm[cut:]], sr, speed, semis)[0]
    out = np.zeros((pad + len(song), pcm.shape[1]), dtype=np.float32)
    out[pad:] = song

    # The song is never touched. A click that would push the mix past CEILING gets turned down as a whole, so
    # its shape stays clean, by up to LIMIT_DB; overs left after that (a hot master's own peaks) get counted.
    g = 10 ** (volume_db / 20)
    clipped = 0
    alone = np.zeros(len(out), dtype=np.float32)
    balance = balanced(1., click_pan, out.shape[1])
    for c, s in zip(clicks, starts):
        pair = (hi, lo) if c.voice == "stick" else voice_samples(c.voice, sr)
        x = (pair[0] if c.accent else pair[1]) * (g * c.gain)
        end = min(len(out), s + len(x))
        mono = x[:end - s]
        x = mono[:, None] * balance
        y = out[s:end]
        over = (np.abs(y + x) > CEILING) & (x != 0)
        scale = 1.
        if limit_click and over.any():
            room = np.where(np.sign(y) == np.sign(x), CEILING - np.abs(y), CEILING + np.abs(y))
            k = np.clip(room[over] / np.abs(np.broadcast_to(x, y.shape)[over]), 0.0, 1.0).min()
            scale = max(k, 10 ** (-LIMIT_DB / 20))
            x = x * scale
        before = np.abs(y) > 1.0
        y += x
        alone[s:end] += mono * scale
        clipped += int(np.sum((np.abs(y) > 1.0) & ~before))
    return Rendered(out, (pad - cut / speed) / sr, starts, clipped, alone)


def click_track(clicks: list[Click], sr: int, start: float, length: int, volume_db: float = 0.0,
                speed: float = 1.0) -> np.ndarray:
    """The clicks alone as mono audio of `length` samples, song time `start` at sample 0, at `speed`."""
    hi, lo = load_samples(sr)
    out = np.zeros(length, dtype=np.float32)
    g = 10 ** (volume_db / 20)
    for c in clicks:
        s = int(round((c.time - start) / speed * sr))
        pair = (hi, lo) if c.voice == "stick" else voice_samples(c.voice, sr)
        x = (pair[0] if c.accent else pair[1]) * (g * c.gain)
        if 0 <= s < length:
            n = min(len(x), length - s)
            out[s : s + n] += x[:n]
    return out


def _k_weight(sr: int, n: int) -> np.ndarray:
    """|H|² of the BS.1770 K-weighting (high shelf, then high-pass) at the rfft bins of an n-sample signal."""
    w = 2 * np.pi * np.fft.rfftfreq(n, 1 / sr) / sr
    z = np.exp(-1j * w)

    def biquad(b, a):
        return np.abs((b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)) ** 2

    A, w0 = 10 ** (4.0 / 40), 2 * np.pi * 1500 / sr
    al, c, r = np.sin(w0) / (2 / np.sqrt(2)), np.cos(w0), np.sqrt(10 ** (4.0 / 40))
    shelf = biquad((A * ((A + 1) + (A - 1) * c + 2 * r * al), -2 * A * ((A - 1) + (A + 1) * c), A * ((A + 1) + (A - 1) * c - 2 * r * al)),
                   ((A + 1) - (A - 1) * c + 2 * r * al, 2 * ((A - 1) - (A + 1) * c), (A + 1) - (A - 1) * c - 2 * r * al))
    w0 = 2 * np.pi * 38 / sr
    al, c = np.sin(w0) / (2 * 0.5), np.cos(w0)
    hp = biquad(((1 + c) / 2, -(1 + c), (1 + c) / 2), (1 + al, -2 * c, 1 - al))
    return shelf * hp


def loudness(pcm: np.ndarray, sr: int) -> float:
    """Integrated loudness in LUFS (BS.1770-4: K-weighting, 400 ms blocks, absolute and relative gates). The
    filter runs in the frequency domain with zero phase, which leaves the block energies as they are."""
    n = len(pcm)
    if n < int(0.4 * sr):
        return -70.0
    block, hop = int(0.4 * sr), int(0.1 * sr)
    # Keep the filter tails in a guard region. Only accumulate complete, hop-aligned blocks.
    batch = 20
    fft_size = 1 << (block + (batch + 1) * hop - 1).bit_length()
    weight = np.sqrt(_k_weight(sr, fft_size))
    z = np.zeros(1 + (n - block) // hop)
    for i in range(0, len(z), batch):
        first = max(0, (i - 1) * hop)
        starts = np.arange(i, min(i + batch, len(z))) * hop - first
        for ch in range(pcm.shape[1]):
            x = pcm[first:first + fft_size, ch].astype(np.float64)
            y = np.fft.irfft(np.fft.rfft(x, fft_size) * weight)
            c = np.concatenate([[0.0], np.cumsum(y * y)])
            z[i:i + batch] += (c[starts + block] - c[starts]) / block
    lk = -0.691 + 10 * np.log10(z + 1e-12)
    z = z[lk > -70]
    if not len(z):
        return -70.0
    rel = -0.691 + 10 * np.log10(z.mean()) - 10
    z = z[-0.691 + 10 * np.log10(z) > rel]
    return float(-0.691 + 10 * np.log10(z.mean()))


def normalize(pcm: np.ndarray, sr: int, target: float = -14.0, peak_db: float = -1.0) -> np.ndarray:
    """pcm brought to `target` LUFS, as streaming services play songs, but never past peak_db: a dynamic song
    stays a little quieter instead of getting squashed."""
    gain = 10 ** ((target - loudness(pcm, sr)) / 20)
    peak = float(np.abs(pcm).max()) or 1.0
    return (pcm * min(gain, 10 ** (peak_db / 20) / peak)).astype(np.float32)
