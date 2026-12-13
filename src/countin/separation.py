import logging
import numpy as np
import threading
from PySide6.QtCore import QSettings
from contextlib import nullcontext
from .core import assets
from .i18n import _
from .jobs import Cancelled, Job
from .session import Track

log = logging.getLogger("countin")


PARTS = (
    ("guitar", "Гитара", "guitar", "Убрать гитару"),
    ("vocals", "Вокал", "mic", "Убрать вокал"),
    ("bass", "Бас", "bass", "Убрать бас"),
    ("drums", "Барабаны", "drums", "Убрать барабаны"),
    ("piano", "Пианино", "piano", "Убрать пианино"),
)


def pref_bool(key: str, default: bool) -> bool:
    return QSettings().value(key, default) in (True, "true", "1", 1)


def _stems(job: Job, pcm, sr, label: str, urgent: bool = False) -> dict[str, np.ndarray]:
    """Separate locally in the worker process. Urgent preview excerpts go ahead of whole songs."""
    from .core import worker

    if assets.missing("separator") and not job.ask("models"):
        raise RuntimeError(_("Для локального разделения нужны модели."))
    try:
        with job.local_work(label) if job.stage is None else nullcontext():
            job.report(label)
            return worker.separator().separate(pcm, sr, lambda d, n: job.report(label, d, n),
                                               only=tuple(p[0] for p in PARTS), urgent=urgent,
                                               cancelled=job.cancelled.is_set)
    except worker.Cancelled:
        raise Cancelled


def _covers(cached, i0: int, i1: int) -> bool:
    """cached is (first sample, {stem: array}) and holds samples i0..i1."""
    return bool(cached) and cached[0] <= i0 and cached[0] + len(cached[1]["guitar"]) >= i1


def separate_job(job: Job, t: Track, pcm: np.ndarray, sr: int, cache_only=False):
    """Separates the whole song in the background right after it opens, or takes the stems from the disk cache
    when the song was separated before. Returns (track, (0, stems), from the cache)."""
    from .core import stemcache

    names = tuple(p[0] for p in PARTS)
    job.report(_("Разделение на дорожки"))
    try:
        k = t.stem_cache_key or stemcache.key(t.path)
        with job.local_work(_("Чтение дорожек из кэша")):
            st = stemcache.load(k, names, len(pcm), parallel=job.work is None)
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
    st = _stems(job, pcm, sr, _("Разделение на дорожки"))
    if k is not None:
        def keep():
            try:
                with job.local_work(_("Сохранение дорожек в кэш")):
                    stemcache.save(k, st, sr, check_cancel=job.check_cancel)
            except Cancelled:
                return
            except Exception:
                log.exception("stem cache not written")

        if job.work is None:
            threading.Thread(target=keep, name="stem-cache", daemon=True).start()
        else:
            keep()
    return t, (0, st), False
