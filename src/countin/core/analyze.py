"""Beat and downbeat detection with beat_this over the whole song, plus a sub-frame grid fit for the song start."""

from dataclasses import dataclass, field, replace
import logging
import threading
from functools import lru_cache

import numpy as np

from . import assets
from .render import leading_silence

FPS = 50  # beat_this frame rate, 20 ms per frame
GRID_BEATS = 16
LOW_CONFIDENCE = 0.4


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
    reviewed: bool = False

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


def _analysis_mono(pcm: np.ndarray) -> np.ndarray:
    """Average stereo pairs directly, without a reduction per sample or modifying the source."""
    if pcm.shape[1] == 2 and pcm.dtype == np.float32:
        mono = pcm[:, 0] + pcm[:, 1]
        mono *= 0.5
        return mono
    return pcm.mean(axis=1)


def detect(pcm: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Refined beats, refined downbeats, beat probabilities per frame, over the whole song.

    The whole song costs about two seconds for three minutes; fill zones need the bars to the end.
    """
    return _postprocess(*_logits(_analysis_mono(pcm), sr))


def _postprocess(beat_logits, down_logits):
    from beat_this.model.postprocessor import Postprocessor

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
    return (*_grid_line(k[good], seg[good]), float(good.mean()))


def _grid_line(slots, times):
    from . import tone

    if hasattr(tone.native, "grid_line"):
        return tone.native.grid_line(np.ascontiguousarray(slots, dtype=float),
                                     np.ascontiguousarray(times, dtype=float))
    slope, phase = np.polyfit(slots, times, 1)
    return float(slope), float(phase), float(np.std(times - (phase + slots * slope)))


def _opening_grid(beats, downs, period):
    """Fit the first eight pulse slots, then check subsequent bars without refitting.

    A missing hit or a detected eighth can change the number of peaks without
    changing bar duration. Require a unique grouping and charge extra downbeat
    labels against agreement, even if they fall on real beats.
    """
    from . import tone
    if hasattr(tone.native, "opening_grid"):
        return tone.native.opening_grid(np.ascontiguousarray(beats[:max(32, GRID_BEATS)], dtype=float),
                                        np.ascontiguousarray(downs[:8], dtype=float), period, GRID_BEATS)
    if len(downs) < 5 or abs(beats[0] - downs[0]) > .1 * period:
        return None
    slots = np.arange(8)
    peaks = beats[:GRID_BEATS]
    distance = np.abs((peaks[:, None] - peaks[0]) / period - slots)
    nearest = distance.argmin(axis=0)
    keep = distance[nearest, slots] < .18
    if keep.sum() < 7:
        return None
    p, phase, jitter = _grid_line(slots[keep], peaks[nearest[keep]])
    if phase < 0 or abs(p / period - 1) > .05 or abs(phase - downs[0]) > .06 * p:
        return None
    # A short fit on its own can look good by chance. Check the pulse beyond
    # it and reject competing bar phases with equally many repeated labels.
    follow = (beats[:32] - phase) / p
    if (np.min(abs(follow[:, None] - np.arange(8, 16)), axis=0) < .12).sum() < 6:
        return None
    markers = (downs[1:8] - phase) / p
    result = None
    for width in range(2, 9):
        expected = width * np.arange(1, 5)
        gaps = abs(markers[:, None] - expected)
        if np.any(gaps.min(axis=0) > .15):
            continue
        if result is not None:
            return None
        votes = int(gaps[:, -1].argmin()) + 1
        result = p, phase, jitter, float(keep.mean()), width, 4 / votes
    return result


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
    mono = np.abs(_analysis_mono(pcm[a:b]))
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


def first_attack(pcm, sr, analysis):
    """Find a sustained rise near beat one. Never discard a pickup or a musical intro."""
    t = analysis.first_downbeat
    if analysis.manual or analysis.pickup_start is not None or t < .005:
        return None
    ms = max(1, round(sr / 1000))
    # Inspect at most the first two seconds of silence plus 120 ms of pre-attack sound.
    if t > 2.12 or t + .04 > len(pcm) / sr:
        return None
    start = max(0, round((t - .120) * sr))
    if start and leading_silence(pcm[:start], sr) < start / sr:
        return None
    block = pcm[start:round((t + .040) * sr)]
    from .zones import _native_pcm
    from . import tone

    center = round(t * sr) - start
    if _native_pcm(block):
        edge = tone.native.attack_edge(block, center, ms)
        if edge is None:
            return None
        offset, silent = edge
        frame = start + offset
    else:
        energy = np.r_[0., np.cumsum(np.mean(block**2, axis=1, dtype=float))]
        db = 10 * np.log10((energy[4*ms:] - energy[:-4*ms]) / (4*ms) + 1e-12)
        floor = max(-65., float(np.median(db[:min(18*ms, center//2)])))
        left, right = max(0, center-25*ms), center+25*ms
        if np.max(db[left:right]) < max(-46., floor+6):
            return None
        # The first rise must persist for nine ms. A pick tick alone is not an entrance.
        high = db >= floor + 2
        low_count = np.r_[0, np.cumsum(~high)]
        steady = low_count[9*ms:] == low_count[:-9*ms]
        candidates = np.flatnonzero((db[left:right] > floor+3) & steady[left:right])
        if not len(candidates) or candidates[0] == 0:
            return None
        frame = start + left + int(candidates[0]) + 2*ms
        silent = floor <= -55
    if silent:
        # A silent bed crosses an RMS threshold before the actual attack.
        exact = snap_onset(pcm, sr, frame / sr, radius=.005)
        if exact is not None:
            frame = round(exact * sr)
    return frame / sr if frame > 3*ms else None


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
    if detection is None:
        return review_first(pcm, sr, analyze(pcm, sr, detect(pcm, sr)))
    beats, downs, prob = detection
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
    # Bar phase: later downbeats should land a whole number of bars after t0.
    agreement, alt = 1.0, None
    later = downs[1:5]
    if bpb and len(later):
        slots = np.round((later - t0) / period).astype(int) % bpb
        agreement = float(np.mean(slots == 0))

    uncertain = activation * regularity * agreement < LOW_CONFIDENCE
    # The tempo editor caps the pulse at 320 BPM. Test half-time only
    # when the primary detector exceeded that range, never by default.
    doubled = period < 60 / 320
    pulse = period * 2 if doubled else period
    opening = _opening_grid(beats[start:], downs, pulse) if uncertain else None
    if opening is not None:
        p, phase, error, support, width, votes = opening
        local = max(0., 1 - error / .02) * support
        if local * votes > regularity * agreement:
            period, t0, regularity, bpb, agreement = p, phase, local, width, votes
        elif doubled and local > 0 and p >= 60 / 320 and abs(phase - t0) < .05 * p:
            # A division change need not displace the more precise original anchor.
            period, bpb, agreement = p, width, votes
            regularity = min(regularity, local)
        counts = np.rint(np.diff(downs[:9]) / period).astype(int).tolist()
    if counts and np.mean(np.array(counts) == bpb) < 0.7:
        notes.append("bar length varies between downbeats")
    if agreement < 0.5:
        alt = t0 + int(np.bincount(slots).argmax()) * period
        notes.append(f"later downbeats disagree with the first one; candidate {alt:.3f} s")

    snapped = snap_onset(pcm, sr, t0)
    if uncertain and start == 0 and snapped is None and 0 < t0 < 2 and t0 + .08 < len(pcm) / sr:
        # Don't put the marker in leading silence when both predictions
        # coincide with a fade-in. Never move it across a pickup.
        entrance = leading_silence(pcm[:round((t0 + .08) * sr)], sr)
        if (.010 < entrance - t0 < .075 and abs(entrance - downs[0]) < .010
                and abs(entrance - beats[0]) < .010):
            t0 = float(entrance)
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


@lru_cache(maxsize=1)
def _review_model(path, device):
    from beat_this.inference import Audio2Frames

    return Audio2Frames(checkpoint_path=str(path), device=device, float16=False)


def _review_detection(pcm, sr, path):
    import torch

    # Match the warmed detector's device. Serialize access to the rotary caches.
    with _warm_lock, torch.inference_mode():
        device = "mps" if _mps is not None else "cpu"
        model = _review_model(path, device)
        beat, down = (y.cpu() for y in model(_analysis_mono(pcm), sr))
        if not torch.isfinite(beat).all() or not torch.isfinite(down).all():
            raise ValueError("Invalid secondary beat predictions")
        return _postprocess(beat, down)


def review_first(pcm, sr, primary: Analysis) -> Analysis:
    """Check an uncertain opening without replacing the song's beat and tempo maps."""
    if primary.reviewed or primary.manual or primary.confidence >= LOW_CONFIDENCE:
        return primary
    try:
        path = assets.path(assets.REVIEW)
        if not path.is_file() or path.stat().st_size != assets.FILES[assets.REVIEW][0]:
            return primary
        # Include the complete opening fit and audio beyond it, even after a long intro.
        seconds = max(60., primary.first_downbeat + (GRID_BEATS + 8) * primary.period)
        intro = pcm[:round(seconds * sr)]
        other = analyze(intro, sr, _review_detection(intro, sr, path))
    except RhythmError:
        return replace(primary, reviewed=True)
    except Exception:
        _log.warning("Secondary rhythm check unavailable, keeping first grid", exc_info=True)
        return primary
    return _compare_openings(primary, other)


def _compare_openings(primary, other):
    result = replace(primary, reviewed=True, notes=primary.notes.copy())
    if other.confidence < LOW_CONFIDENCE or other.first_downbeat < 0:
        return result
    distance = abs(other.first_downbeat - primary.first_downbeat)
    if distance > min(.070, primary.period / 4):
        # A pickup or a whole extra bar can look more regular than the real entrance.
        if primary.alt_downbeat is None:
            result.alt_downbeat = other.first_downbeat
            result.notes.append(f"second detector suggests another first beat at {other.first_downbeat:.3f} s")
    elif abs(other.bpm / primary.bpm - 1) > .01 or primary.beats_per_bar != other.beats_per_bar:
        result.notes.append("first beat agrees, check tempo and meter")
    else:
        result.notes.append("second detector confirms the first beat")
    return result


# Krumhansl-Kessler key profiles: how strongly each scale degree belongs to a major or a minor key.
MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
NOTES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")


def detect_key(pcm: np.ndarray, sr: int) -> tuple[int, bool, float]:
    """(tonic pitch class, minor, confidence 0..1) from chroma matched against 24 rotated key profiles."""
    import soxr

    rate = 11025
    x = soxr.resample(_analysis_mono(pcm), sr, rate).astype(np.float32, copy=False)
    n, hop = 8192, 4096
    if len(x) < n:
        return 0, False, 0.0
    from . import tone

    if hasattr(tone.native, "detect_key"):
        return tone.native.detect_key(np.ascontiguousarray(x), MAJOR, MINOR)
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
