"""Pause editing and offline library preparation, with isolated Qt settings and cache."""
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest

from countin import gui, library, separation
from countin.core import songs, stemcache
from countin.jobs import Cancelled, Job
from test_tap_and_selection import mixer_theme, qt_app, wave_window


def wait_worker():
    # Pump Qt while also allowing Python worker threads to acquire the GIL.
    QTest.qWait(1)
    time.sleep(.019)


def test_pause_keyboard_and_grid(wave_window):
    d = gui.ZoneDialog(wave_window, 21.5, 31., 48., 4)
    d.show()
    QTest.qWait(15)
    field = d.bpm.lineEdit()
    assert field.selectedText() == field.text()
    QTest.keyClicks(field, "120")
    QTest.keyClick(field, Qt.Key_Tab)
    assert d.bpm.value() == 120
    assert len(d.preview.marks) == 19
    d.beats.button(8).click()
    assert [t for t, first in d.preview.marks if first] == [21.5, 25.5, 29.5]
    d.half.click()
    assert d.bpm.value() == 60
    d.double.click()
    assert d.bpm.value() == 120
    d.more.activated.emit(d.more.findData(11))
    assert d.meter == 11 and not d.beats.checkedButton()
    d.beats.button(4).click()
    assert d.meter == 4 and d.more.currentIndex() == 0
    QTest.mouseClick(field, Qt.LeftButton)
    QTest.qWait(5)
    assert field.selectedText() == field.text()
    d.taps = [time.monotonic()-2, time.monotonic()-1]
    QTest.keyClick(field, Qt.Key_Space)
    assert d.bpm.value() == pytest.approx(60, abs=.4)
    d.tap.click()
    d.close()
    d.deleteLater()
    QTest.qWait(5)


def test_cache_limit_persisted(qt_app, monkeypatch):
    monkeypatch.setattr(stemcache, "LIMIT", 3*stemcache.GIB)
    QSettings().setValue(gui.CACHE_LIMIT, 8)
    assert gui.configure_stem_cache() == 8
    assert stemcache.LIMIT == 8*stemcache.GIB
    QSettings().setValue(gui.CACHE_LIMIT, -1)
    assert gui.configure_stem_cache() == stemcache.DEFAULT_GIB


def test_library_click_skips_ready_and_resumes(wave_window, tmp_path, monkeypatch):
    monkeypatch.setattr(songs, "imports_dir", lambda: tmp_path)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    path = tmp_path / "source.wav"
    pcm = np.full((44100, 2), .025, dtype=np.float32)
    sf.write(path, pcm, 44100)
    stemcache.save(stemcache.key(path), {k: pcm for k in separation.PART_NAMES}, 44100)
    stop = Job(separation.prepare_library)
    stop.cancelled.set()
    with pytest.raises(Cancelled):
        separation.prepare_library(stop, [path])
    d = library.LibraryDialog(wave_window)
    d.show()
    for _ in range(150):
        if d.prepare.isEnabled():
            break
        wait_worker()
    assert d.prepare.isEnabled()
    index = wave_window.library_index
    dismissed = []

    def decline_download():
        dialog = d.findChild(gui.AssetsDialog)
        if dialog is not None:
            QTest.mouseClick(dialog.later_b, Qt.LeftButton)
            dismissed.append(True)

    # A clean checkout must not block on the modal model installer or start a download.
    with monkeypatch.context() as empty:
        empty.setattr(gui.assets, "search_dirs", lambda: [tmp_path / "empty"])
        QTimer.singleShot(0, d, decline_download)
        QTest.mouseClick(d.prepare, Qt.LeftButton)
        assert dismissed and index.batch is None
    if gui.assets.missing("separator"):
        index.start_batch([path])
    else:
        QTest.mouseClick(d.prepare, Qt.LeftButton)
    assert index.batch
    for _ in range(200):
        if index.batch is None:
            break
        wait_worker()
    assert index.batch is None
    assert d.batch_label.text() == gui._("В кэше: {n} · новых: {m}", n=1, m=0)
    d.reject()


@pytest.mark.skipif(gui.sys.platform != "darwin", reason="Core ML setting")
@pytest.mark.parametrize("dark", [False, True])
def test_local_precision_switch(wave_window, qt_app, tmp_path, monkeypatch, dark):
    monkeypatch.setattr(gui, "is_dark", lambda app: dark)
    monkeypatch.setattr(stemcache, "PRECISION", "fp32")
    monkeypatch.setattr(stemcache, "LIMIT", 8 * stemcache.GIB)
    QSettings().setValue(gui.CACHE_LIMIT, 8)
    QSettings().setValue(gui.LOCAL_PRECISION, "unknown")
    song = tmp_path / "source.wav"
    sf.write(song, np.zeros((4410, 2)), 44100)
    _, keys = stemcache.source_keys(song, lambda: None)
    dialog = gui.PrefsDialog(wave_window)
    try:
        dialog.setStyleSheet(gui.style_sheet(qt_app))
        dialog.show()
        page = next(b for b in dialog.menu.buttons() if b.text() == gui._("Разделение и кэш"))
        QTest.mouseClick(page, Qt.LeftButton)
        qt_app.processEvents()
        field = dialog.precision
        assert field.isVisible() and field.currentData() == "fp32"
        QTest.keyClick(field, Qt.Key_Down)
        assert field.currentData() == QSettings().value(gui.LOCAL_PRECISION) == "fp16"
        assert gui.configure_stem_cache() == 8 and stemcache.PRECISION == "fp16"
        fast = stemcache.key(song)
        assert fast not in keys.values()
        assert separation._local_key(song, keys, stemcache.PRECISION) == fast
        assert stemcache.key(song, 2) == keys[2]
        QTest.keyClick(field, Qt.Key_Up)
        assert stemcache.key(song) == keys[None] != fast
        assert separation._local_key(song, keys, "fp16") == fast
    finally:
        dialog.pool.waitForDone(5000)
        dialog.close()
        dialog.deleteLater()


@pytest.mark.parametrize("automatic", [False, True])
def test_library_download_cache_only(wave_window, qt_app, tmp_path, monkeypatch, automatic):
    from countin.core import cloud
    import hashlib
    import io

    monkeypatch.setattr(songs, "imports_dir", lambda: tmp_path)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    monkeypatch.setattr(cloud, "AVAILABLE", True)
    monkeypatch.setattr(cloud, "key", lambda: "test")
    QSettings().setValue(separation.CLOUD_KEY, True)
    QSettings().setValue(separation.CLOUD_OVERLAP, 0)
    source = tmp_path / "song.wav"
    pcm = np.full((4410, 2), .125, dtype="f")
    sf.write(source, pcm, 44100)
    _, keys = stemcache.source_keys(source, lambda: None)
    original = source.read_bytes()
    buf = io.BytesIO()
    sf.write(buf, pcm, 44100, format="FLAC", subtype="PCM_16")
    encoded = buf.getvalue()
    parts = dict.fromkeys(separation.PART_NAMES, hashlib.sha256(encoded).hexdigest())
    paths = []
    overlap = 4 if automatic else 2

    def catalog(method, path, token, body, **kw):
        paths.append(path)
        assert method == "POST" and path.startswith("/v1/shared") and isinstance(body, dict)
        assert body["quality"] in (0, overlap)
        if path == "/v1/shared":
            if automatic and len(body["id"]) == 32:
                return {"hit": False}
            return dict(hit=True, quality=overlap, sr=44100, channels=2, frames=len(pcm), parts=parts)
        assert path.split("/")[-1] in parts
        return encoded

    monkeypatch.setattr(cloud, "_call", catalog)
    dialog = library.LibraryDialog(wave_window)
    dialog.show()
    index = wave_window.library_index

    def wait_for(predicate):
        for _ in range(250):
            if predicate():
                return
            wait_worker()
        pytest.fail(dialog.batch_label.text())

    try:
        wait_for(dialog.inspect_cache.isEnabled)
        assert not paths
        QTest.mouseClick(dialog.inspect_cache, Qt.LeftButton)
        wait_for(lambda: index.batch is None)
        assert dialog.grid.item(0).data(Qt.UserRole + 1) == gui._("В облаке")
        assert set(paths) == {"/v1/shared"}
        QTest.mouseClick(dialog.download, Qt.LeftButton)
        wait_for(lambda: index.batch is None)
        assert dialog.grid.item(0).data(Qt.UserRole + 1) == gui._("На диске")
        assert len([p for p in paths if p != "/v1/shared"]) == 5
        assert set(stemcache.load(keys[overlap], tuple(parts), len(pcm))) == set(parts)
        paths.clear()
        QTest.mouseClick(dialog.download, Qt.LeftButton)
        wait_for(lambda: index.batch is None)
        assert not paths and source.read_bytes() == original
    finally:
        dialog.reject()


def test_catalog_miss_pending_and_space(tmp_path, monkeypatch):
    from countin.core import cloud
    path = tmp_path / "test.wav"
    pcm = np.zeros((512, 2), dtype="f")
    sf.write(path, pcm, 44100)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    calls = []

    def miss(method, route, token, body):
        calls.append(route)
        assert route == "/v1/shared"
        return {"hit": False, "pending": len(calls) == 4}

    monkeypatch.setattr(cloud, "_call", miss)
    args = ("token", path, "a"*32, 0, pcm, 44100, lambda *_: None, lambda: False)
    assert cloud.library_parts(*args, download=True) == ("missing", None)
    assert cloud.library_parts(*args, download=True) == ("pending", None)
    assert len(calls) == 4
    stemcache.save("old", {"bass": pcm}, 44100)
    monkeypatch.setattr(stemcache, "LIMIT", stemcache.size()[0])
    with pytest.raises(BufferError):
        stemcache.save("new", {"bass": pcm}, 44100, allow_eviction=False)
    assert stemcache.load("old", ("bass",), len(pcm))
    assert not (stemcache.folder() / "new.part").exists()
    assert not (stemcache.folder() / "new").exists()


@pytest.mark.parametrize("dark", [False, True])
def test_visible_update(wave_window, qt_app, monkeypatch, tmp_path, dark):
    w = wave_window
    monkeypatch.setattr(gui, "is_dark", lambda app: dark)
    w.setStyleSheet(gui.style_sheet(qt_app))
    w.release = gui.update.Release("0.12.13.dev176", "https://example.org/")
    w._show_version()
    assert not w.update_b.isHidden() and w.release.version in w.update_b.text()
    monkeypatch.setattr(gui.update, "can_self_update", lambda release: True)
    w._update_busy = True
    w._show_version()
    w._update_progress(50)
    assert "50%" in w.update_b.text() and not w.update_b.isEnabled()
    w._checked_channel = QSettings().value(gui.UPDATE_CHANNEL_KEY, gui.update.default_channel())
    w._update_ready((w.release, tmp_path / "staged"))
    assert w.update_b.text() == w.update_a.text() and w.update_b.isEnabled()
    w.staged = w.release = None
    w._show_version()
    assert w.update_b.isHidden()


def test_local_fp32_is_ready_in_auto_but_not_fixed_8x(qt_app, tmp_path, monkeypatch):
    from countin.core import cloud
    source = tmp_path / "local.wav"
    pcm = np.full((4410, 2), .125, dtype="f")
    sf.write(source, pcm, 44100)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    monkeypatch.setattr(stemcache, "PRECISION", "fp32")
    monkeypatch.setattr(cloud, "AVAILABLE", True)
    monkeypatch.setattr(cloud, "key", lambda: "test")
    monkeypatch.setattr(cloud, "_call", lambda *_a, **_kw: pytest.fail("unexpected cloud call"))
    QSettings().setValue(separation.CLOUD_KEY, True)
    QSettings().setValue(separation.CLOUD_OVERLAP, 0)
    stemcache.save(stemcache.key(source), dict.fromkeys(separation.PART_NAMES, pcm), 44100)
    result = separation.library_cache(Job(None), [source], True)
    assert result == gui._("На диске: {n} · в облаке: {m} · нет: {k}", n=1, m=0, k=0)
    assert separation._cached_qualities(8, "fp32") == (8,)
    assert None not in separation._cached_qualities(0, "fp16")


def test_stable_ignores_stored_dev_access(qt_app, tmp_path, monkeypatch):
    from countin.core import cloud
    monkeypatch.setattr(cloud, "AVAILABLE", False)
    monkeypatch.setattr(cloud, "_cached_key", "test")
    monkeypatch.setattr(songs, "imports_dir", lambda: tmp_path)
    QSettings().setValue(separation.CLOUD_KEY, True)
    assert not cloud.key() and not cloud.known_key() and not cloud.key_pending()
    assert not separation.cloud_on()
    with pytest.raises(cloud.CloudError, match="requires Count-In Dev"):
        cloud.me("test")
    w = gui.Window()
    try:
        w.check_music_access()
        assert not hasattr(w, "key_job")
        assert not any(a.shortcut() == gui.QKeySequence("Ctrl+Alt+K") for a in w.actions())
        dialog = library.LibraryDialog(w)
        assert dialog.download.isHidden() and not dialog.inspect_cache.isHidden()
        dialog.reject()
        assert separation.library_cache(Job(None), [], False) == gui._(
            "На диске: {n} · нужно разделить: {m}", n=0, m=0)
    finally:
        w.close()


def test_album_art_while_creating_menus(qt_app, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QMainWindow
    from shiboken6 import Shiboken

    path = tmp_path / "art.png"
    original = QImage(1024, 512, QImage.Format_RGB32)
    original.fill(0xff118822)
    assert original.save(str(path))
    image_bytes = path.read_bytes()
    track = SimpleNamespace(path=path, info=SimpleNamespace(cover_stream=1))
    monkeypatch.setattr(gui.io, "cover_bytes", lambda *_: image_bytes)
    reader = gui.QImageReader

    def native_reader(device):
        assert not Shiboken.createdByPython(device)
        return reader(device)

    monkeypatch.setattr(gui, "QImageReader", native_reader)
    with ThreadPoolExecutor(max_workers=2) as pool:
        work = [pool.submit(gui._album_art, track, lambda: None) for _ in range(30)]
        for _ in range(20):
            window = QMainWindow()
            window.menuBar().addMenu("File")
            window.deleteLater()
            qt_app.processEvents()
        for result in work:
            image = result.result(timeout=5)
            assert (image.width(), image.height()) == (512, 256)
    image_bytes = b"bad cover"
    assert gui._album_art(track, lambda: None) is None


def test_library_selection_menu_and_resize(wave_window, tmp_path, monkeypatch, mixer_theme):
    from PySide6.QtGui import QContextMenuEvent
    from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QPushButton

    w = wave_window
    monkeypatch.setattr(songs, "imports_dir", lambda: tmp_path)
    files = [tmp_path / f"{name}.wav" for name in "abc"]
    for n, path in enumerate(files):
        sf.write(path, np.zeros(5000+n), 44100)
        w._remember(path)
    duplicate = tmp_path / "copy.wav"
    duplicate.write_bytes(files[0].read_bytes())
    d = library.LibraryDialog(w)
    d.show()

    def scanned(count):
        for _ in range(150):
            wait_worker()
            if d.grid.count() == count and not w.library_index.job:
                break
        assert d.grid.count() == count

    scanned(3)
    assert not d.paths()
    d.search.setText("b")
    assert d.grid.count() == 1 and not d.paths() and not d.load.isEnabled()
    d.search.clear()
    assert d.grid.count() == 3 and not d.paths()
    d.cover_size.setValue(140)
    d.cover_size.setSliderDown(True)
    for size in range(141, 151):
        d.cover_size.setValue(size)
    assert d.grid.gridSize().width() == 233 and d.cover_timer.isActive()
    d.cover_size.setSliderDown(False)
    assert not d.cover_timer.isActive()
    assert QSettings().value("library/coverSize", type=int) == 150
    assert d.grid.gridSize().width() == 243

    def center(row):
        return d.grid.visualItemRect(d.grid.item(row)).center()

    def click(row, modifiers=Qt.NoModifier):
        QTest.mouseClick(d.grid.viewport(), Qt.LeftButton, modifiers, center(row))

    def context(row):
        viewport = d.grid.viewport()
        pos = center(row)
        QTest.mouseClick(viewport, Qt.RightButton, pos=pos)
        if not QApplication.activePopupWidget():
            QApplication.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, pos, viewport.mapToGlobal(pos)))
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        assert menu.actions()[0].text() == gui._("Убрать из библиотеки")
        return menu

    assert not any(b.text() == gui._("Убрать из библиотеки") for b in d.findChildren(QPushButton))
    QApplication.processEvents()

    def toggle(row):
        rect = d.grid.visualItemRect(d.grid.item(row))
        point = d.grid.check_rect(rect).center()
        assert rect.right() - point.x() < 25 and point.y() - rect.top() < 25
        before = d.paths()
        QTest.mouseMove(d.grid.viewport(), point)
        assert d.paths() == before
        assert d.grid.itemAt(point) is d.grid.item(row)
        QTest.mouseClick(d.grid.viewport(), Qt.LeftButton, pos=point)

    toggle(0)
    assert d.paths() == [d.grid.item(0).data(Qt.UserRole)]
    toggle(1)
    assert d.paths() == [d.grid.item(i).data(Qt.UserRole) for i in (0, 1)]
    toggle(1)
    assert d.paths() == [d.grid.item(0).data(Qt.UserRole)]
    toggle(0)
    assert not d.paths()
    click(0)
    click(1)
    assert d.paths() == [d.grid.item(1).data(Qt.UserRole)]
    click(2, Qt.ShiftModifier)
    assert len(d.paths()) == 2
    QTest.keyClick(d.grid, Qt.Key_A, Qt.ControlModifier)
    assert len(d.paths()) == 3
    click(0)
    click(2, Qt.ControlModifier)
    assert len(d.paths()) == 2
    menu = context(1)
    assert d.paths() == [d.grid.item(1).data(Qt.UserRole)]
    menu.close()
    click(0, Qt.ControlModifier)
    removed = set(d.paths())
    assert len(removed) == 2
    for answer in (QMessageBox.Cancel, QMessageBox.Yes):
        monkeypatch.setattr(QMessageBox, "question", lambda *args: answer)
        menu = context(1)
        assert set(d.paths()) == removed
        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(menu.actions()[0]).center())
        if answer == QMessageBox.Cancel:
            assert set(d.paths()) == removed and d.grid.count() == 3
    scanned(1)
    assert not d.paths()
    assert not removed.intersection(QSettings().value("recent/files", []))
    assert all(p.is_file() for p in [*files, duplicate])
    d.close()
    w._remember(next(p for p in files if str(p) in removed))
    d = library.LibraryDialog(w)
    d.show()
    scanned(2)
    assert d.cover_size.value() == 150
    opened = []
    monkeypatch.setattr(w, "open_files", opened.append)
    song = d.grid.item(1).data(Qt.UserRole)
    click(1)
    QTest.mouseDClick(d.grid.viewport(), Qt.LeftButton, pos=center(1))
    QTest.mouseRelease(d.grid.viewport(), Qt.LeftButton, pos=center(1))
    assert opened == [[Path(song)]] and not d.isVisible()
