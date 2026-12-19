"""Small, cancellable analyses in source time. No audio device or GUI access."""
import numpy as np

STEP = .20
NOTES = ("C", "C♯", "D", "E♭", "E", "F", "F♯", "G", "A♭", "A", "B♭", "B")


def spectra(samples, sr, centres, seconds):
    size = max(32, round(seconds * sr))
    indices = centres[:, None] + np.arange(size) - size // 2
    clipped = np.clip(indices, 0, len(samples) - 1)
    frames = samples[clipped, 0]
    if samples.shape[1] > 1:
        frames += samples[clipped, 1]
        frames *= .5
    frames[(indices < 0) | (indices >= len(samples))] = 0
    frames *= np.hanning(size).astype(np.float32)
    return np.abs(np.fft.rfft(frames, axis=1)) / size, np.fft.rfftfreq(size, 1 / sr)


def bands(job, samples, sr):
    """Precompute one RGB colour per 40 ms, with low, mid and high energy mixed in linear weights."""
    hop = max(1, round(.04 * sr))
    result = []
    for start in range(0, len(samples), hop * 32):
        job.check_cancel()
        freq, hz = spectra(samples, sr, np.arange(start, min(len(samples), start + hop * 32), hop), .04)
        energies = np.stack([np.linalg.norm(freq[:, (hz >= lo) & (hz < hi)], axis=1)
                             for lo, hi in ((30, 220), (220, 2400), (2400, 16000))], axis=1)
        energies *= [1., 1.25, 2.]
        weights = energies / np.maximum(energies.sum(axis=1, keepdims=True), 1e-9)
        result.append(weights @ np.array([[137, 142, 251], [77, 216, 198], [255, 183, 103]]))
    return np.vstack(result).astype(np.uint8)


def _chord_labels_numpy(job, samples, sr, hop):
    templates = np.zeros((24, 12))
    for i in range(24):
        templates[i, [i % 12, (i + (4 if i < 12 else 3)) % 12, (i + 7) % 12]] = [1., .87, .9]
    labels = []
    for start in range(0, len(samples), hop * 12):
        job.check_cancel()
        centres = np.arange(start, min(len(samples), start + hop * 12), hop) + hop // 2
        spec, hz = spectra(samples, sr, centres, .36)
        valid = (hz >= 75) & (hz <= 1600)
        notes = np.rint(69 + 12 * np.log2(hz[valid] / 440)).astype(int) % 12
        # Broadband energy (drums, distortion) obscures sustained pitches. Only local
        # peaks contribute. Remove the common floor before testing the third.
        mag = spec[:, valid]
        peaks = (mag > np.roll(mag, 1, axis=1)) & (mag >= np.roll(mag, -1, axis=1))
        power = np.where(peaks, mag ** 2, 0)
        chroma = np.sqrt(np.stack([power[:, notes == k].sum(axis=1) for k in range(12)], axis=1))
        chroma = np.maximum(0, chroma - np.median(chroma, axis=1, keepdims=True))
        scores = chroma @ templates.T
        for row, energy in zip(scores, chroma):
            choice = int(row.argmax())
            root = choice % 12
            mass = energy.sum()
            third = energy[(root + (3 if choice >= 12 else 4)) % 12]
            fifth = energy[(root + 7) % 12]
            runner = np.partition(row, -2)[-2]
            if mass < .0008 or row[choice] < .50 * mass or energy[root] < .11 * mass:
                choice = None
            elif third < .10 * mass or row[choice] - runner < .022 * mass:
                choice = 24 + root if fifth > .12 * mass and energy[root] + fifth > .49 * mass else None
            labels.append(choice)
    # Ignore a single contradictory frame between two matching chords.
    smoothed = labels.copy()
    for i in range(1, len(labels) - 1):
        if labels[i - 1] == labels[i + 1]:
            smoothed[i] = labels[i - 1]
    for i in range(1, len(smoothed) - 1):
        if smoothed[i - 1] != smoothed[i] != smoothed[i + 1]:
            smoothed[i] = None
    return smoothed


def chords(job, samples, sr):
    """Compare pitch-class energy with major/minor templates. Reject silence and ambiguous frames."""
    from . import tone

    hop = round(STEP * sr)
    if hasattr(tone.native, "chord_labels") and samples.dtype == np.float32 and 1000 <= sr <= 384000:
        smoothed = tone.native.chord_labels(samples, sr, hop, job.check_cancel)
    else:
        smoothed = _chord_labels_numpy(job, samples, sr, hop)
    return [(i * STEP, key) for i, key in enumerate(smoothed) if not i or key != smoothed[i - 1]]


def guitar_floor(job, guitar, sr):
    """Repeated low fundamentals in the isolated guitar. This cannot identify open strings uniquely."""
    centres = np.linspace(0, len(guitar) - 1, min(200, int(len(guitar) / sr * 4)), dtype=int)
    counts = np.zeros(41, dtype=int)
    for start in range(0, len(centres), 10):
        job.check_cancel()
        spec, hz = spectra(guitar, sr, centres[start:start + 10], .36)
        lo, hi = np.searchsorted(hz, [54, 86])
        if hi >= len(hz) // 2 or lo >= hi:
            return None
        for row in spec:
            k = lo + row[lo:hi].argmax()
            if (row[k] < max(.00035, row.max() * .23) or row[k] <= max(row[k-1], row[k+1])
                    or row[2*k-1:2*k+2].max() < row[k] * .07):
                continue
            a, b, c = row[k-1:k+2]
            f = (k + .5 * (a - c) / (a - 2*b + c)) * hz[1]
            midi = round(69 + 12 * np.log2(f / 440))
            if 33 <= midi <= 40:
                counts[midi] += 1
    return next((i for i, n in enumerate(counts) if n >= max(4, .12 * counts.sum())), None)


def stem_peaks(job, stems):
    result = {}
    for name, data in stems.items():
        job.check_cancel()
        # Bound memory even for long tracks. One envelope per stem, reused at every window size.
        step = max(1, len(data) // 4096)
        peaks = np.maximum(np.maximum.reduceat(data, np.arange(0, len(data), step), axis=0).max(axis=1),
                           -np.minimum.reduceat(data, np.arange(0, len(data), step), axis=0).min(axis=1))
        result[name] = peaks / max(float(peaks.max()), 1e-6)
    return result


def _decode(kind, value, frames, sr):
    if kind == "colour":
        hop = max(1, round(.04 * sr))
        colours = np.frombuffer(bytes.fromhex(value), dtype=np.uint8)
        return colours.reshape((frames + hop - 1) // hop, 3)
    if kind == "tuning":
        if value is None or type(value) is int and 33 <= value <= 40:
            return value
    elif isinstance(value, list):
        labels = [(float(t), key) for t, key in value]
        if (all(0 <= t <= frames / sr and (k is None or type(k) is int and 0 <= k < 36) for t, k in labels)
                and all(a[0] < b[0] for a, b in zip(labels, labels[1:]))):
            return labels
    raise ValueError("invalid practice data")


def analyze(job, kind, source, sr, key=None):
    if kind == "stems":
        key = getattr(source, "generation", None)
    from . import songs
    import hashlib
    import json

    if key:
        token = hashlib.sha256(repr((key, sr, len(source))).encode()).hexdigest()
        path = songs._analysis_path(f"practice-v1-{kind}-{token}")
        job.check_cancel()
        try:
            data = json.loads(path.read_text("utf-8"))
            if kind == "stems":
                if not isinstance(data, dict) or data.keys() != source.keys():
                    raise ValueError
                result = {}
                for name, audio in source.items():
                    peaks = np.frombuffer(bytes.fromhex(data[name]), dtype="<f4")
                    n = len(audio)
                    if len(peaks) != len(range(0, n, max(1, n // 4096))) or not np.isfinite(peaks).all():
                        raise ValueError
                    result[name] = peaks
                return kind, result
            return kind, _decode(kind, data, len(source), sr)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            pass
    if kind == "stems":
        result = stem_peaks(job, source)
    else:
        result = {"colour": bands, "chords": chords, "tuning": guitar_floor}[kind](job, source, sr)
    if key:
        job.check_cancel()
        try:
            data = result.tobytes().hex() if kind == "colour" else result
            if kind == "stems":
                data = {name: peaks.astype("<f4", copy=False).tobytes().hex() for name, peaks in result.items()}
            songs._write(path, data)
        except OSError:
            pass  # Caching is optional on read-only or full volumes.
    return kind, result


def chord_label(key, semis=0):
    return "—" if key is None else NOTES[(key + semis) % 12] + ("5" if key >= 24 else "m" if key >= 12 else "")


def tuning_label(midi, semis=0):
    if midi is None:
        return "—"
    note = NOTES[(midi + semis) % 12]
    return f"≈ {note} Std" if midi >= 39 else f"≈ {note} Drop / Std"
