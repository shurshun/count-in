"""Non-destructive cuts and playback rates in source seconds."""

from dataclasses import dataclass

import numpy as np

from . import render as rd


@dataclass(frozen=True)
class Edit:
    start: float
    end: float
    speed: float | None = None  # None cuts the interval; speeds are relative to the original


@dataclass(frozen=True)
class Loop:
    name: str
    start: float
    end: float
    speed: float


def with_edit(edits: tuple[Edit, ...], start: float, end: float, speed: float | None) -> tuple[Edit, ...]:
    """Replace only the selected type of edit. A rate can be set across an existing cut."""
    pieces = [*without_edit(edits, start, end, cutting=speed is None), Edit(start, end, speed)]
    return tuple(sorted(pieces, key=lambda e: (e.start, e.end)))


def without_edit(edits: tuple[Edit, ...], start: float, end: float, *, cutting: bool) -> tuple[Edit, ...]:
    pieces = []
    for e in edits:
        if (e.speed is None) != cutting or e.end <= start or e.start >= end:
            pieces.append(e)
        else:
            if e.start < start:
                pieces.append(Edit(e.start, start, e.speed))
            if e.end > end:
                pieces.append(Edit(end, e.end, e.speed))
    return tuple(sorted(pieces, key=lambda e: (e.start, e.end)))


def from_json(rows, duration: float) -> tuple[Edit, ...]:
    edits = ()
    for row in rows or ():
        try:
            e = Edit(**row)
            if 0 <= e.start < e.end <= duration and (e.speed is None or .5 <= e.speed <= 1.5):
                edits = with_edit(edits, e.start, e.end, e.speed)
        except (TypeError, ValueError):
            continue
    return edits if Timeline(duration, 1.0, edits).length >= .02 else ()


@dataclass(frozen=True)
class Fade:
    edge: float
    length: float
    incoming: bool
    seam: bool = False

    @property
    def tip(self):
        return self.edge + (self.length if self.incoming else -self.length)


def cuts(edits):
    result = []
    for e in edits:
        if e.speed is None:
            if result and e.start <= result[-1].end:
                e = Edit(result.pop().start, e.end)
            result.append(e)
    return tuple(result)


def valid_fades(rows, duration, edits):
    edges = {(at, incoming) for cut in cuts(edits)
             for at, incoming in ((cut.start, False), (cut.end, True))}
    result = {}
    for row in rows if isinstance(rows, (tuple, list)) else ():
        try:
            f = row if isinstance(row, Fade) else Fade(**row)
            if (isinstance(f.incoming, bool) and isinstance(f.seam, bool)
                    and 0 <= f.edge <= duration and f.length > 0 and -1e-8 <= f.tip <= duration + 1e-8
                    and (not f.seam or (f.edge, f.incoming) in edges)):
                result[f.edge, f.incoming] = f
        except (TypeError, ValueError, OverflowError):
            continue
    return tuple(result.values())


def faded(samples, sr, offset, fades):
    """Source-time envelope, also for partial renders. Never overwrite cached PCM."""
    out = samples
    for fade in fades:
        a, b = sorted((round(fade.edge * sr), round(fade.tip * sr)))
        lo, hi = max(a, offset), min(b, offset + len(samples))
        if lo >= hi:
            continue
        if out is samples:
            out = samples.copy()
        for left in range(lo, hi, 65536):
            right = min(left + 65536, hi)
            phase = np.arange(left - a, right - a, dtype=np.float64) / max(1, b - a - 1)
            if not fade.incoming:
                phase = 1 - phase
            gain = (phase * phase * (3 - 2 * phase)).astype(np.float32)
            out[left-offset:right-offset] *= gain[:, None] if out.ndim == 2 else gain
    return out


def fade_tracks(mix, parts, sr, offset, fades):
    if not fades:
        return mix, parts
    return faded(mix, sr, offset, fades), parts and {
        name: faded(stem, sr, offset, fades) for name, stem in parts.items()}


class Timeline:
    def __init__(self, duration: float, speed: float, edits: tuple[Edit, ...], fade_ms: float = 5.0):
        self.duration = duration
        self.speed = speed
        self.fade_ms = fade_ms
        self.pieces: list[tuple[float, float, float, float, float]] = []
        if rd.tone.native is not None:
            self.pieces = rd.tone.native.timeline(duration, speed, [(e.start, e.end, e.speed) for e in edits])
            self.length = self.pieces[-1][-1] if self.pieces else 0.
            return
        edges = sorted({0.0, duration, *(x for e in edits for x in (e.start, e.end))})
        at = 0.0
        for a, b in zip(edges, edges[1:]):
            active = [e for e in edits if e.start <= a < e.end]
            if any(e.speed is None for e in active):
                continue
            rate = active[0].speed if active else speed
            end = at + (b - a) / rate
            if self.pieces and self.pieces[-1][1:3] == (a, rate):
                first, _, _, origin, _ = self.pieces[-1]
                self.pieces[-1] = (first, b, rate, origin, end)
            else:
                self.pieces.append((a, b, rate, at, end))
            at = end
        self.length = at

    def slices(self, start: float, end: float):
        """Surviving intersections of a source interval, including virtual pre-roll and MIDI tail."""
        if start < min(end, 0):
            yield start, min(end, 0), self.speed
        for a, b, rate, _, _ in self.pieces:
            if max(a, start) < min(b, end):
                yield max(a, start), min(b, end), rate
        if max(start, self.duration) < end:
            yield max(start, self.duration), end, self.speed

    def contains(self, t: float) -> bool:
        return t < 0 or any(a <= t < b for a, b, *_ in self.pieces)

    def rate_at(self, t: float) -> float:
        return next((rate for _, b, rate, _, _ in self.pieces if t < b), self.speed)

    def output_at(self, t: float) -> float:
        if t < 0:
            return t / self.speed
        for a, b, rate, at, _ in self.pieces:
            if t <= b:
                return at + max(0.0, t - a) / rate
        return self.length + max(0.0, t - self.duration) / self.speed

    def source_at(self, t: float) -> float:
        if t < 0:
            return t * self.speed
        for a, _, rate, at, end in self.pieces:
            if t < end:
                return a + max(0.0, t - at) * rate
        return self.duration + (t - self.length) * self.speed

    def stretch_regions(self, sr, start, end):
        if hasattr(rd.tone.native, "stretch_regions"):
            yield from rd.tone.native.stretch_regions(self.pieces, self.duration, self.speed, self.fade_ms,
                                                       sr, start, end)
            return
        offset = round(start * sr)
        pieces = list(self.slices(max(0.0, start), end))
        for k, (a, b, rate) in enumerate(pieces):
            n = round(self.output_at(b) * sr) - round(self.output_at(a) * sr)
            fade = min(n // 2, round(self.fade_ms * sr / 1000))
            up = fade if k and a > pieces[k - 1][1] + 1e-8 else 0
            if k == 0 and self.pieces and a == self.pieces[0][0] and a > 0:
                up = min(fade, round(.002 * sr / rate))
            down = fade if k + 1 < len(pieces) and b < pieces[k + 1][0] - 1e-8 else 0
            yield round(a * sr) - offset, round(b * sr) - offset, rate, n, up, down

    def audio(self, tracks: list[np.ndarray], sr: int, start: float, end: float, semis: float, *,
              check_cancel=None, urgent=False) -> list[np.ndarray]:
        """Stretch the surviving slices together and keep every part sample-aligned with the time map."""
        regions = list(self.stretch_regions(sr, start, end))
        # A single uncut span needs no second full-sized set of destination buffers.
        if len(regions) == 1 and not regions[0][4]:
            i, j, rate, n, _, _ = regions[0]
            if check_cancel:
                check_cancel()
            rendered = rd.stretch_many([x[i:j] for x in tracks], sr, rate, semis,
                                       check_cancel=check_cancel, urgent=urgent)
            result = []
            for x, y in zip(tracks, rendered):
                if len(y) < n:
                    result.append(np.pad(y, ((0, n-len(y)), (0, 0))))
                else:
                    result.append(y[:n].copy() if np.shares_memory(x, y) else y[:n])
            return result
        frames = sum(r[3] for r in regions)
        if frames and rd._native_tracks(tracks, sr) and all(0 <= i <= j <= len(tracks[0])
                                                           for i, j, *_ in regions):
            workers, budget = rd._dsp_budget(rd._limited_dsp.get(), urgent)
            need = (tracks[0].nbytes + frames * tracks[0].shape[1] * 4) * len(tracks)
            if need <= budget:
                batch = rd.tone.native.Stretch(tracks, sr, semis, regions, workers)
                rd._wait_stretch(batch, frames, check_cancel)
                return [batch.read(i, 0, frames) for i in range(len(tracks))]
        out = [np.empty((sum(r[3] for r in regions), *x.shape[1:]), dtype=x.dtype) for x in tracks]
        at = 0
        for i, j, rate, n, fade_in, fade_out in regions:
            up = np.linspace(0, 1, fade_in, endpoint=False, dtype=np.float32)[:, None] if fade_in else None
            down = np.linspace(0, 1, fade_out, endpoint=False, dtype=np.float32)[:, None] if fade_out else None
            if check_cancel:
                check_cancel()
            for parts, part in zip(out, rd.stretch_many([x[i:j] for x in tracks], sr, rate, semis,
                                                       check_cancel=check_cancel, urgent=urgent)):
                part = part[:n] if len(part) >= n else np.pad(part, ((0, n - len(part)), (0, 0)))
                parts[at:at + n] = part
                if fade_in:
                    parts[at:at + fade_in] *= up
                if fade_out:
                    parts[at + n - fade_out:at + n] *= down[::-1]
            at += n
        return out
