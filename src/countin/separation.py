import logging
import numpy as np
import threading
import time
from PySide6.QtCore import QSettings
from contextlib import nullcontext
from pathlib import Path
from .core import assets, io, stemcache, stems
from .i18n import _
from .jobs import Cancelled, Job
from .session import Track

log = logging.getLogger("countin")


CLOUD_KEY = "cloud/enabled"


CLOUD_OVERLAP = "cloud/overlap"


PARTS = (
    ("guitar", "Гитара", "guitar", "Убрать гитару"),
    ("vocals", "Вокал", "mic", "Убрать вокал"),
    ("bass", "Бас", "bass", "Убрать бас"),
    ("drums", "Барабаны", "drums", "Убрать барабаны"),
    ("piano", "Пианино", "piano", "Убрать пианино"),
)
PART_NAMES = frozenset(name for name, *_ in PARTS)


def backing_mix(pcm, stems, levels, pans=None):
    """Silence the unclassified remainder too when every instrument is muted."""
    from .core.stems import attenuate
    if PART_NAMES <= levels.keys() and all(levels[k] == -np.inf for k in PART_NAMES):
        return np.zeros_like(pcm)
    return attenuate(pcm, stems, levels, pans)


def pref_bool(key: str, default: bool) -> bool:
    return QSettings().value(key, default) in (True, "true", "1", 1)


def cloud_key() -> bool:
    from .core import cloud

    return bool(cloud.known_key())


def cloud_on() -> bool:
    """Cloud separation is switched on and a key is stored."""
    from .core import cloud

    if not pref_bool(CLOUD_KEY, False):
        return False
    if threading.current_thread() is threading.main_thread():
        # While the initial read is pending, defer the choice to the separation worker.
        return cloud.key_pending() or bool(cloud.known_key())
    return bool(cloud.key())


def cloud_overlap() -> int:
    from .core import cloud

    try:
        v = int(QSettings().value(CLOUD_OVERLAP, 0))
    except (TypeError, ValueError):
        v = 8
    return v if v in (0, *cloud.OVERLAPS) else 8


def _local_key(path, keys, precision):
    base = (keys or {}).get(stems.OVERLAP) or stemcache.key(path, stems.OVERLAP)
    return stemcache.local_key(base, precision)


def _stems(job: Job, pcm, sr, label: str, urgent: bool = False, song: Path | None = None, *,
           stem_keys=None, info=None, cache_flac=None, precision=None) -> tuple[dict[str, np.ndarray], int | None, bool]:
    """Stems from the separation process (core/worker.py), so the interface and the audio keep running. An
    urgent request, a preview excerpt, goes ahead of the whole-song separation. A whole song (song given) goes
    to the cloud when that is on; local fallback follows the user preference."""
    from .core import worker

    precision = precision or stemcache.PRECISION
    if song is not None and cloud_on():
        from .core import cloud

        try:
            began = time.monotonic()
            try:
                tags = (info or io.probe(song)).tags
            except (OSError, RuntimeError):
                tags = {}
            title = tags.get("title", "").strip()
            artist = tags.get("artist", "").strip()
            track_title = " — ".join(filter(None, (artist, title))) if title else song.name
            quality = cloud_overlap()
            local_key = (stem_keys or {}).get(2) or stemcache.key(song, 2)
            overlap = quality or 8
            key = (stem_keys or {}).get(overlap) or stemcache.key(song, overlap)
            st, overlap = cloud.separate_song(
                song, local_key, key, pcm, sr, quality, job.report, job.cancelled.is_set,
                cache_flac, track_title=track_title, local_work=job.local_work if job.stage is None else None)
            worker.separator().last = (time.monotonic() - began, _("в облаке"))
            return st, overlap, False
        except cloud.Cancelled:
            raise Cancelled
        except cloud.CloudError as e:
            log.warning("cloud separation failed, checking local cache")
            label = _("Облако недоступно, разделяю на этом компьютере")
            try:
                with job.local_work(label) if job.stage is None else nullcontext():
                    local_key = _local_key(song, stem_keys, precision)
                    local = stemcache.load(local_key, tuple(p[0] for p in PARTS), len(pcm), parallel=job.work is None)
            except (OSError, RuntimeError):
                log.warning("local stem cache unreadable", exc_info=True)
                local = None
            if local is not None:
                return local, None, True
            policy = QSettings().value("cloud/fallback", "ask")
            if policy != "local" and (policy != "ask" or not job.ask("fallback", str(e))):
                raise
    if assets.missing("separator") and not job.ask("models"):
        raise RuntimeError(_("Для локального разделения нужны модели."))
    job.report(label)
    try:
        with job.local_work(label) if job.stage is None else nullcontext():
            st = worker.separator().separate(pcm, sr, lambda d, n: job.report(label, d, n),
                                            only=tuple(p[0] for p in PARTS), urgent=urgent, precision=precision,
                                            cancelled=job.cancelled.is_set)
        return st, None, False
    except worker.Cancelled:
        raise Cancelled


def _covers(cached, i0: int, i1: int) -> bool:
    """cached is (first sample, {stem: array}) and holds samples i0..i1."""
    return bool(cached) and cached[0] <= i0 and cached[0] + len(cached[1]["guitar"]) >= i1


def prepare_library(job, paths):
    """Prepare only local stems. Never open a song in the editor or consult cloud credentials."""
    from .export import source_revision

    names = tuple(name for name, *_ in PARTS)
    verified, failed = set(), []
    created = 0

    def readable(key, pcm, sr):
        import soundfile as sf
        try:
            parts = stemcache.load(key, names, len(pcm), parallel=False)
            return parts is not None and all(
                parts[name].shape == pcm.shape and sf.info(stemcache.folder() / key / (name + ".flac")).samplerate == sr
                for name in names)
        except (OSError, RuntimeError, ValueError):
            return False

    def prepare(path, label):
        revision = source_revision(path)
        precision = stemcache.PRECISION
        key = _local_key(path, stemcache.source_keys(path, job.check_cancel)[1], precision)
        if key in verified:
            return False
        with job.local_work(label):
            pcm, info = io.decode(path, check_cancel=job.check_cancel, stereo_mix=True)
            cached = readable(key, pcm, info.sr)
        job.check_cancel()
        if not cached:
            parts, _, _ = _stems(job, pcm, info.sr, label, precision=precision)
            job.check_cancel()
            if source_revision(path) != revision:
                raise RuntimeError("source changed during separation")
            with job.local_work(label):
                stemcache.save(key, parts, info.sr, check_cancel=job.check_cancel)
                del parts
                if not readable(key, pcm, info.sr):
                    raise RuntimeError("stem cache verification failed")
        verified.add(key)
        return not cached

    for n, path in enumerate(paths, 1):
        label = f"{n}/{len(paths)} · {path.stem}"
        job.report(label)
        try:
            created += prepare(path, label)
        except Cancelled:
            raise
        except Exception:
            job.check_cancel()
            log.exception("library separation failed on item %d", n)
            failed.append(path.name)
    # Pruning a later song can evict one of the earlier ones.
    present = sum(all((stemcache.folder() / k / (name + ".flac")).is_file() for name in names) for k in verified)
    log.info("library local stems: %d ready, %d created, %d failed, %d evicted",
             present, created, len(failed), len(verified) - present)
    return present, created, failed, len(verified) - present


def separate_job(job: Job, t: Track, pcm: np.ndarray, sr: int, cache_only=False):
    """Separates the whole song in the background right after it opens, or takes the stems from the disk cache
    when the song was separated before. Returns (track, (0, stems), from the cache)."""

    names = tuple(p[0] for p in PARTS)
    job.report(_("Разделение на дорожки"))
    precision = stemcache.PRECISION

    def cache_key(overlap):
        if overlap is None:
            return _local_key(t.path, t.stem_keys, precision)
        return t.stem_keys.get(overlap) or stemcache.key(t.path, overlap)

    requested_overlap = cloud_overlap() if cloud_on() else None
    try:
        with job.local_work(_("Чтение дорожек из кэша")):
            for quality in ((8, 4, 2) if requested_overlap == 0 else (requested_overlap,)):
                k = cache_key(quality)
                st = stemcache.load(k, names, len(pcm), parallel=job.work is None)
                if st is not None:
                    break
    except Cancelled:
        raise
    except Exception:
        log.exception("stem cache unreadable")
        k, st = None, None
    if st is not None:
        return t, (0, st), True
    job.check_cancel()
    if cache_only:
        return t, None, False
    job.signals.cache_miss.emit(t)
    flacs = {}
    st, actual_overlap, cached = _stems(job, pcm, sr, _("Разделение на дорожки"),
                                       song=t.path, stem_keys=t.stem_keys, info=t.info, cache_flac=flacs,
                                       precision=precision)
    if cached:
        return t, (0, st), True
    if k is not None:
        def keep():
            try:
                key = k if actual_overlap == requested_overlap else cache_key(actual_overlap)
                with job.local_work(_("Сохранение дорожек в кэш")):
                    stemcache.save(key, st, sr, flacs=flacs if actual_overlap is not None else None,
                                   check_cancel=job.check_cancel)
            except Cancelled:
                return
            except Exception:
                log.exception("stem cache not written")

        if job.work is None:
            threading.Thread(target=keep, name="stem-cache", daemon=True).start()
        else:
            keep()
    return t, (0, st), False
