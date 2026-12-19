"""Non-destructive tempo and range edits, from the controls to the render."""
import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from countin import export, gui, preview, smoke
from countin.core import io, songs, tempo, timeline
from countin.jobs import Job
from countin.session import Track
from test_export_native import settings
from test_tap_and_selection import _button, _press, qt_app, transport_window, wave_window


def test_tempo_editor_preview_and_cancel(wave_window, qt_app):
    w = wave_window
    t = w.current
    before = t.sections[:]
    w._edit_tempo_section(0, QPoint(30, 30))
    popup = QApplication.activePopupWidget()
    bpm = popup.findChild(gui.QDoubleSpinBox)
    assert bpm.lineEdit().selectedText() == bpm.text()
    grid = popup.findChild(gui.PauseWave)
    old_marks = grid.marks[:]
    QTest.keyClicks(bpm, "220")
    assert bpm.value() == 220 and not _button(popup, "×2").isEnabled()
    _press(_button(popup, "÷2"))
    assert bpm.value() == 110
    _press(_button(popup, "×2"))
    assert bpm.value() == 220
    _press(_button(popup, "3/4"))
    # The preview is debounced. Let Qt deliver its timer even on a busy CI runner.
    for _ in range(100):
        if grid.marks != old_marks and len(grid.marks) > 3 and grid.marks[3][1]:
            break
        QTest.qWait(10)
    assert grid.marks != old_marks and grid.marks[3][1]
    assert t.sections == before
    _press(_button(popup, "Вся песня"))
    assert not _button(popup, "3/4").isEnabled()
    assert not _button(popup, "Темп на слух").isEnabled()
    _press(_button(popup, "Отмена"))
    qt_app.processEvents()
    assert t.sections == before

    w._edit_tempo_section(0, QPoint(30, 30))
    popup = QApplication.activePopupWidget()
    _press(_button(popup, "÷2"))
    _press(_button(popup, "3/4"))
    _press(_button(popup, "Готово"))
    assert (t.sections[0].bpm, t.sections[0].meter) == (60., "3/4")


def test_whole_song(wave_window, qt_app):
    w = wave_window
    t = w.current
    t.t0 = .13
    t.sections = [tempo.Section(0., 119., "4/4", t.t0), tempo.Section(10., 140., "4/4", 10.),
                  tempo.Section(20.13, 100., "3/4", 20.13)]
    w._regrid()
    before = t.sections[:]
    w._edit_tempo_section(1, QPoint(30, 30))
    popup = QApplication.activePopupWidget()
    _press(_button(popup, "Вся песня"))
    popup.findChild(gui.QDoubleSpinBox).setValue(120.)
    _press(_button(popup, "Готово"))
    qt_app.processEvents()
    assert [(s.bpm, s.meter, s.fixed) for s in t.sections] == [(120., "4/4", True), (120., "3/4", True)]
    assert t.bars[0].start == pytest.approx(.13)
    pulses = [x for bar in t.bars for x in bar.beats if x < 44]
    np.testing.assert_allclose(np.diff(pulses), .5, atol=1e-6)
    w._undo()
    assert t.sections == before


def test_ranges_folds_and_handles(wave_window, qt_app, tmp_path, monkeypatch):
    w = wave_window
    t, wave = w.current, w.wave
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    t.key = "range"
    wave.show_range(32., 42.)
    wave.set_playhead(38.)
    _press(w.out_button)
    assert wave.pending == (1, 38.)
    wave.show_range(0., 10.)
    wave.set_playhead(2.)
    QTest.keyClick(w, Qt.Key_I)
    assert wave.sel == (2., 38.)
    QTest.keyClick(w, Qt.Key_Escape)
    assert not wave.sel
    _press(w.in_button)
    wave.set_playhead(8.)
    QTest.keyClick(w, Qt.Key_O)
    assert wave.sel == (2., 8.)
    qt_app.processEvents()

    def drag(edge, sign, second):
        start = QPoint(round(wave.x_of(edge)) + sign * 9, 11)
        end = QPoint(round(wave.x_of(second)), 11)
        QTest.mousePress(wave, Qt.LeftButton, pos=start)
        QTest.mouseMove(wave, end)
        QTest.mouseRelease(wave, Qt.LeftButton, pos=end)

    drag(2., 1, 3.)
    drag(8., -1, 7.)
    assert [f.length for f in t.fades] == pytest.approx([1., 1.], abs=.02)
    wave.clear_selection()
    w._set_audio_edits((timeline.Edit(4., 6.),))
    _press(w.fold_button)
    assert wave.x_of(4.) == wave.x_of(6.)
    assert wave.t_of(wave.x_of(7.)) == pytest.approx(7.)
    drag(4., -1, 3.5)
    drag(6., 1, 6.5)
    assert [f.length for f in t.fades if f.seam] == pytest.approx([.5, .5], abs=.02)
    w._save_song()
    saved = t.fades
    w._set_audio_edits(())
    assert len(t.fades) == 2
    w._undo()
    assert t.fades == saved and wave.fold
    t.fades, t.hide_cuts = (), False
    w._restore_song(t)
    assert t.fades == saved and t.hide_cuts
    w._refresh()
    # Open the real context menu on the folded join and reveal it without restoring audio.
    def reveal():
        menu = QApplication.activePopupWidget()
        if menu:
            action = next(a for a in menu.actions() if a.text() == gui._("Показать вырезы"))
            QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
    QTimer.singleShot(30, reveal)
    QTest.mouseClick(wave, Qt.LeftButton, pos=QPoint(round(wave.x_of(4.)), round((wave.height()-wave.RULER)*.68)))
    assert wave.x_of(4.) < wave.x_of(6.) and t.fades == saved


@pytest.mark.parametrize("speed", [1., .9])
def test_fade_render(tmp_path, speed):
    sr = 48000
    path = tmp_path / "music.wav"
    pcm = (.05 * np.sin(np.arange(4*sr) * 440 * 2*np.pi/sr)).astype("f")
    pcm = np.stack([pcm, pcm], axis=1)
    original = pcm.copy()
    sf.write(path, pcm, sr, subtype="FLOAT")
    t = Track(path, duration=4., edits=(timeline.Edit(1., 2.),))
    t.info, t.source_revision = io.probe(path), export.source_revision(path)
    s = settings(count_enabled=False, speed=speed, output_bits=24)
    memo, job = {}, Job(None)
    preview.preview_job(job, t, s, pcm, sr, None, False, audio_memo=memo)
    t.fades = (timeline.Fade(0., .3, True), timeline.Fade(1., .4, False, True),
               timeline.Fade(2., .5, True, True), timeline.Fade(4., .4, False))
    _, music, *_ = preview.preview_job(job, t, s, pcm, sr, None, False, audio_memo=memo)
    assert len(music) == pytest.approx(3*sr/speed, abs=1)
    assert abs(music[:1000]).max() < .005 and abs(music[-1000:]).max() < .005
    assert abs(music[18000:24000]).max() > .03
    seam = round(sr/speed)
    assert abs(music[seam-900:seam+900]).max() < .006
    for cache in (None, memo.get("audio")):
        dest = tmp_path / "out.wav"
        export.save_job(job, t, s, None, destination=dest, source=pcm, memo=cache)
        np.testing.assert_allclose(io.decode(dest)[0], music, atol=2e-6)
    if speed == 1.:
        export.save_job(job, t, s, None, span=(.75, 2.5), destination=dest, source=pcm)
        np.testing.assert_allclose(io.decode(dest)[0], music[36000:72000], atol=2e-6)
    np.testing.assert_array_equal(pcm, original)


def test_fade_at_output(transport_window, qt_app):
    w = transport_window
    w.count_enabled.setChecked(False)
    w.wave.set_playhead(0.)
    w._set_fade(timeline.Fade(0., .25, True))
    with smoke.test_output() as output:
        _press(w.play_b)
        for _ in range(300):
            if w.play_start is not None:
                break
            QTest.qWait(10)
        assert w.play_start is not None
        stream = output.current
        assert w.ready_preview.sound[4] == w.current.fade_key
        sound = np.concatenate([stream.read() for _ in range(65)])
        assert abs(sound[:256]).max() < .002 and abs(sound[-256:]).max() > .03
        _press(w.play_b)
        assert w.play_start is None


def test_faded_stems_export(tmp_path):
    sr = 44100
    path = tmp_path / "stems.wav"
    pcm = np.full((sr*4, 2), .1, dtype="f")
    sf.write(path, pcm, sr, subtype="FLOAT")
    track = Track(path, duration=4., zones=[], fades=(timeline.Fade(0., 1., True),))
    beats = np.arange(0., 4., .5)
    track.analysis = gui.an.Analysis(beats, beats[::4], 120., 0., 1., 1., 1., 4)
    track.bars = tempo.bars([tempo.Section(0., 120., "4/4", 0.)], beats, 0., 4.)
    st = {"guitar": pcm * .4, "drums": pcm * .3}
    s = settings(count_enabled=False)
    _, music, preview_parts, *_ = preview.preview_job(Job(None), track, s, pcm, sr, (0, st), False)
    what = dict(parts=True, click=False, tempo=False)
    _, folder, *_ = export.export_job(Job(None), track, s, (0, st), what)
    for k in st:
        data, rate = sf.read(folder / (k + ".wav"))
        assert rate == sr
        np.testing.assert_allclose(data[:len(pcm)], preview_parts[k][0], atol=1e-6)
        assert abs(data[0]).max() < .00001
        np.testing.assert_allclose(data[sr], st[k][sr])
    assert abs(music[0]).max() < .00001
    assert st["guitar"][0, 0] == pytest.approx(.04)


def test_desktop_timings(request, tmp_path, monkeypatch):
    """A fixed workload shared by PR and release builds. Never read a user's library."""
    filename = request.config.getoption("--timing-report")
    if not filename:
        pytest.skip("desktop benchmark")
    import json
    from pathlib import Path
    from statistics import median
    from time import perf_counter
    from countin import studio
    from countin.core import analyze, songs, stemcache

    app = request.getfixturevalue("qt_app")
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    monkeypatch.setattr(studio, "artwork", lambda path: tmp_path / "cover.jpg")
    source = tmp_path / "benchmark.wav"
    sr = 44100
    pcm = .1 * np.sin(2 * np.pi * 440 * np.arange(12 * sr) / sr)
    sf.write(source, np.column_stack((pcm, pcm)), sr)
    beats = np.arange(0., 12., .5)
    analysis = analyze.Analysis(beats, beats[::4], 120., 0., 1., 1., 1., 4)
    songs.save_analysis(songs.key(source), sr, len(pcm), analysis, (9, False, 1.))
    values = {"Cached open": [], "Play to signal": [], "MP3 export": []}
    for i in range(3):
        start = perf_counter()
        track, audio, rate, _ = gui.analyze_job(Job(None), Track(source))
        values["Cached open"].append(perf_counter() - start)
        assert not track.error and rate == sr and len(audio) == len(pcm)
        dest = tmp_path / f"render{i}.mp3"
        start = perf_counter()
        export.save_job(Job(None), track, settings(count_enabled=False), None, destination=dest)
        values["MP3 export"].append(perf_counter() - start)
        assert dest.stat().st_size and io.probe(dest).duration > 11.9
        window = gui.Window()
        try:
            values["Play to signal"].append(smoke.exercise(app, window, tmp_path / str(i)))
        finally:
            window.close()
            window.deleteLater()
    report = {name: round(1000 * median(times), 1) for name, times in values.items()}
    Path(filename).write_text(json.dumps(report), encoding="utf-8")
