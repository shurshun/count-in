"""Estimate a centred melodic lead in an already separated guitar stem."""

import hashlib
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import soundfile as sf

from . import stemcache

_locks = [threading.Lock() for _ in range(32)]

def cached_lead(guitar: np.ndarray, sr: int, check_cancel) -> np.ndarray:
    """Reuse the estimate for the same separated samples across sessions."""
    digest = hashlib.sha256(f"lead-v1/{sr}/{guitar.shape}".encode())
    for start in range(0, len(guitar), 262144):
        check_cancel()
        block = guitar[start:start + 262144]
        # Whole-song stems are stored as PCM16. Use the same identity before and after that round trip.
        pcm16 = np.clip(np.rint(block * 32768), -32768, 32767).astype("<i2")
        digest.update(pcm16.tobytes())
    key = digest.hexdigest()
    lock = _locks[int(key[:2], 16) % len(_locks)]
    while not lock.acquire(timeout=.1):
        check_cancel()
    try:
        check_cancel()
        return _read_or_estimate(stemcache.folder() / ("lead-" + key[:32]), guitar, sr, check_cancel)
    finally:
        lock.release()


def _read_or_estimate(directory, guitar, sr, check_cancel):
    dest = directory / "lead.flac"
    try:
        audio, rate = sf.read(dest, dtype="float32", always_2d=True)
        if rate == sr and audio.shape == guitar.shape:
            directory.touch()
            return audio * 4
    except (OSError, RuntimeError):
        pass
    # Calculate against the same PCM16 samples regardless of whether they came from memory or disk.
    source = np.empty_like(guitar)
    for start in range(0, len(guitar), 262144):
        check_cancel()
        block = guitar[start:start + 262144]
        source[start:start + len(block)] = np.clip(np.rint(block * 32768), -32768, 32767) / 32768
    audio = estimate_lead(source, sr, check_cancel)
    temp = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=directory, suffix=".flac", delete=False) as stream:
            temp = Path(stream.name)
        sf.write(temp, audio / 4, sr, subtype="PCM_24")
        check_cancel()
        temp.replace(dest)
        directory.touch()
        stemcache.prune()
    except (OSError, RuntimeError):
        pass  # An unavailable cache must not remove the feature for the current session.
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
    return audio


def estimate_lead(guitar: np.ndarray, sr: int, check_cancel) -> np.ndarray:
    """Return a sample-aligned estimate using bounded, overlapping FFT batches."""
    from . import tone

    if hasattr(tone.native, "lead_estimate") and guitar.dtype == np.float32 and guitar.shape[1] == 2:
        return tone.native.lead_estimate(guitar, sr, check_cancel)
    size = 2048
    hop = size // 4
    window = np.hanning(size).astype(np.float32)
    window_energy = window ** 2
    freqs = np.fft.rfftfreq(size, 1 / sr)
    band = np.clip((freqs - 170) / 250, 0, 1) * np.clip((4800 - freqs) / 2700, 0, 1)
    padded = np.pad(guitar, ((size - hop, size), (0, 0)))
    out = np.zeros_like(padded)
    norm = np.zeros(len(padded), np.float32)
    starts = np.arange(0, len(padded) - size + 1, hop)
    offsets = np.arange(size)
    for batch in range(0, len(starts), 128):
        check_cancel()
        origins = starts[batch:batch + 128]
        frames = padded[origins[:, None] + offsets] * window[None, :, None]
        spec = np.fft.rfft(frames, axis=1)
        mid = np.abs(spec.mean(axis=2)) ** 2
        power = (np.abs(spec) ** 2).mean(axis=2)
        centre = mid / np.maximum(power, 1e-10)
        neighbors = (np.roll(mid, 2, axis=1) + np.roll(mid, -2, axis=1)) / 2
        peaks = np.clip(1 - neighbors / np.maximum(mid, 1e-10), 0, 1)
        mask = band * peaks * np.clip(2 * centre - 1, 0, 1) * .9
        estimated = np.fft.irfft(spec * mask[:, :, None], n=size, axis=1)
        for start, frame in zip(origins, estimated):
            out[start:start + size] += frame * window[:, None]
            norm[start:start + size] += window_energy
    track = slice(size - hop, size - hop + len(guitar))
    return out[track] / np.maximum(norm[track, None], 1e-6)
