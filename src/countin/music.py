"""Import a confirmed catalog recording through the Count-In API."""
import time
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from . import i18n
from .core import assets, cloud
from .i18n import _

ROOT = "/v1/music"


def get(job, path, token, *, attempts=4, **kwargs):
    for attempt in range(attempts):
        job.check_cancel()
        try:
            return cloud._call("GET", path, token, **kwargs)
        except cloud.CloudError as exc:
            busy = str(exc).startswith("429") and "/quality" in path
            if attempt + 1 == attempts or not (busy or isinstance(exc, cloud._TemporaryCloudError)):
                raise
            job.report(("Сервис занят. Повторяем…" if busy else "Повторяем запрос…")
                       if i18n.language() == "ru" else ("Service busy. Retrying…" if busy else "Retrying request…"))
            if job.cancelled.wait(5 if busy else 2 ** attempt):
                job.check_cancel()


def imports_dir() -> Path:
    return assets.data_dir() / "imports"


def artists(job, token, query):
    return get(job, ROOT + "/artists?" + urlencode({"q": query}), token, attempts=2)["results"]


def tracks(job, token, artist, query):
    return get(job, f"{ROOT}/artists/{artist}/tracks?" + urlencode({"q": query}), token, attempts=2)["results"]


def quality(job, token, track_id):
    path = f"{ROOT}/tracks/{track_id}/quality?q=progress"
    stages = ({"queued": "В очереди", "searching": "Ищем источники", "checking": "Проверяем файлы"}
              if i18n.language() == "ru" else
              {"queued": "Queued", "searching": "Finding sources", "checking": "Checking files"})
    start = time.monotonic()
    # Leave enough time for older servers that check recordings sequentially.
    while time.monotonic() - start < 165:
        # Older origins ignore the option and need up to 40s to return a final result.
        info = get(job, path, token, attempts=2, timeout=50)
        if "has_sources" in info:
            return info
        if info.get("partial", {}).get("has_sources"):
            job.signals.decoded.emit(info["partial"])
        status = stages.get(info.get("status"))
        if not status:
            raise cloud.CloudError("Unexpected recording status")
        elapsed = int(time.monotonic() - start)
        job.report(f"{status} · {elapsed // 60}:{elapsed % 60:02d}")
        # Pick up the first verified file quickly, then back off on slow searches.
        interval = 1 if elapsed < 8 else 2 if elapsed < 24 else 5
        if job.cancelled.wait(interval):
            job.check_cancel()
    raise cloud.CloudError("Recording check timed out")


def import_track(job, token, track, resume=None, best=False):
    # A manual retry after a polling or file transfer timeout must keep the server job.
    if resume is None:
        resume = {}
    if not resume.get("id"):
        if best and not track.get("has_sources"):
            info = quality(job, token, track["id"])
            if not info["has_sources"]:
                raise cloud.CloudError("Подходящего файла нет." if i18n.language() == "ru"
                                       else "No matching file found.")
        job.check_cancel()
        path = ROOT + ("/jobs?q=best" if best else "/jobs")
        resume["id"] = cloud._call("POST", path, token, {"track_id": track["id"]})["id"]
    path = f"{ROOT}/jobs/" + resume["id"]
    finished = False
    try:
        deadline = time.monotonic() + 15 * 60
        while time.monotonic() < deadline:
            info = get(job, path, token)
            status = info["status"]
            if status == "ready":
                break
            if status in ("failed", "cancelled"):
                raise cloud.CloudError(info.get("error") or "Import cancelled")
            label = {"queued": _("В очереди…"), "searching": _("Ищу источники…"),
                     "checking": _("Проверяю запись…"), "downloading": _("Скачиваю аудио…")}
            text = label.get(status, status)
            if info.get("format") and status == "downloading":
                text = f'{text.rstrip("…")} · {info["format"]}'
            job.report(text, int(info.get("progress", 0) * 1000),
                       1000 if status == "downloading" else 0)
            if job.cancelled.wait(2):
                job.report(_("Отменено"))
        else:
            raise cloud.CloudError("Music import timed out")
        job.report(_("Получаю аудио…"))
        raw = get(job, path + "/audio", token, timeout=30,
                  progress=lambda n, total: job.report(_("Получаю аудио…"), n, total))
        job.check_cancel()
        suffix = Path(info["filename"]).suffix.lower()
        if not raw or suffix not in {".flac", ".mp3", ".m4a", ".wav", ".aif", ".aiff", ".ogg"}:
            raise cloud.CloudError("Unsupported audio")
        directory = imports_dir()
        directory.mkdir(parents=True, exist_ok=True)
        name = "".join(char if char.isalnum() or char in " ._-" else "_" for char in track["title"])[:80]
        target = directory / f"{name} - {uuid4().hex[:8]}{suffix}"
        part = target.with_suffix(".part")
        try:
            part.write_bytes(raw)
            job.check_cancel()
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)
        finished = True
        resume.clear()
        return target
    except cloud._TemporaryCloudError:
        # The remote import can still complete after a connection failure.
        job.check_cancel()
        finished = True
        raise
    finally:
        if not finished:
            resume.clear()
            try:
                cloud._call("DELETE", path, token, timeout=5)
            except cloud.CloudError:
                pass
