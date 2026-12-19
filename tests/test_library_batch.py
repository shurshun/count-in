"""Pause editing and offline library preparation, with isolated Qt settings and cache."""
import time

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest

from countin import gui, library, separation
from countin.core import songs, stemcache
from countin.jobs import Cancelled, Job
from test_tap_and_selection import qt_app, wave_window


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
        QTest.qWait(20)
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
        QTest.qWait(20)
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
