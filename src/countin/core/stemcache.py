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


def source_keys(song: Path, check_cancel) -> tuple[str, str]:
    """Hash the song and local model cache key in a single read."""
    from . import stems

    song_digest = hashlib.sha256()
    stem_digest = hashlib.sha256(f"{stems.MODEL}/{stems.OVERLAP}".encode())
    with song.open("rb") as file:
        while chunk := file.read(1 << 20):
            check_cancel()
            song_digest.update(chunk)
            stem_digest.update(chunk)
    return song_digest.hexdigest()[:32], stem_digest.hexdigest()[:32]


def load(k: str, names: tuple[str, ...], length: int, *, parallel: bool = True) -> dict[str, np.ndarray] | None:
    """The cached stems, or None when any is missing or does not match the song's length."""
    from concurrent.futures import ThreadPoolExecutor

    d = folder() / k
    files = [d / f"{name}.flac" for name in names]
    if not all(f.is_file() for f in files):
        return None
    def decode(path):
        return sf.read(path, dtype="float32", always_2d=True)[0]

    if parallel:
        with ThreadPoolExecutor(len(files)) as ex:  # the FLAC decoder releases the GIL
            ys = list(ex.map(decode, files))
    else:
        ys = list(map(decode, files))
    if any(len(y) != length for y in ys):
        return None
    os.utime(d)  # recently used: pruned last
    return dict(zip(names, ys))


def save(k: str, stems: dict[str, np.ndarray], sr: int, *, check_cancel=None) -> None:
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
