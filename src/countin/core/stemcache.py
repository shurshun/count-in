"""Whole-song stems kept on disk, so a song opened again skips the separation.

Each song gets a folder named after a hash of its file and the separation settings, with one 16-bit FLAC per
stem (about 200 MB for a six-minute song; 16 bits keep the stems' noise near -96 dB). The oldest songs go when
the cache passes LIMIT.
"""

import hashlib
import os
import json
import shutil
import threading
from functools import wraps
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf

GIB = 1024**3
DEFAULT_GIB = 3
LIMIT = DEFAULT_GIB * GIB
_write_lock = threading.RLock()


def _exclusive(fn):
    # Batch and foreground saves may target the very same .part directory.
    @wraps(fn)
    def locked(*args, **kwargs):
        with _write_lock:
            return fn(*args, **kwargs)
    return locked


def folder() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "Count-In" / "stems"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Count-In" / "cache" / "stems"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "count-in" / "stems"


def _stem_digest(overlap: int):
    from . import assets, stems

    # Explicit overlap IDs are also sent to the shared cache. Keep them platform-independent.
    name = stems.MODEL
    if assets.SEPARATOR_REVISION != assets.LEGACY_SEPARATOR:
        name += "@" + assets.SEPARATOR_REVISION
    return hashlib.sha256(f"{name}/{overlap}".encode())


PRECISION = "fp32"


def local_key(original: str, precision=None) -> str:
    # Quarantine legacy entries which can be local FP16 or shared cloud results.
    if sys.platform == "darwin":
        return hashlib.sha256(f"local-{precision or PRECISION}/{original}".encode()).hexdigest()[:32]
    return original


def key(song: Path, overlap: int | None = None) -> str:
    """The song file's content and the separation settings: a re-encoded or edited file gets new stems.
    overlap defaults to the local one; cloud stems pass theirs."""
    from . import stems

    h = _stem_digest(overlap or stems.OVERLAP)
    with open(song, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    result = h.hexdigest()[:32]
    return local_key(result) if overlap is None else result


def source_keys(song: Path, check_cancel) -> tuple[str, dict[int | None, str]]:
    """Hash the source and the known separation settings in one read, preserving existing cache keys."""
    from . import cloud, stems

    digest = hashlib.sha256()
    stem_digests = {n: _stem_digest(n) for n in {*cloud.OVERLAPS, stems.OVERLAP}}
    with song.open("rb") as f:
        while chunk := f.read(1 << 20):
            check_cancel()
            digest.update(chunk)
            for h in stem_digests.values():
                h.update(chunk)
    keys = {n: h.hexdigest()[:32] for n, h in stem_digests.items()}
    return digest.hexdigest()[:32], {None: local_key(keys[stems.OVERLAP]), **keys}


class DrumReader:
    """Decode one page within the current memory budget, never on the audio thread."""

    def __init__(self, keys, sr, length, check_cancel):
        self.sr, self.length, self.check = sr, length, check_cancel
        self.path = self.revision = self.page = None
        self.failed = False
        self.features = {}
        for key in dict.fromkeys(keys.values()):
            path = folder() / key / "drums.flac"
            if not path.is_file():
                continue
            try:
                info = sf.info(path)
                if info.samplerate == sr and info.frames == length:
                    stat = path.stat()
                    self.revision = [key, stat.st_size, stat.st_mtime_ns]
                    self.path = path
                    # Keep 16-bit stems in their lossless integer representation.
                    # Widen only the requested excerpt, never a whole long song.
                    self.dtype = np.int16 if info.subtype == "PCM_16" else np.float32
                    self.channels = info.channels
                    from . import render
                    self.workers, budget = render._dsp_budget(False, False)
                    limit = min(128 << 20, budget // 3)
                    self.capacity = max(8 * sr, limit // (np.dtype(self.dtype).itemsize * info.channels))
                    # When the whole song won't fit, distant seam checks can
                    # otherwise evict and re-decode several minutes at a time.
                    if length > self.capacity:
                        self.capacity = min(self.capacity, 32 * sr)
                    break
            except (OSError, RuntimeError):
                self.failed = True

    def _read(self, a, b, out):
        self.check()
        samples, sr = sf.read(self.path, start=a, stop=b, out=out, always_2d=True)
        if sr != self.sr or len(samples) != b - a:
            raise ValueError("Drum cache changed")
        self.check()

    def __call__(self, start, end):
        result = self.pcm_page(start, end)
        if result is not None and result[0].dtype == np.int16:
            return np.multiply(result[0], 1 / 32768, dtype=np.float32), self.sr
        return result

    def pcm_page(self, start, end):
        self.check()
        if self.path is None:
            return None
        count = min(round((end - start) * self.sr), 8 * self.sr)
        first = max(0, round(((start + end) * self.sr - count) / 2))
        last = min(first + count, self.length)
        if last <= first:
            return None
        try:
            if self.page is None or first < self.left or last > self.right:
                self.page = None
                self.left = max(0, min(first, self.length - self.capacity))
                self.right = min(self.left + self.capacity, self.length)
                page = np.empty((self.right - self.left, self.channels), self.dtype)
                n = min(4, self.workers, max(1, (self.right - self.left) // (4 * self.sr)))
                edges = np.linspace(self.left, self.right, n + 1, dtype=int).tolist()
                with ThreadPoolExecutor(max_workers=n) as pool:
                    tasks = [pool.submit(self._read, a, b, page[a-self.left:b-self.left])
                             for a, b in zip(edges, edges[1:])]
                    for task in tasks:
                        task.result()
                self.page = page
                self.check()
            samples = self.page[first-self.left:last-self.left]
            return samples, self.sr
        except (OSError, RuntimeError, ValueError):
            self.path = None
            self.failed = True
            return None


def drum_excerpt(keys, sr, length, start, end):
    """Read up to eight seconds of cached drums without starting separation."""
    count = min(round((end - start) * sr), 8 * sr)
    first = max(0, round(((start + end) * sr - count) / 2))
    for key in dict.fromkeys(keys.values()):
        path = folder() / key / "drums.flac"
        try:
            if not path.is_file():
                continue
            with sf.SoundFile(path) as f:
                if f.samplerate != sr or len(f) != length:
                    continue
                f.seek(first)
                return f.read(count, dtype="float32", always_2d=True), sr
        except (OSError, RuntimeError):
            continue
    return None


def pcm_digest(parts, check_cancel=None):
    """Same identity before and after a lossless cache round trip."""
    sha = hashlib.sha256()
    for name, audio in sorted(parts.items()):
        sha.update(name.encode())
        for start in range(0, len(audio), 262144):
            if check_cancel:
                check_cancel()
            # FLAC has no signed zero. Canonicalize it without changing the live mix.
            block = np.add(audio[start:start + 262144], np.float32(0), order="C")
            sha.update(memoryview(block).cast("B"))
    return sha.hexdigest()


class CachedParts(dict):
    """Immutable-by-convention decoded files, with a generation for derived caches."""
    generation: str


def load(k: str, names: tuple[str, ...], length: int, *, parallel: bool = True) -> dict[str, np.ndarray] | None:
    """The cached stems, or None when any is missing or does not match the song's length."""
    from concurrent.futures import ThreadPoolExecutor

    d = folder() / k
    files = [d / f"{name}.flac" for name in names]
    if not all(f.is_file() for f in files):
        return None
    def decode(path):
        return sf.read(path, dtype="float32", always_2d=True)[0]

    def generation():
        return [(s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino) for s in map(Path.stat, files)]

    before = generation()
    cores = os.cpu_count() or 1
    workers = min(len(files), cores if parallel else (2 if cores >= 4 else 1))
    if workers > 1:
        with ThreadPoolExecutor(workers) as ex:  # the FLAC decoder releases the GIL
            ys = list(ex.map(decode, files))
    else:
        ys = list(map(decode, files))
    if any(len(y) != length for y in ys):
        return None
    os.utime(d)  # recently used: pruned last
    if before != generation():
        return None
    parts = CachedParts(zip(names, ys))
    # The file signature invalidates the memo, while identical PCM shares derived audio.
    signature = hashlib.sha256(repr((k, names, before)).encode()).hexdigest()
    manifest = d / "pcm.json"
    try:
        digest = json.loads(manifest.read_text("utf-8"))[signature]
        if not isinstance(digest, str) or len(digest) != 64:
            raise ValueError
        bytes.fromhex(digest)
    except (OSError, ValueError, TypeError, KeyError):
        digest = pcm_digest(parts)
        try:
            from . import songs
            if before == generation():
                songs._write(manifest, {signature: digest})
        except OSError:
            pass
    parts.generation = digest
    return parts


@_exclusive
def save(k: str, stems: dict[str, np.ndarray], sr: int, *, flacs: dict[str, bytes] | None = None,
         check_cancel=None, allow_eviction=True) -> None:
    """Writes the stems into a temporary folder and renames it, so a half-written entry never loads."""
    d = folder() / k
    part = d.with_name(d.name + ".part")
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    try:
        for name, y in stems.items():
            if check_cancel is not None:
                check_cancel()
            path = part / f"{name}.flac"
            if flacs is not None and name in flacs:
                path.write_bytes(flacs[name])
            else:
                with sf.SoundFile(path, "w", sr, y.shape[1], subtype="PCM_16") as stream:
                    for start in range(0, len(y), 262144):
                        if check_cancel:
                            check_cancel()
                        stream.write(np.clip(y[start:start + 262144], -1.0, 1.0))
        if check_cancel:
            check_cancel()
        if not allow_eviction:
            # size() includes the staged folder. Keep every previously downloaded song.
            previous = sum(p.stat().st_size for p in d.glob("*"))
            if size()[0] - previous > LIMIT:
                raise BufferError("stem cache full")
        shutil.rmtree(d, ignore_errors=True)
        part.rename(d)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    prune()


@_exclusive
def prune(limit: int | None = None) -> None:
    """Drops the least recently used songs until the cache fits in limit bytes."""
    if limit is None:
        limit = LIMIT
    root = folder()
    if not root.is_dir():
        return
    entries = [(e.stat().st_mtime, sum(f.stat().st_size for f in e.iterdir()), e)
               for e in root.iterdir() if e.is_dir() and not e.name.endswith(".part")]
    total = sum(size for _t, size, _e in entries)
    for _t, size, e in sorted(entries):
        if total <= limit:
            break
        shutil.rmtree(e, ignore_errors=True)
        total -= size


@_exclusive
def size() -> tuple[int, int]:
    """(bytes, songs) the cache holds."""
    root = folder()
    if not root.is_dir():
        return 0, 0
    songs = [e for e in root.iterdir() if e.is_dir()]
    return sum(f.stat().st_size for e in songs for f in e.iterdir()), sum(not e.name.startswith("lead-") for e in songs)


@_exclusive
def clear() -> None:
    shutil.rmtree(folder(), ignore_errors=True)
