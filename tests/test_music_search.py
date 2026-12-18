import time
from threading import Event

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from countin import music
from countin.core import cloud
from countin.jobs import Job
from countin.music_dialog import MusicDialog, quality_text


@pytest.fixture
def dialog():
    app = QApplication.instance() or QApplication([])
    window = MusicDialog(None, "", Job)
    window.show()
    app.processEvents()
    yield window
    window.reject()
    window.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)


def until(predicate):
    deadline = time.monotonic() + 4
    while not predicate():
        assert time.monotonic() < deadline
        QTest.qWait(15)


def song(index):
    return dict(id=index, title="Song", artist="Test", year="2020", album=f"Album {index}", duration_ms=128000)


@pytest.mark.parametrize("step", range(4))
@pytest.mark.parametrize("exit_via", ["escape", "icon", "footer"])
def test_exit_at_every_step(dialog, step, exit_via):
    dialog.artist = {"id": 1, "name": "Artist"}
    if step:
        if step >= 2:
            dialog.rows[1] = [dict(song(2), has_sources=True, formats=["FLAC"])]
        dialog.show_step(1)
    if step >= 2:
        dialog.results.setCurrentRow(0)
        dialog.advance()
    if step == 3:
        dialog.show_step(3)
    QApplication.processEvents()
    assert dialog.step == step and dialog.close_button.isVisible() and dialog.close_button.isEnabled()
    assert dialog.previous.isVisible() == (step > 0)
    assert dialog.cancel.isVisible() and dialog.cancel.isEnabled()
    assert dialog.cancel.text() in ("Close", "Закрыть")
    if step:
        assert dialog.cancel.geometry().right() < dialog.previous.x()
    if step < 2:
        assert dialog.results.currentItem() is None
        dialog.query.setFocus()
    if exit_via == "escape":
        QTest.keyClick(dialog.focusWidget() or dialog, Qt.Key_Escape)
    elif exit_via == "footer":
        QTest.mouseClick(dialog.cancel, Qt.LeftButton)
    else:
        QTest.mouseClick(dialog.close_button, Qt.LeftButton)
    assert not dialog.isVisible() and dialog.result() == QDialog.DialogCode.Rejected
    assert dialog.path is None and not dialog.timer.isActive()


@pytest.mark.parametrize("dark", [False, True])
def test_close_icon_is_centered(dialog, dark):
    dialog.dark = dark
    dialog.apply_style()
    button = dialog.close_button
    assert button.text() == "" and not button.icon().isNull()
    image = button.grab().toImage()
    w, h = image.width(), image.height()
    bg = image.pixelColor(w // 2, h // 4).lightness()
    pixels = [(x, y) for x in range(w // 4, 3 * w // 4)
              for y in range(h // 4, 3 * h // 4)
              if abs(image.pixelColor(x, y).lightness() - bg) > 60]
    assert pixels
    for values, size in zip(zip(*pixels), (w, h)):
        assert abs(min(values) + max(values) + 1 - size) <= 1


@pytest.mark.parametrize("phase", ["search", "probe", "download"])
def test_exit_during_request(dialog, monkeypatch, tmp_path, phase):
    started, release, finished = Event(), Event(), Event()
    calls = []

    def call(method, path, token, *args, **kwargs):
        calls.append((method, path))
        if method == "POST":
            return {"id": "current"}
        if method == "DELETE":
            finished.set()
            return {"status": "cancelling"}
        if path.endswith("/current"):
            return {"status": "ready", "filename": "track.flac"}
        started.set()
        assert release.wait(5)
        if phase == "download":
            return b"audio"
        finished.set()
        return {"results": []} if phase == "search" else {"has_sources": False}

    monkeypatch.setattr(cloud, "_call", call)
    monkeypatch.setattr(music, "imports_dir", lambda: tmp_path)
    dialog.artist = {"id": 1, "name": "Artist"}
    dialog.rows[1] = [dict(song(2), has_sources=True)] if phase == "download" else [song(2)]
    dialog.show_step(1)
    if phase == "search":
        dialog.query.setText("Title")
        dialog.find.click()
    elif phase == "download":
        dialog.results.setCurrentRow(0)
        dialog.best.click()
    try:
        until(started.is_set)
        job = dialog.job or next(iter(dialog.probes.values()))[0]
        if phase != "probe":
            assert not dialog.previous.isVisible() and not dialog.change.isEnabled()
        QTest.mouseClick(dialog.close_button, Qt.LeftButton)
        assert not dialog.isVisible() and job.cancelled.is_set()
        assert not dialog.probes and not dialog.job
    finally:
        release.set()
    until(finished.is_set)
    assert not dialog.isVisible() and dialog.path is None
    assert not list(tmp_path.iterdir())
    if phase == "download":
        assert calls[-1] == ("DELETE", "/v1/music/jobs/current")


def test_search_selection_and_retry(dialog, monkeypatch):
    calls = []

    def call(method, path, token, **kwargs):
        calls.append((method, path))
        assert method == "GET"
        if "/artists?" in path:
            return {"results": [dict(id=7, name="Test", genre="Rock")]}
        if "/artists/7/tracks?" in path:
            return {"results": [song(10), song(20)]}
        if "/10/quality" in path:
            if sum("/10/quality" in url for _, url in calls) <= 2:
                raise cloud._TemporaryCloudError("504")
            return {"has_sources": True, "formats": ["MP3"], "seeders": 25}
        assert "/20/quality" in path
        return {"has_sources": True, "formats": ["FLAC"], "seeders": 41}

    monkeypatch.setattr(cloud, "_call", call)
    dialog.query.setText("Test")
    dialog.find.click()
    until(lambda: dialog.results.count() == 1)
    dialog.results.setCurrentRow(0)
    dialog.next.click()
    assert dialog.step == 1
    dialog.query.setText("Song")
    dialog.find.click()
    until(lambda: dialog.results.count() == 2)
    dialog.results.setCurrentRow(0)
    dialog.next.click()
    until(lambda: dialog.retry.isVisible())
    assert dialog.step == 2 and "504" in dialog.status.text()
    assert not dialog.next.isEnabled()
    dialog.retry.click()
    until(lambda: dialog.next.isEnabled())
    assert "MP3" in dialog.summary.text() and "25" in dialog.summary.text()
    dialog.previous.click()
    until(lambda: dialog.results.item(0).row["id"] == 20)
    assert dialog.results.currentItem().row["id"] == 10
    assert "FLAC" in dialog.row_status(dialog.results.item(0))
    assert dialog.query.text() == "Song"
    assert sum("/artists/" in p for _, p in calls) == 1
    dialog.change.click()
    assert dialog.step == 0 and dialog.query.text() == "Test"
    assert all(m == "GET" and "/jobs" not in p for m, p in calls)


def test_already_checked_tracks_and_old_origin(dialog):
    dialog.artist = {"name": "Artist", "id": 123}
    dialog.rows[1] = [dict(song(2), has_sources=True, formats=["FLAC"])]
    dialog.show_step(1)
    dialog.results.setCurrentRow(0)
    assert quality_text(dialog.results.currentItem().info, True) == "FLAC    Сиды  —"
    assert quality_text({"format": "WAV", "seeders": 0}, False) == "WAV    Seeds  0"
    dialog.advance()
    assert dialog.step == 2 and dialog.next.isEnabled()
    assert "FLAC" in dialog.summary.text()
    assert not dialog.probes


def test_late_result_after_new_query(dialog, monkeypatch):
    monkeypatch.setattr(music, "quality", lambda *args: {"has_sources": False})
    dialog.artist = {"name": "Artist", "id": 123}
    dialog.rows[1] = [song(10)]
    dialog.show_step(1)
    dialog.probe_next()
    stale = next(iter(dialog.probes))
    dialog.query.setText("New song")
    dialog.rows[1] = [song(20)]
    dialog.populate()
    stale.done.emit({"has_sources": True, "seeders": 20, "format": "FLAC"})
    assert not dialog.results.item(0).info
    assert not dialog.next.isEnabled()


def test_retry_after_status_timeout_reuses_import(monkeypatch, tmp_path):
    calls = []

    def call(method, path, token, *args, **kwargs):
        calls.append((method, path))
        if method == "POST":
            return {"id": "same"}
        assert path.startswith("/v1/music/jobs/same")
        if len(calls) <= 5:
            raise cloud._TemporaryCloudError("504")
        if path.endswith("/audio"):
            return b"content"
        return {"status": "ready", "filename": "song.mp3"}

    monkeypatch.setattr(cloud, "_call", call)
    monkeypatch.setattr(music, "imports_dir", lambda: tmp_path)
    job, resume = Job(None), {}
    monkeypatch.setattr(job.cancelled, "wait", lambda seconds: False)
    with pytest.raises(cloud._TemporaryCloudError):
        music.import_track(job, "", song(1), resume)
    assert resume["id"] == "same"
    assert music.import_track(job, "", song(1), resume).read_bytes() == b"content"
    assert sum(method == "POST" for method, _ in calls) == 1
    assert resume == {}


def test_sort_both_directions_unknown_last(dialog):
    dialog.artist = {"name": "Artist", "id": 123}
    dialog.rows[1] = [dict(song(i), has_sources=True, formats=["MP3"], seeders=count)
                      for i, count in enumerate((None, 0, 33, 7))]
    dialog.show_step(1)

    def counts():
        return [dialog.results.item(i).info["seeders"] for i in range(4)]

    assert counts() == [33, 7, 0, None]
    dialog.results.setCurrentRow(0)
    dialog.sort_button.click()
    assert counts() == [0, 7, 33, None]
    assert dialog.results.currentItem().info["seeders"] == 33
    dialog.sort_button.click()
    assert counts() == [33, 7, 0, None]


def test_poll_progress_and_retry(monkeypatch):
    replies = iter([{"status": "searching"}, {"status": "checking"},
                    {"has_sources": True, "formats": ["FLAC"], "seeders": 3}])
    calls, waits, stages = [], [], []
    def call(method, path, token, **kwargs):
        calls.append((method, path))
        return next(replies)
    job = Job(None)
    monkeypatch.setattr(job.cancelled, "wait", lambda seconds: waits.append(seconds))
    job.signals.progress.connect(lambda text, *_: stages.append(text))
    monkeypatch.setattr(cloud, "_call", call)
    result = music.quality(job, "", 101)
    assert result["seeders"] == 3 and waits == [1, 1]
    assert len(set(stages)) == 2
    assert calls == [("GET", "/v1/music/tracks/101/quality?q=progress")] * 3


def test_retry_from_song_row_does_not_repeat_the_catalog(dialog, monkeypatch):
    requests = []
    def call(method, path, token, **kwargs):
        requests.append((method, path))
        if len(requests) == 1:
            raise cloud.CloudError("504")
        return {"has_sources": True, "format": "WAV", "formats": ["WAV"], "seeders": 9}

    monkeypatch.setattr(cloud, "_call", call)
    dialog.artist = {"name": "Artist", "id": 123}
    dialog.rows[1] = [song(8)]
    dialog.show_step(1)
    dialog.results.setCurrentRow(0)
    until(lambda: dialog.results.currentItem().error)
    assert "504" in dialog.status.text()
    dialog.next.click()
    until(lambda: dialog.results.item(0).info is not None)
    assert requests == [("GET", "/v1/music/tracks/8/quality?q=progress")] * 2
    assert dialog.step == 1 and dialog.results.currentItem().info["seeders"] == 9


def test_best_download_on_selected_verified_song(dialog, monkeypatch, tmp_path):
    calls = []

    def call(method, path, token, body=None, **kwargs):
        calls.append((method, path, body))
        if method == "POST":
            return {"id": "quality"}
        if path.endswith("/audio"):
            return b"audio"
        return {"status": "ready", "filename": "track.flac"}

    monkeypatch.setattr(cloud, "_call", call)
    monkeypatch.setattr(music, "imports_dir", lambda: tmp_path)
    dialog.artist = {"name": "Artist", "id": 123}
    dialog.rows[1] = [dict(song(2), has_sources=True, seeders=6, formats=["MP3", "FLAC"]),
                      dict(song(1), has_sources=True, seeders=90, formats=["MP3"])]
    dialog.show_step(1)
    assert not dialog.best.isEnabled()
    dialog.results.setCurrentRow(1)
    assert dialog.best.isEnabled() and not calls
    dialog.best.click()
    until(lambda: dialog.path is not None)
    assert calls[0] == ("POST", "/v1/music/jobs?q=best", {"track_id": 2})
    assert dialog.path.suffix == ".flac"
    assert sum(method == "POST" for method, _, _ in calls) == 1


def test_probe_window_is_bounded_and_keeps_selection_first(dialog, monkeypatch):
    release = Event()
    def check(job, token, track_id):
        assert release.wait(4)
        return dict(has_sources=False)
    monkeypatch.setattr(music, "quality", check)
    dialog.artist = {"name": "Artist", "id": 123}
    dialog.rows[1] = [song(i) for i in range(1, 10)]
    dialog.show_step(1)
    dialog.results.setCurrentRow(2)
    try:
        dialog.probe_next()
        dialog.probe_next()
        ids = [item.row["id"] for _, item in dialog.probes.values()]
        assert ids[0] == 3
        assert len(set(ids)) == len(ids) == 5
    finally:
        release.set()
        until(lambda: not dialog.probes)


def test_parallel_progress_and_buttons(dialog, monkeypatch):
    from countin.gui import style_sheet
    app = QApplication.instance()
    saved = app.styleSheet()
    release = Event()
    started = set()

    def check(job, token, track_id):
        started.add(track_id)
        job.report("Finding sources")
        job.signals.decoded.emit(dict(has_sources=True, format="MP3", seeders=track_id))
        assert release.wait(4)
        return dict(has_sources=True, format="FLAC", seeders=track_id)

    monkeypatch.setattr(music, "quality", check)
    try:
        app.setStyleSheet(style_sheet(app))
        dialog.artist = {"name": "Artist", "id": 123}
        dialog.rows[1] = [song(i) for i in range(1, 4)]
        dialog.show_step(1)
        dialog.results.setCurrentRow(0)
        assert dialog.best.isEnabled()
        until(lambda: len(started) == 3 and all(dialog.results.item(i).partial for i in range(3)))
        assert dialog.next.height() == dialog.previous.height() == dialog.best.height() == 36
        assert dialog.progress.isVisible() and "Finding sources" in dialog.status.text()
        assert dialog.results.currentItem().row["id"] == 1
        assert dialog.results.item(0).partial["seeders"] == 3
        dialog.next.click()
        assert "MP3" in dialog.summary.text() and not dialog.next.isEnabled()
        release.set()
        until(lambda: not dialog.probes)
        assert "FLAC" in dialog.summary.text() and dialog.next.isEnabled()
        assert not dialog.progress.isVisible()
    finally:
        release.set()
        app.setStyleSheet(saved)


def test_early_best_waits_for_verified_result(dialog, monkeypatch, tmp_path):
    calls = []
    def call(method, path, token, body=None, **kwargs):
        calls.append((method, path))
        if "/quality?" in path:
            return {"has_sources": True, "formats": ["FLAC"]}
        if method == "POST":
            assert body == {"track_id": 88}
            return {"id": "chosen"}
        if path.endswith("/audio"):
            return b"audio"
        return {"status": "ready", "filename": "track.flac"}
    monkeypatch.setattr(cloud, "_call", call)
    monkeypatch.setattr(music, "imports_dir", lambda: tmp_path)
    dialog.artist = {"name": "Artist", "id": 123}
    dialog.rows[1] = [song(88)]
    dialog.show_step(1)
    dialog.results.setCurrentRow(0)
    dialog.best.click()
    until(lambda: dialog.path is not None)
    assert calls[:2] == [("GET", "/v1/music/tracks/88/quality?q=progress"),
                         ("POST", "/v1/music/jobs?q=best")]


def test_no_download_without_a_match(monkeypatch):
    def call(method, path, token, **kwargs):
        assert method == "GET"
        return {"has_sources": False}
    monkeypatch.setattr(cloud, "_call", call)
    with pytest.raises(cloud.CloudError):
        music.import_track(Job(None), "", song(5), best=True)
