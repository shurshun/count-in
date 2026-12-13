"""Bounded, disposable cache for pitch-preserving playback audio, before the click mix."""

import hashlib
import logging
import os
from tempfile import NamedTemporaryFile

import numpy as np

from . import stemcache

LIMIT = 3 * 1024**3
log = logging.getLogger(__name__)


def entry(source_key, settings, cached, memo, check_cancel):
    # Cloud and local separations of the same file can have different audio.
    identity, digest = memo.get("stem_digest", (None, ""))
    if cached is not None and isinstance(cached[1], stemcache.CachedParts):
        digest = cached[1].generation
    elif cached is not None and identity is not cached:
        sha = hashlib.sha256()
        for name, audio in sorted(cached[1].items()):
            sha.update(name.encode())
            raw = memoryview(np.ascontiguousarray(audio)).cast("B")
            for start in range(0, len(raw), 4 * 1024**2):
                check_cancel()
                sha.update(raw[start:start + 4 * 1024**2])
        digest = sha.hexdigest()
        memo["stem_digest"] = cached, digest
    token = hashlib.sha256(repr((settings, digest if cached else "")).encode()).hexdigest()
    return stemcache.folder().with_name("playback-v1") / f"{source_key}-{token}.npy"


def read(path, names, channels, length):
    try:
        pcm = np.load(path, mmap_mode="r", allow_pickle=False)
        if pcm.dtype != np.float32 or pcm.shape != (len(names) + 1, length, channels):
            return None
        try:
            os.utime(path)
        except OSError:
            pass
        return pcm[0], dict(zip(names, pcm[1:]))
    except (OSError, EOFError, ValueError):
        return None


def write(path, song, parts, check_cancel):
    if song.nbytes * (len(parts) + 1) > LIMIT:
        return
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            np.lib.format.write_array_header_2_0(
                stream, {"descr": np.dtype(np.float32).str, "fortran_order": False,
                         "shape": (len(parts) + 1, *song.shape)})
            for audio in (song, *parts.values()):
                for start in range(0, len(song), 262144):
                    check_cancel()
                    end = start + 262144
                    slab = np.ascontiguousarray(audio[start:end], dtype=np.float32)
                    stream.write(memoryview(slab).cast("B"))
        check_cancel()
        os.replace(temporary, path)
        temporary = None
        files = []
        for other in path.parent.glob("*.npy"):
            try:
                info = other.stat()
                files.append((info.st_mtime_ns, info.st_size, other))
            except OSError:
                continue
        remaining = sum(size for _, size, _ in files)
        for _, size, other in sorted(files):
            if remaining <= LIMIT:
                break
            if other != path:
                try:
                    other.unlink()
                    remaining -= size
                except OSError:
                    pass
    except OSError:
        log.debug("Playback cache could not be written", exc_info=True)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def inspect_cache(kind, clear=False):
    from . import songs

    folder, pattern = {"analysis": (songs._analysis_path("unused").parent, "*.json"),
                       "playback": (stemcache.folder().with_name("playback-v1"), "*.npy")}[kind]
    total = 0
    for path in folder.glob(pattern):
        try:
            if clear:
                path.unlink()
            else:
                total += path.stat().st_size
        except OSError:
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
    return total
