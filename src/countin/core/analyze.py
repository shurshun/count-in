"""Beat and downbeat detection with beat_this over the whole song, plus a sub-frame grid fit for the song start."""

from dataclasses import dataclass, field
import logging
import threading
from functools import lru_cache

import numpy as np

from . import assets
from .render import leading_silence

FPS = 50  # beat_this frame rate, 20 ms per frame
GRID_BEATS = 16


class RhythmError(ValueError):
    """The detected beats do not support a count-in grid."""


@dataclass
class Analysis:
    beats: np.ndarray  # seconds, sub-frame refined
    downbeats: np.ndarray
    bpm: float  # line fit over the first GRID_BEATS beats from the first downbeat
    first_downbeat: float  # grid phase fitted over the same beats
    confidence: float  # 0..1
    activation: float  # mean beat probability at detected beats
    regularity: float  # timing jitter around the fitted grid, scaled to 0..1
    beats_per_bar: int  # most common beat count between downbeats
    bar_agreement: float = 1.0  # share of the next downbeats that sit on the chosen bar phase
    alt_downbeat: float | None = None  # first beat on the bar phase most later downbeats agree on
    snap_ms: float = 0.0  # shift from the fitted grid to the audio attack
    notes: list[str] = field(default_factory=list)
    manual: bool = False
    pickup_start: float | None = None  # audio entrance before the first full bar

    @property
    def period(self) -> float:
        return 60.0 / self.bpm


@lru_cache(maxsize=1)
def _model():
    from beat_this.inference import Audio2Frames

    ckpt = assets.path("final0.ckpt")
    if not ckpt.exists():
        raise RuntimeError(f"beat_this checkpoint missing: {ckpt}")
    return Audio2Frames(checkpoint_path=str(ckpt), device="cpu")


_mps = None
_warm_lock = threading.Lock()
_log = logging.getLogger("countin")


def warm_beats():
    """Publish only a working model. First open can still take the CPU path."""
    import platform
    if platform.system() != "Darwin" or int(platform.mac_ver()[0].split(".")[0]) < 15:
        return
    global _mps
    if not _warm_lock.acquire(False):
        return
    try:
        import torch
        if _mps is not None or not torch.backends.mps.is_available():
            return
        from beat_this.inference import Audio2Frames
        candidate = Audio2Frames(checkpoint_path=str(assets.path("final0.ckpt")), device="mps")
        with torch.inference_mode():
            result = candidate(np.zeros(441000, np.float32), 44100)
            if all(torch.isfinite(y).all().item() for y in result):
                _mps = candidate
    except Exception:
        _log.warning("Beat warm-up unavailable, keeping CPU", exc_info=True)
    finally:
        _warm_lock.release()


def _logits(mono, sr):
    global _mps
    model = _mps
    if model is not None and _warm_lock.acquire(False):
        try:
            import torch
            with torch.inference_mode():
                b, d = (y.cpu() for y in model(mono, sr))
                if not torch.isfinite(b).all() or not torch.isfinite(d).all():
                    raise ValueError("Invalid beat predictions")
                _log.info("Beat detection on MPS")
                return b, d
        except Exception:
            _mps = None
            _log.warning("Beat detection failed on MPS, retrying on CPU", exc_info=True)
        finally:
            _warm_lock.release()
    _log.info("Beat detection on CPU")
    return _model()(mono, sr)


def _refine(times: np.ndarray, logits: np.ndarray) -> np.ndarray:
    """Parabolic interpolation of the logit peak around each detected frame."""
    out = []
    for t in times:
        i = int(round(t * FPS))
        if 0 < i < len(logits) - 1:
            a, b, c = logits[i - 1], logits[i], logits[i + 1]
            den = a - 2 * b + c
            off = 0.5 * (a - c) / den if den < 0 else 0.0
            out.append((i + np.clip(off, -0.5, 0.5)) / FPS)
        else:
            out.append(i / FPS)
    return np.array(out)


def detect(pcm: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Refined beats, refined downbeats, beat probabilities per frame, over the whole song.

    The whole song costs about two seconds for three minutes; fill zones need the bars to the end.
    """
    from beat_this.model.postprocessor import Postprocessor

    mono = pcm.mean(axis=1)
    beat_logits, down_logits = _logits(mono, sr)
    beats, downs = Postprocessor(type="minimal", fps=FPS)(beat_logits, down_logits)
    bl = beat_logits.cpu().numpy()
    return _refine(np.asarray(beats), bl), _refine(np.asarray(downs), down_logits.cpu().numpy()), 1 / (1 + np.exp(-bl))


def fit_grid(beats: np.ndarray, start: int, n: int = GRID_BEATS) -> tuple[float, float, float, float]:
    """(period, phase, jitter, inlier share) of the grid through n beat slots from beats[start].

    Each beat gets its slot index from the median interval, so missed beats (a half-time intro)
    leave gaps instead of shifting the count. A least-squares line through the slots averages out
    the 20 ms frame quantization.
    """
    seg = beats[start : start + n]
    if len(seg) < 3:
        raise RhythmError("too few beats after the first downbeat")
    period = float(np.median(np.diff(seg)))
    k = np.round((seg - seg[0]) / period)
    resid = seg - seg[0] - k * period
    k, seg, resid = k[k < n], seg[k < n], resid[k < n]
    good = np.abs(resid) < 0.25 * period
    if good.sum() < 3:
        raise RhythmError("beats do not fit a steady grid")
    slope, phase = np.polyfit(k[good], seg[good], 1)
    jitter = float(np.std(seg[good] - (phase + k[good] * slope)))
    return float(slope), float(phase), jitter, float(good.mean())


def snap_onset(pcm: np.ndarray, sr: int, t: float, radius: float = 0.025, min_rise_db: float = 12.0) -> float | None:
    """Sample-exact attack within t ± radius, or None when the audio has no clear attack there.

    Of several attacks in the window, the one nearest t wins, so a grace note or pick noise
    just before the beat cannot pull the downbeat away.
    """
    block = sr // 1000
    lo = int((t - radius) * sr) - 4 * block
    hi = int((t + radius) * sr)
    n = (hi - lo) // block + 1

    # Zeros stand in for audio before the file start and after its end.
    a, b = max(lo, 0), max(0, min(lo + n * block, len(pcm)))
    mono = np.abs(pcm[a:b].mean(axis=1))
    x = np.zeros(n * block, dtype=mono.dtype)
    if a < b:
        x[a - lo : b - lo] = mono
    env = 20 * np.log10(x.reshape(n, block).max(axis=1) + 1e-9)
    rise = env[4:] - np.array([env[j - 4 : j].max() for j in range(4, len(env))])

    # Each attack shows up as a run of rising blocks; its first block is the onset.
    up = rise >= min_rise_db
    starts = np.flatnonzero(up & ~np.r_[False, up[:-1]])
    if not len(starts):
        return None
    j = int(starts[np.argmin(np.abs(lo + (starts + 4) * block - t * sr))])

    # First sample in the attack block above the level before it plus half the rise.
    s = (j + 4) * block
    thr = 10 ** ((env[j : j + 4].max() + rise[j] / 2) / 20)
    hit = np.flatnonzero(x[s : s + block] > thr)
    return (lo + s + (hit[0] if len(hit) else 0)) / sr


def beat_period(a: "Analysis", beats_per_bar: int) -> tuple[float, str | None]:
    """Click period for a meter with `beats_per_bar` beats.

    The detector may count eighths in 6/8 or half time in 4/4. The bar length stays right
    in those cases, so the period gets rescaled from it. Other mismatches only get a note.
    """
    if not a.beats_per_bar or a.beats_per_bar == beats_per_bar:
        return a.period, None
    ratio = a.beats_per_bar / beats_per_bar
    if any(np.isclose(ratio, r) for r in (1 / 3, 1 / 2, 2, 3)):
        return a.period * ratio, f"detector counts {a.beats_per_bar} beats per bar, period scaled by {ratio:g}"
    return a.period, f"detector counts {a.beats_per_bar} beats per bar, the meter expects {beats_per_bar}"


def analyze(pcm: np.ndarray, sr: int, detection=None) -> Analysis:
    beats, downs, prob = detect(pcm, sr) if detection is None else detection
    if len(beats) < 4 or len(downs) == 0:
        raise RhythmError("no stable beat found")

    notes = []
    start = int(np.argmin(np.abs(beats - downs[0])))
    try:
        period, t0, jitter, share = fit_grid(beats, start)
    except RhythmError:
        # An intro can have sparse or irregular onsets. Use the first later downbeat
        # whose following beats give a reliable grid, without extrapolating it back.
        for index, downbeat in enumerate(downs[1:], 1):
            candidate = int(np.argmin(np.abs(beats - downbeat)))
            if len(beats) - candidate < GRID_BEATS:
                raise
            try:
                fitted = fit_grid(beats, candidate)
            except RhythmError:
                continue
            if fitted[0] > 0 and fitted[2] < 0.02 and fitted[3] >= 0.75:
                period, t0, jitter, share = fitted
                start, downs = candidate, downs[index:]
                notes.append("beat grid starts later in the song; check the downbeat marker")
                break
        else:
            raise

    # A short first interval can be a pickup mislabeled as a downbeat. Require three
    # consecutive full bars at the same beat count and phase before dropping that label.
    if len(downs) >= 5:
        lengths = np.diff(downs[:5])
        full_beats = int(round(np.median(lengths[1:]) / period))
        if (2 <= full_beats <= 12 and 0 < lengths[0] < (full_beats - 0.5) * period
                and np.all(np.abs(lengths[1:] - full_beats * period) < 0.22 * period)):
            candidate = int(np.argmin(np.abs(beats - downs[1])))
            try:
                fitted = fit_grid(beats, candidate)
            except RhythmError:
                pass
            else:
                p, phase, error, support = fitted
                expected = phase + np.arange(4) * full_beats * p
                if error < 0.02 and support >= 0.75 and np.all(np.abs(downs[1:5] - expected) < 0.22 * p):
                    period, t0, jitter, share = fitted
                    start, downs = candidate, downs[1:]

    # 20 ms of timing jitter around the fitted grid counts as no regularity at all.
    regularity = float(max(0.0, 1 - jitter / 0.02) * share)
    seg = beats[start : start + GRID_BEATS]
    frames = np.clip(np.round(seg * FPS).astype(int), 0, len(prob) - 1)
    activation = float(prob[frames].mean())

    counts = [int(np.sum((beats >= a - 0.05) & (beats < b - 0.05))) for a, b in zip(downs[:9], downs[1:9])]
    bpb = int(np.bincount(counts).argmax()) if counts else 0
    if counts and np.mean(np.array(counts) == bpb) < 0.7:
        notes.append("bar length varies between downbeats")

    # Bar phase: later downbeats should land a whole number of bars after t0.
    agreement, alt = 1.0, None
    later = downs[1:5]
    if bpb and len(later):
        slots = np.round((later - t0) / period).astype(int) % bpb
        agreement = float(np.mean(slots == 0))
        if agreement < 0.5:
            alt = t0 + int(np.bincount(slots).argmax()) * period
            notes.append(f"later downbeats disagree with the first one; candidate {alt:.3f} s")

    snapped = snap_onset(pcm, sr, t0)
    snap_ms = 0.0
    if snapped is not None:
        snap_ms = (snapped - t0) * 1000
        t0 = snapped
    else:
        notes.append("no clear attack at the downbeat, using the beat grid")

    pickup = None
    if bpb and len(later) >= 3 and agreement >= 0.75 and beats[0] < t0 - 0.15 * period:
        onset = leading_silence(pcm[:max(0, round(t0 * sr))], sr)
        if t0 - bpb * period < onset < t0 - 0.15 * period:
            pickup = onset

    return Analysis(
        beats=beats, downbeats=downs, bpm=60.0 / period, first_downbeat=t0,
        confidence=activation * regularity * agreement, activation=activation, regularity=regularity,
        beats_per_bar=bpb, bar_agreement=agreement, alt_downbeat=alt, snap_ms=snap_ms, notes=notes, pickup_start=pickup,
    )


# Krumhansl-Kessler key profiles: how strongly each scale degree belongs to a major or a minor key.
MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
NOTES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")


def detect_key(pcm: np.ndarray, sr: int) -> tuple[int, bool, float]:
    """(tonic pitch class, minor, confidence 0..1) from the song's average chroma matched against the 24
    rotated key profiles. No model: about 0.3 s for a 4-minute song."""
    import soxr

    rate = 11025
    x = soxr.resample(pcm.mean(axis=1), sr, rate).astype(np.float32)
    n, hop = 8192, 4096
    if len(x) < n:
        return 0, False, 0.0
    frames = np.lib.stride_tricks.sliding_window_view(x, n)[::hop]
    window = np.hanning(n).astype(np.float32)
    f = np.fft.rfftfreq(n, 1 / rate)
    band = (f >= 55) & (f <= 2000)
    pc = np.round(12 * np.log2(f[band] / 440.0) + 69).astype(int) % 12
    profile = np.zeros(12)
    # Bound FFT scratch space for long tracks on machines with little RAM.
    for start in range(0, len(frames), 64):
        power = np.abs(np.fft.rfft(frames[start : start + 64] * window, axis=1)) ** 2
        power = power[:, band]
        chroma = np.column_stack([power[:, pc == k].sum(axis=1) for k in range(12)])
        chroma /= chroma.sum(axis=1, keepdims=True) + 1e-12  # loud and quiet frames count equally
        profile += chroma.sum(axis=0)
    profile /= len(frames)
    if np.ptp(profile) == 0:
        return 0, False, 0.0
    scores = [(np.corrcoef(profile, np.roll(p, t))[0, 1], t, minor)
              for minor, p in ((False, MAJOR), (True, MINOR)) for t in range(12)]
    scores.sort(reverse=True)
    best, second = scores[0][0], scores[1][0]
    return scores[0][1], scores[0][2], float(np.clip((best - second) * 5 + best * 0.5, 0, 1))


def key_name(tonic: int, minor: bool, semis: int = 0) -> str:
    return NOTES[(tonic + semis) % 12] + ("m" if minor else "")
