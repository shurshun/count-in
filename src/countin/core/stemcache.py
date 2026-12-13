"""Whole-song stems kept on disk, so a song opened again skips the separation.

Each song gets a folder named after a hash of its file and the separation settings, with one 16-bit FLAC per
stem (about 200 MB for a six-minute song; 16 bits keep the stems' noise near -96 dB). The oldest songs go when
the cache passes LIMIT.
"""

import hashlib
import os
import shutil
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

LIMIT = 3 * 1024**3  # bytes


def folder() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "Count-In" / "stems"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Count-In" / "cache" / "stems"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "count-in" / "stems"


def key(song: Path, overlap: int | None = None) -> str:
    """The song file's content and the separation settings: a re-encoded or edited file gets new stems.
    overlap defaults to the local one; cloud stems pass theirs."""
    from . import stems

    h = hashlib.sha256(f"{stems.MODEL}/{overlap or stems.OVERLAP}".encode())
    with open(song, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()[:32]


def source_keys(song: Path, check_cancel) -> tuple[str, dict[int | None, str]]:
    """Hash the source and the known separation settings in one read, preserving existing cache keys."""
    from . import cloud, stems

    digest = hashlib.sha256()
    stem_digests = {n: hashlib.sha256(f"{stems.MODEL}/{n}".encode()) for n in {*cloud.OVERLAPS, stems.OVERLAP}}
    with song.open("rb") as f:
        while chunk := f.read(1 << 20):
            check_cancel()
            digest.update(chunk)
            for h in stem_digests.values():
                h.update(chunk)
    keys = {n: h.hexdigest()[:32] for n, h in stem_digests.items()}
    return digest.hexdigest()[:32], {**keys, None: keys[stems.OVERLAP]}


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
    parts.generation = hashlib.sha256(repr((k, names, before)).encode()).hexdigest()
    return parts


def save(k: str, stems: dict[str, np.ndarray], sr: int, *, flacs: dict[str, bytes] | None = None,
         check_cancel=None) -> None:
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
                sf.write(path, np.clip(y, -1.0, 1.0), sr, subtype="PCM_16")
        shutil.rmtree(d, ignore_errors=True)
        part.rename(d)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    prune()


def prune(limit: int = LIMIT) -> None:
    """Drops the least recently used songs until the cache fits in limit bytes."""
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


def size() -> tuple[int, int]:
    """(bytes, songs) the cache holds."""
    root = folder()
    if not root.is_dir():
        return 0, 0
    songs = [e for e in root.iterdir() if e.is_dir()]
    return sum(f.stat().st_size for e in songs for f in e.iterdir()), sum(not e.name.startswith("lead-") for e in songs)


def clear() -> None:
    shutil.rmtree(folder(), ignore_errors=True)
