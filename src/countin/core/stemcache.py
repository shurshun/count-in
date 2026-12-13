"""Whole-song stems kept on disk, so a song opened again skips the separation.

Each song gets a folder named after a hash of its file and the separation settings, with one 16-bit FLAC per
stem (about 200 MB for a six-minute song; 16 bits keep the stems' noise near -96 dB). The oldest songs go when
the cache passes LIMIT.
"""

import hashlib
import os
import json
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
            with sf.SoundFile(path, "w", sr, y.shape[1], subtype="PCM_16") as stream:
                for start in range(0, len(y), 262144):
                    if check_cancel:
                        check_cancel()
                    stream.write(np.clip(y[start:start + 262144], -1.0, 1.0))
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
