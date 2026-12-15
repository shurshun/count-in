import struct
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QPoint, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QListWidget, QMenu

from countin import gui
from countin.core import analyze, songs, tempo, timeline


@pytest.fixture
def qt_app(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    fmt, org, name = QSettings.defaultFormat(), app.organizationName(), app.applicationName()
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    app.setOrganizationName("Count-In tests")
    app.setApplicationName("Tap and selection")
    yield app
    # Destroy the widgets and their timers while the application is still alive.
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.setOrganizationName(org)
    app.setApplicationName(name)
    QSettings.setDefaultFormat(fmt)


@pytest.mark.parametrize("width,height,pct", [(1366, 768, 80), (1440, 900, 90), (1920, 1080, 100)])
def test_scale_offer_once(qt_app, monkeypatch, tmp_path, width, height, pct):
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    window = gui.QWidget()
    window.current = None
    settings = QSettings(str(tmp_path / "scale.ini"), QSettings.IniFormat)
    area = gui.QRect(0, 0, width, height)
    shown = []

    def choose():
        dialog = qt_app.activeModalWidget()
        shown.append((dialog.choices.checkedId(), dialog.width() <= width and dialog.height() <= height))
        dialog.choices.button(pct).click()
        (dialog.later if pct != 100 else dialog.apply).click()

    QTimer.singleShot(0, choose)
    assert not gui.offer_scale(window, settings, area, [])
    assert shown == [(90, True)]
    reopened = QSettings(settings.fileName(), QSettings.IniFormat)
    assert reopened.value(gui.SCALE_KEY) == str(pct)
    monkeypatch.setattr(gui, "run_dialog", lambda _: pytest.fail("duplicate prompt"))
    assert not gui.offer_scale(window, reopened, area, [])


def test_scale_offer_respects_monitor_dismissal_and_manual_choice(qt_app, monkeypatch, tmp_path):
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    window = gui.QWidget()
    window.current = None
    settings = QSettings(str(tmp_path / "scale.ini"), QSettings.IniFormat)
    shown = []
    monkeypatch.setattr(gui, "run_dialog", lambda d: shown.append(d) or gui.QDialog.Rejected)
    small = gui.QRect(0, 0, 1440, 900)
    assert not gui.offer_scale(window, settings, gui.QRect(0, 0, 2560, 1440), [])
    settings.setValue(gui.SCALE_KEY, "110")
    assert not gui.offer_scale(window, settings, small, [])
    assert settings.value(gui.SCALE_KEY) == "110" and not shown
    settings.remove(gui.SCALE_KEY)
    assert not gui.offer_scale(window, settings, small, [])
    assert not gui.offer_scale(window, settings, small, [])
    assert not settings.contains(gui.SCALE_KEY) and len(shown) == 1


def test_scale_restart_preserves_files(qt_app, monkeypatch, tmp_path):
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    window = gui.QWidget()
    window.current = None
    settings = QSettings(str(tmp_path / "scale.ini"), QSettings.IniFormat)
    calls = []
    monkeypatch.setattr(gui.subprocess, "Popen", lambda args, **kw: calls.append(args))
    QTimer.singleShot(0, lambda: qt_app.activeModalWidget().apply.click())
    files = [tmp_path / "Track One.wav", tmp_path / "Track Two.mp3"]
    assert gui.offer_scale(window, settings, gui.QRect(0, 0, 1440, 900), files)
    assert len(calls) == 1 and calls[0][-2:] == list(map(str, files))
    assert settings.value(gui.SCALE_KEY) == "90"


def test_tap_tempo_is_silent_until_the_automatic_click(qt_app, monkeypatch):
    def audio_sink(player, base, stems, sr):
        player.src, player.sr = (base, stems), sr

    monkeypatch.setattr(gui.Player, "play", audio_sink)
    sr = 8000
    d = gui.TapDialog(None, np.zeros((10400, 2), np.float32), sr, 0., 1.3, 120., 1.)
    try:
        d.hit = np.array([.5], dtype=np.float32)
        # Simulate audio running while the taps arrive, including a loop wrap while the click is playing.
        def render(start, end):
            out = np.zeros((round(end * sr) - round(start * sr), 2), np.float32)
            d.player._fill(out, len(out), None, SimpleNamespace(output_underflow=False))
            return np.flatnonzero(out[:, 0]) + round(start * sr)

        previous = 0.
        for stamp in (.1, .6, 1.1):
            assert not render(previous, stamp).size
            d._now = lambda stamp=stamp: stamp
            QTest.keyClick(d.apply_b, Qt.Key_Space)
            previous = stamp
        assert d.valid and d.bpm == pytest.approx(120.)
        assert render(1.1, 3.4).tolist() == [round(t * sr) for t in (2.1, 2.6, 3.1)]
        assert d.player.laps == 2
    finally:
        d.reject()
        d.deleteLater()


@pytest.fixture
def wave_window(qt_app, tmp_path):
    w = gui.Window()
    assert w.fontInfo().family() and w.fontInfo().pixelSize() > 0
    # Keep the native font engine but prevent the CI desktop from clamping larger test windows.
    if qt_app.platformName() == "windows":
        w.setAttribute(Qt.WA_DontShowOnScreen)
    try:
        w.resize(1200, 800)
        w.show()
        w.stack.setCurrentIndex(1)
        beats = np.arange(0., 45., .5)
        analysis = analyze.Analysis(beats, beats[::4], 120., 0., 1., 1., 1., 4)
        w.current = gui.Track(tmp_path / "song.wav", analysis, duration=45.,
                              sections=[tempo.Section(0., 120., "4/4", 0.)])
        w.sr = 1000
        w.pcm = np.zeros((45000, 2), np.float32)
        w.current.ref_db = gui.zn.level_db(w.pcm)
        w.wave.set_env(np.ones(45000), 45.)
        w._regrid()
        w._enable()
        yield w
    finally:
        w.close()
        w.deleteLater()


def test_restored_loop_can_change_speed_and_be_removed(wave_window, qt_app, tmp_path, monkeypatch):
    w = wave_window
    track = w.current
    track.key = "loop-test"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    named = {"name": "Verse", "start": 12.0, "end": 16.0, "speed": .75}
    songs.save(track.key, {"bpm": 120, "t0": 0, "speed": 90, "loop": [4.0, 8.0], "saved_loops": [named]})
    w._restore_song(track)
    assert not w.wave.loop[2]

    def change_speed(_parent, _title, _label, initial, *_limits):
        assert initial == 90
        return 80, True

    monkeypatch.setattr(gui.QInputDialog, "getInt", change_speed)

    w.wave.show_range(0., 12.)

    def use_wave_menu(label, percent):
        found = []

        def choose():
            menu = qt_app.activePopupWidget()
            if isinstance(menu, QMenu):
                actions = menu.actions()
                found.extend(action.text() for action in actions)
                action = next((action for action in actions if action.text() == gui._(label)), None)
                menu.close()
                if action is not None:
                    action.trigger()

        QTimer.singleShot(40, choose)
        QTest.mouseClick(w.wave, Qt.RightButton, pos=QPoint(round(w.wave.x_of(6.)), (w.wave.height() - w.wave.RULER) // 2))
        assert gui._("Текущая петля · {speed}% · повтор выключен", speed=percent) in found
        assert gui._(label) in found

    use_wave_menu("Скорость текущей петли…", 90)
    w._flush_song()
    w._restore_song(track)
    assert w.wave.loop == (4.0, 8.0, False)
    use_wave_menu("Включить повтор", 80)
    clock = gui.edit_clock(track, w._playback_settings())
    assert clock.output_at(8.) - clock.output_at(4.) == pytest.approx(5.)
    assert w.speed == 90
    w.loop_b.click()

    use_wave_menu("Удалить текущую петлю", 80)
    w._flush_song()
    saved = songs.load(track.key)
    assert saved["loop"] is saved["loop_rate"] is None
    assert saved["saved_loops"] == [named]
    w._restore_song(track)
    assert w.wave.loop is None and not w.loop_b.isEnabled()


def test_plain_wave_drag_scrolls_without_moving_the_start(wave_window):
    w = wave_window
    wave = w.wave
    wave.show_range(34., 44.)
    QTest.qWait(30)
    y = (wave.height() - wave.RULER) // 2
    start = QPoint(round(wave.x_of(36.)), y)
    edge = QPoint(wave.width() - 1, y)
    QTest.mousePress(wave, Qt.LeftButton, pos=start)
    QTest.mouseMove(wave, edge)
    # Let the real scroll timer cross the song end even on a busy CI runner.
    for _ in range(100):
        if wave.v1 > wave.duration:
            break
        QTest.qWait(10)
    QTest.mouseRelease(wave, Qt.LeftButton, pos=edge)
    assert wave.v1 > 45 and wave.sel == pytest.approx((36., 45.))

    QTest.mouseClick(wave, Qt.LeftButton, pos=QPoint(round(wave.x_of(42.)), y))
    assert wave.play_t == pytest.approx(42.)
    w.select_end_a.trigger()
    assert wave.sel == pytest.approx((42., 45.))


def test_selection_and_playing_loop_edges_resize_independently(wave_window):
    w = wave_window
    wave = w.wave
    wave.show_range(0., 10.)
    QTest.qWait(30)

    def drag(a, b, y, *, offset=0, modifier=Qt.NoModifier):
        QTest.mousePress(wave, Qt.LeftButton, modifier, QPoint(round(wave.x_of(a)) + offset, y))
        QTest.mouseMove(wave, QPoint(round(wave.x_of(b)), y))
        QTest.mouseRelease(wave, Qt.LeftButton, modifier, QPoint(round(wave.x_of(b)), y))

    middle = (wave.height() - wave.RULER) // 2
    drag(2., 4., middle)
    assert wave.sel == pytest.approx((2., 4.))
    drag(2., 1.32, middle, offset=8)
    assert wave.sel == pytest.approx((1.5, 4.))
    drag(4., 4.2, middle, modifier=Qt.AltModifier)
    assert wave.sel == pytest.approx((1.5, 4.2), abs=.012)
    selected = wave.sel
    w.loop, w.loop_on = (2., 4.), True
    w.player.src, w.player.sr, w.player.pos = (w.pcm, {}), w.sr, 3700
    w.ready_preview = gui.PreviewState(0., (1., 0, [], (), w.current.cut_fade_ms), None, None)
    w.play_start = 0.
    w._apply_loop()
    loop_lane = wave.height() - wave.RULER - 8
    drag(4., 3.53, loop_lane)
    assert w.loop == pytest.approx((2., 3.5))
    assert w.loop_on and wave.sel == selected
    assert w.player.loop == (2000, 3500) and w.player.pos == 2000


def test_wave_right_click_keeps_existing_selection_and_pauses_until_an_action(wave_window, qt_app):
    w = wave_window
    wave = w.wave
    wave.show_range(0., 12.)
    menus = []

    def context(at, command=None):
        def choose():
            menu = qt_app.activePopupWidget()
            if isinstance(menu, QMenu):
                actions = menu.actions()
                menus.append([action.text() for action in actions])
                menu.close()
                for action in actions:
                    if action.text() == command:
                        action.trigger()
                        break

        QTimer.singleShot(40, choose)
        QTest.mouseClick(wave, Qt.RightButton, pos=QPoint(round(wave.x_of(at)), 110))
        assert menus
        return menus.pop()

    wave.sel = (2., 4.)
    assert not w.selection_b.isChecked()
    assert gui._("Настучать темп выделения") in context(3.)
    assert wave.sel == (2., 4.) and not wave.zones
    assert gui._("Сделать такт паузой") in context(5.)
    assert not wave.zones
    wave.add_zone(3)
    assert gui._("Убрать паузу") in context(7.)
    assert len(wave.zones) == 1 and wave.sel == (2., 4.)

    wave.clear_selection()
    keep_cut = timeline.Edit(5.25, 5.5)
    keep_speed = timeline.Edit(6., 7., .8)
    w._set_audio_edits((timeline.Edit(5., 6., .9), keep_cut, keep_speed))
    reset = gui._("Сбросить скорость участка")
    assert reset in context(5.75, reset)
    assert w.current.edits == wave.edits == (keep_cut, keep_speed)
    assert len(wave.zones) == 1


@pytest.mark.parametrize("legacy", [True, False])
def test_remove_whole_guitar_pro_import(wave_window, tmp_path, monkeypatch, legacy):
    w = wave_window
    t = w.current
    t.key = "gp-test"
    t.proposed = list(t.sections)
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    manual = (3., "My cue")
    imported = [(1., "Intro"), (12., "Verse")]
    original = tempo.Section(0., 114., "3/4", .25, fixed=True, meter_known=True)
    saved = dict(bpm=144., t0=1., bpm_manual=True, fill=False, loop=[2., 8.],
                 markers=sorted([manual, *imported]), parts={"guitar": -7},
                 zones=[dict(first=1, last=2, start=3., end=5., manual=True)])
    if not legacy:
        saved["guitar_import"] = dict(first=.25, bpm_manual=True, sections=[vars(original)], markers=imported)
    songs.save(t.key, saved)
    w._restore_song(t)
    w._regrid()
    w.undo_base = before = w._edit_state()
    assert w.remove_gp_a.isEnabled()

    def respond(dialog):
        assert not dialog.findChildren(QListWidget)
        buttons = dialog.findChildren(gui.QPushButton)
        assert len(buttons) == 2
        cancel = next(b for b in buttons if b.isDefault())
        assert cancel.text() == gui._("Закрыть")
        button = cancel if cancelling else next(b for b in buttons if b != cancel)
        QTimer.singleShot(0, button.click)
        return dialog.exec()

    monkeypatch.setattr(gui, "run_dialog", respond)
    cancelling = True
    w.remove_gp_a.trigger()
    assert w._edit_state() == before
    cancelling = False
    w.remove_gp_b.click()
    assert t.guitar_import is None and not w.remove_gp_a.isEnabled()
    assert t.markers == w.wave.markers == ([] if legacy else [manual])
    assert t.sections == (t.proposed if legacy else [original])
    assert t.t0 == (t.analysis.first_downbeat if legacy else .25)
    assert t.bpm_manual == (not legacy)
    assert w.loop == (2., 8.) and w.parts["guitar"].value() == -7
    assert [(z.start, z.end) for z in t.zones] == [(3., 5.)]
    w._undo()
    assert w._edit_state() == before and w.remove_gp_a.isEnabled()
    w._undo(redo=True)
    w._save_song()
    w._restore_song(t)
    w._regrid()
    assert not w.remove_gp_a.isEnabled()
    assert t.markers == ([] if legacy else [manual])


def test_editor_can_undo_loop_removal_and_reset_mix_on_close(wave_window):
    w = wave_window
    w.loop, w.loop_rate, w.loop_on = (4., 8.), .8, False
    w._apply_loop()
    w._remove_current_loop()
    assert w.loop is None
    w._undo()
    assert w.loop == (4., 8.) and w.loop_rate == .8 and w.wave.loop == (4., 8., False)
    w._undo(redo=True)
    assert w.loop is None
    w.solo_b["guitar"].setChecked(True)
    assert w.player.solo == {"guitar"}
    w._close_track()
    assert not w.player.solo and not w.solo_b["guitar"].isChecked()
    assert not w.player.src[1] and not len(w.player.src[0])


def test_selection_quick_actions_follow_selection(wave_window):
    w = wave_window
    w.wave.sel = 2., 6.
    w._span_selected(False)
    assert not w.quick_actions.isHidden()
    assert w.wave.clear_selection()
    assert w.quick_actions.isHidden()


def test_stereo_meter_holds_peaks_releases_and_clears(qt_app):
    meter = gui.Meter()
    meter.resize(240, 7)
    meter.show()
    qt_app.processEvents()
    assert meter.width() > meter.height()
    meter.show_level((1., 0.), 10.)
    assert meter.level == (21, 0)  # unity isn't clipping
    meter.show_level((1.1, .1), 10.1)
    assert meter.level == (22, 11)
    meter.show_level((0., 0.), 10.3)
    assert 0 < meter.level[0] < meter.held[0] == 22
    image = meter.grab().toImage()
    point = meter._bars[0][21].center() * image.devicePixelRatio()
    assert image.pixelColor(point) == meter.RED
    meter.show_level((0., 0.), 10.9)
    assert 0 < meter.held[0] < 22
    meter.show_level((0., 0.), 13.)
    assert meter.level == meter.held == (0, 0)
    meter.show_level((.8, .8), 13.1)
    meter.clear()
    assert meter.level == meter.held == (0, 0)
    meter.close()


def test_mixer_strips_follow_the_audio_mix(wave_window):
    w = wave_window
    p = w.player
    signal = np.tile(np.array([.25, -.125], np.float32), (512, 1))
    p.src = signal, {"guitar": (signal, 0), "vocals": (signal, 0)}
    p.pos = len(signal)
    p.master_peak = (.9, .6)
    w.guitar.setValue(-6)
    w._show_peaks(1.)
    guitar, vocals = w.meters["guitar"], w.meters["vocals"]
    assert 0 < guitar.level[1] < guitar.level[0] < vocals.level[0] < w.output_meter.level[0]
    assert guitar.width() == w.guitar.width()
    w.mutes[0].click()
    w._show_peaks(1.1)
    assert guitar.level == guitar.held == (0, 0)
    w.mutes[0].click()
    assert w.guitar.value() == -6
    w.solo_b["guitar"].click()
    w._show_peaks(1.2)
    assert vocals.held == (0, 0) and guitar.level[0] > 0
    w._clear_mixer()
    w._show_peaks(1.3)
    assert vocals.level[0] > 0
    p.loop_intro_pos = 0
    w._show_peaks(1.4)
    assert guitar.held == vocals.held == (0, 0)


def test_gain_edit_is_inline_and_preserves_selection(wave_window, qt_app):
    if wave_window.testAttribute(Qt.WA_DontShowOnScreen):
        # Focus transfer needs a real active window, independent of its size.
        wave_window.hide()
        wave_window.setAttribute(Qt.WA_DontShowOnScreen, False)
        wave_window.show()
        wave_window.activateWindow()
        assert QTest.qWaitForWindowActive(wave_window)
    w = wave_window
    w.wave.sel = 2., 6.
    w._span_selected(False)
    w.guitar.setValue(-6)
    qt_app.processEvents()
    label = w.part_l["guitar"]
    QTest.mouseClick(label, Qt.LeftButton)
    edit = qt_app.focusWidget()
    assert isinstance(edit, gui.GainEdit) and edit.geometry() == label.rect()
    assert not qt_app.activeModalWidget()
    QTest.keyClicks(edit, "-11")
    QTest.keyClick(edit, Qt.Key_Space)
    QTest.keyClick(edit, Qt.Key_Up)
    assert edit.text() == "-10" and w.guitar.value() == -6
    QTest.keyClick(edit, Qt.Key_Escape)
    assert edit.isHidden() and w.guitar.value() == -6 and w.wave.sel == (2., 6.)
    QTest.keyClick(label, Qt.Key_Return)
    QTest.keyClick(edit, Qt.Key_Down)
    QTest.keyClick(edit, Qt.Key_Return)
    assert edit.isHidden() and w.guitar.value() == -7
    QTest.mouseClick(label, Qt.LeftButton)
    QTest.keyClicks(edit, "99")
    w.guitar.setFocus()
    assert edit.isHidden() and w.guitar.value() == -7
    assert w.wave.sel == (2., 6.) and not w.want_play
    QTest.mouseClick(label, Qt.LeftButton)
    QTest.keyClicks(edit, "-3")
    w.mutes[0].click()
    assert edit.isHidden() and w.guitar.value() == w.guitar.minimum()
    w.mutes[0].click()
    assert w.guitar.value() == -7


def _panel_sizes(w):
    return [(p.width(), p.minimumSizeHint().toTuple(), p.fontInfo().family(), p.fontInfo().pixelSize(),
             [p.layout().itemAt(i).minimumSize().width() for i in range(p.layout().count())])
            for p in (w.tempo_card, *w.click_panels, w.mixer)]


def test_lead_status_stays_beside_switch_and_recovers_after_resize(wave_window):
    w = wave_window
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    title = w.mixer.findChild(gui.ClickLabel, "leadTitle")
    status = w.mixer.findChild(gui.LeadStatus)
    reset = w.mixer.findChild(gui.QPushButton, "clearMix")
    for width in (1674, 1024, 1674):
        w.resize(width, 840)
        QTest.qWait(50)
        assert w.width() == width
        row = [x.geometry() for x in (w.suppress_lead, title, status, reset)]
        assert all(a.right() < b.left() for a, b in zip(row, row[1:]))
        assert all(abs(r.center().y() - row[0].center().y()) <= 1 for r in row)
        assert status.width() >= status.fontMetrics().horizontalAdvance(status.text())
        if width == 1674:
            assert status.text() == status.full, (row, status.sizeHint(), _panel_sizes(w))


def test_pan_reset_survives_release_and_drag_is_relative(wave_window):
    for name in ("guitar", "click"):
        dial = wave_window.pans[name]
        dial.setValue(-73)
        for x in (4, 29):
            point = QPoint(x, 18)
            QTest.mouseClick(dial, Qt.LeftButton, pos=point)
            assert dial.value() == -73
            QTest.mouseDClick(dial, Qt.LeftButton, pos=point)
            QTest.mouseRelease(dial, Qt.LeftButton, pos=point)
            assert dial.value() == 0
            dial.setValue(-73)
        QTest.mouseClick(dial, Qt.LeftButton, Qt.AltModifier, point)
        assert dial.value() == 0
        QTest.mousePress(dial, Qt.LeftButton, pos=QPoint(2, 18))
        QTest.mouseMove(dial, QPoint(34, 18))
        QTest.mouseRelease(dial, Qt.LeftButton, pos=QPoint(34, 18))
        assert dial.value() == 25


def test_click_strip_routes_all_lanes_without_separation(wave_window):
    w = wave_window
    before = gui.preview_settings(w.settings())
    w.parts["click"].setValue(-6)
    w.pans["click"].setValue(-100)
    w.solo_b["click"].click()
    assert w.sep_job is None and not w._needs_parts(w.settings())
    assert before == gui.preview_settings(w.settings())
    assert "click" not in w.mix_visibility
    p = w.player
    sr = 44100
    song = np.full((sr, 2), .05, np.float32)
    clicks = [gui.rd.Click(i / 4, True, lane=lane) for i, lane in enumerate(("count", "metronome", "pause"))]
    base, bus, *_ = gui.rd.preview_mix(song, sr, clicks)
    p.src = base, {"click": (bus, 0)}
    p.loop_intro = np.full(24, .2, np.float32)
    p.loop_intro_pos = 0
    p.ticks = [(int(.9 * sr), np.full(5, .1, np.float32))]
    out = np.empty((sr + 24, 2), np.float32)
    p._fill(out, len(out), None, SimpleNamespace(output_underflow=False))
    assert not out[:, 1].any() and p.click_peak[0] > 0 and not p.click_peak[1]
    assert out[0, 0] == pytest.approx(.2 * 10 ** (-6 / 20) * p.volume)
    assert all(np.any(chunk) for chunk in np.split(out[24:, 0], 4))
    w.solo_b["click"].click()
    w.pans["click"].setValue(100)
    routed = p._mix_segment(base, p.src[1], 0, sr, [], False)
    np.testing.assert_array_equal(routed[:, 0], song[:, 0])
    assert not np.array_equal(routed[:, 1], song[:, 1])
    exported = gui.rd.render(song, sr, clicks, 0., volume_db=-6, click_pan=100)
    np.testing.assert_allclose(exported.pcm, routed, atol=1e-6)
    w.mutes[-1].click()
    np.testing.assert_array_equal(p._mix_segment(base, p.src[1], 0, sr, [], False), song)


def test_new_song_defaults_are_independent_of_restored_mix(wave_window, tmp_path, monkeypatch):
    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.current.key = "demo"
    factory = w.song_options()
    assert factory == {"speed": 100, "fill": True, "click_all": False, "count_enabled": True,
                       "part/click": 0, "pan/click": 0}
    panel = gui.SongPreferences(w)
    panel.speed.setValue(95)
    panel.pan.setValue(50)
    assert w.song_options() == factory
    panel.scope.group.button(1).click()
    panel.speed.setValue(88)
    panel.switches["click_all"].click()
    panel.gain.setValue(-3)
    panel.pan.setValue(-25)
    saved = w.song_options()
    w._flush_song()
    w._load_defaults()
    assert w.song_options() == {**factory, "speed": 95, "pan/click": 50}
    w._restore_song(w.current)
    assert saved == w.song_options() and w.player.click_pan == -25
    panel.scope.group.button(0).click()
    panel.copy.click()
    assert gui.song_defaults() == saved
    panel.presets[75].click()
    panel.scope.group.button(1).click()
    assert w.speed == 88
    panel.copy.click()
    assert w.speed == 75
    panel.deleteLater()


def test_mixer_reset_keeps_gains_and_output_mute(wave_window):
    w = wave_window
    w.guitar.setValue(-8)
    w.mutes[0].click()
    w.solo_b["vocals"].click()
    w.out_volume.setValue(43)
    w.speaker.click()
    w.mixer.findChild(gui.QPushButton, "clearMix").click()
    assert w.guitar.value() == -8 and not w.solo_b["vocals"].isChecked()
    assert w.speaker.isChecked() and w.player.volume == 0
    w.speaker.click()
    assert w.out_volume.value() == 43
    assert all(x.toolTip() for x in (*w.parts.values(), *w.meters.values(), *w.part_l.values()))


def test_header_output_is_stereo_before_limiting_and_does_not_change_export(wave_window):
    w = wave_window
    previous = w.settings().levels.copy()
    assert w.meters.keys() == w.parts.keys()
    assert not w.header.findChildren(gui.GainLabel)
    assert w.header.isAncestorOf(w.speaker) and w.header.isAncestorOf(w.output_meter)
    w.out_volume.setValue(50)
    assert w.out_volume.value() == 50 and w.player.volume == .5
    w.player.src = np.array([[-2.4, .4], [.1, -.5]], np.float32), {}
    out = np.empty((2, 2), np.float32)
    w.player._fill(out, 2, None, SimpleNamespace(output_underflow=False))
    assert w.player.master_peak == pytest.approx((1.2, .25))
    assert out[0, 0] == -1
    assert gui.stereo_peak(out[:, :1]) == (1., 1.)
    w.mixer.hide()
    w._show_peaks(1.)
    assert w.output_meter.level[0] > w.output_meter.level[1] > 0
    QTest.mouseClick(w.speaker, Qt.LeftButton)
    assert w.player.volume == 0 and w.out_pct.text() == "0%" and w.speaker.isChecked()
    assert w.settings().levels == previous
    QTest.mouseClick(w.speaker, Qt.LeftButton)
    assert w.out_volume.value() == 50 and w.player.volume == .5
    w.out_volume.setValue(0)
    assert w.speaker.isChecked()
    w.out_volume.setValue(77)
    assert not w.speaker.isChecked() and w.out_pct.text() == "77%"
    assert gui.output_volume() == .77 and w.settings().levels == previous


def test_compact_output_mute_keeps_the_header_still(wave_window):
    w = wave_window
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    w.resize(1024, 768)
    w.out_volume.setValue(100)
    # Drain the queued splitter resize before measuring changes caused by mute.
    QApplication.processEvents()
    QTest.qWait(40)
    QApplication.processEvents()
    widgets = (w.speaker, w.out_volume, w.out_pct, w.output_meter, w.wave)
    geometry = [widget.geometry() for widget in widgets]
    assert w.speaker.geometry().right() < w.out_volume.x()
    assert w.out_volume.geometry().right() < w.out_pct.x()
    for value in (0, 100):
        QTest.mouseClick(w.speaker, Qt.LeftButton)
        QTest.qWait(25)
        assert w.out_volume.value() == value
        assert [widget.geometry() for widget in widgets] == geometry


def test_speed_field_and_presets_keep_the_same_value(wave_window):
    w = wave_window
    w.speed_presets[85].click()
    assert w.speed == w.speed_spin.value() == 85
    w.speed_spin.setFocus()
    w.speed_spin.selectAll()
    QTest.keyClicks(w.speed_spin, "87")
    assert w.speed == 85
    QTest.keyClick(w.speed_spin, Qt.Key_Return)
    assert w.speed == 87 and w.settings().speed == .87
    assert not any(b.isChecked() for b in w.speed_presets.values())
    w.speed_presets[90].click()
    w.speed_presets[90].click()
    assert w.speed_presets[90].isChecked() and w.speed_spin.value() == 90


def test_click_switches_and_resets_are_independent(wave_window):
    w = wave_window
    w.fill_db.setValue(-8)
    w.click_db.setValue(-5)
    w.volume.setValue(-9)
    w.count_enabled.setChecked(False)
    assert not w.settings().count_enabled and not w.volume.isEnabled()
    w._reset_metro()
    assert w.click_db.value() == 0 and w.fill_db.value() == -8 and w.volume.value() == -9
    assert not w.count_enabled.isChecked()
    w.click_db.setValue(-3)
    w._reset_count()
    assert w.settings().count_enabled and w.volume.value() == 0
    assert w.fill_db.value() == -8 and w.click_db.value() == -3
    w.volume.setValue(-4)
    w._reset_pauses()
    assert w.fill_db.value() == 0 and w.volume.value() == -4 and w.click_db.value() == -3


def test_tempo_and_pattern(wave_window):
    w = wave_window
    w.count_enabled.setChecked(True)
    w.click_all.setChecked(True)
    w.bars_seg.set_value(1)
    w.style_seg.set_value("buildup")
    w._refresh()
    assert len(w.count_strip.levels) == 6
    points = w.count_strip.positions
    assert points[1] - points[0] == pytest.approx(2 * (points[-1] - points[-2]))
    w.count_enabled.setChecked(False)
    assert w.count_strip.positions == points and not w.count_strip.isEnabled()
    assert not any(c.lane == "count" for c in w.wave.clicks)
    w.bpm_spin.setValue(132.5)
    assert w.current.bpm == 132.5
    w._scale_bpm(.5)
    assert w.bpm_spin.value() == w.current.bpm == 66.25
    w.fill_build.group.button(1).click()
    assert w.settings().fill_build
    w.fill_build.group.button(0).click()
    assert not w.settings().fill_build


def test_save_sidebar_and_stage_channels(qt_app, tmp_path):
    import soundfile as sf
    from dataclasses import replace

    sr = 16000
    path = tmp_path / "Mix.wav"
    sf.write(path, np.full((sr * 4, 2), .1, np.float32), sr)
    beats = np.arange(0., 4., .5)
    track = gui.Track(path, analyze.Analysis(beats, beats[::4], 120., 0., 1., 1., 1., 4),
                      duration=4., sections=[tempo.Section(0., 120., "4/4", 0.)])
    track.bars = tempo.bars(track.sections, beats, 0., 4.)
    settings = gui.Settings("even", 1, "4/4", None, 0., fill=False)
    info = gui.io.probe(path)
    job = SimpleNamespace(report=lambda *_: None)

    def target(fmt, multi, split):
        fn = gui.multitrack_dir if multi else gui.target_path
        return fn(path, replace(settings, fmt=fmt, split=split), info)

    def dialog():
        d = gui.ExportDialog(None, target)
        d.show()
        QTest.qWait(15)
        return d

    for mode in (1, 0):
        d = dialog()
        d.modes.button(mode).click()
        d.fmt.set_value("wav")
        d._update()
        name = d.name_l.toolTip()
        assert name.endswith("_stage.wav" if mode else "_countin.wav")
        d.ok.click()
        assert d.choice() is None
        chosen = replace(settings, fmt=gui.export_format(), split=gui.pref_bool(gui.EXPORT_SPLIT, False))
        _, out, _, _ = gui.save_job(job, track, chosen, None)
        assert str(out) == name
        audio, rate = sf.read(out)
        assert rate == sr
        if mode:
            assert np.max(np.abs(audio[:2*sr, 0])) > .01
            assert np.max(np.abs(audio[:2*sr, 1])) < .001
            assert np.max(np.abs(audio[-sr:, 0])) < .001
            assert audio[-sr:, 1].mean() > .05
        else:
            np.testing.assert_allclose(audio[:, 0], audio[:, 1], atol=.001)
    d = dialog()
    d.modes.button(2).click()
    for box in d.boxes.values():
        box.setChecked(False)
    assert not d.ok.isEnabled()
    d.boxes[gui.EXPORT_TEMPO].setChecked(True)
    d.boxes[gui.EXPORT_CLICKWAV].setChecked(True)
    assert d.ok.isEnabled()
    d.ok.click()
    _, folder, _, _ = gui.export_job(job, track, settings, None, d.choice())
    assert str(folder) == d.name_l.toolTip()
    assert (folder / "tempo.mid").exists() and (folder / "click.wav").exists()
    d = dialog()
    assert d.modes.checkedId() == 2
    d.modes.button(1).click()
    d.reject()
    assert QSettings().value(gui.EXPORT_MODE) == "multi"


def test_fader_drag_and_panels(wave_window):
    w = wave_window
    w.resize(1280, 720)
    QTest.qWait(35)
    assert w.width() == 1280 and w.height() == 720
    assert len({(slider.mapTo(w, QPoint()).x(), slider.width())
                for slider in (w.volume, w.fill_db, w.threshold)}) == 1
    assert w.metro_card.isAncestorOf(w.click_db)
    assert w.console.horizontalScrollBar().maximum() == w.console.verticalScrollBar().maximum() == 0, _panel_sizes(w)
    assert all(widget.isVisible() for widget in (w.mixer, w.bpm_spin, w.count_voice, w.click_all, w.fill))
    fader = w.guitar
    assert fader.orientation() == Qt.Horizontal
    from PySide6.QtWidgets import QStyle, QStyleOptionSlider
    opt = QStyleOptionSlider()
    fader.initStyleOption(opt)
    pos = fader.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, fader).center()
    end = QPoint(1, pos.y())
    QTest.mousePress(fader, Qt.LeftButton, pos=pos)
    QTest.mouseMove(fader, end)
    QTest.mouseRelease(fader, Qt.LeftButton, pos=end)
    assert w.guitar.value() == gui.MUTE and w.mutes[0].isChecked()
    QTest.mouseDClick(fader, Qt.LeftButton, pos=end)
    assert fader.value() == 0 and not w.mutes[0].isChecked()


def test_quiet_stems_preserve_brief_entry_and_uncertain_audio():
    song = np.ones((10007, 2), dtype=np.float32)
    note = np.zeros_like(song)
    note[-7:] = [.25, -.25]
    assert gui.quiet_stems({"guitar": song, "piano": song * .0001, "bass": note}, 1000) == {"piano"}
    assert gui.quiet_stems({"guitar": song * 0, "piano": song * 0}, 1000) == set()
    assert gui.quiet_stems({}, 1000) == set()


def test_visibility_is_per_song_and_does_not_change_audio(wave_window, tmp_path, monkeypatch):
    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path)
    w.current.key = "quiet"
    w.fill_voice.setCurrentIndex(w.fill_voice.findData("stick"))
    w.fill_db.setValue(-8)
    w.fill_bars.set_value(2)
    w.guitar.setValue(-8)
    w.hidden_parts = {"piano", "guitar"}
    w._sync_channels()
    assert w.mix_rows["piano"].isHidden() and w.guitar.isVisible()
    levels = w.settings().levels
    assert w.stem_count.text() == "4 / 5"
    assert not w.channel_status["piano"].isHidden()
    assert w.channel_status["bass"].isHidden()
    w.mix_visibility["piano"].click()
    assert w.mix_rows["piano"].isVisible()
    w.mix_visibility["bass"].click()
    assert w.mix_rows["bass"].isHidden()
    assert w.settings().levels == levels
    w._save_song()
    assert songs.load("quiet")["channel_visibility"] == {"piano": True, "bass": False}
    w.channel_overrides.clear()
    w._restore_fill_sound(None, 0, None)
    w._restore_song(w.current)
    assert (w.settings().fill_voice, w.settings().fill_db, w.settings().fill_bars) == ("stick", -8, 2)
    assert w.mix_rows["piano"].isVisible() and w.mix_rows["bass"].isHidden()
    w._close_track()
    assert not w.channel_overrides and not w.hidden_parts
    assert all(a.isChecked() for a in w.mix_visibility.values())


def test_song_and_recording_cards_close_and_reset(wave_window):
    w = wave_window
    w.info = gui.io.AudioInfo(44100, 2, codec="flac", bits=16, duration=247,
                             tags={"artist": "Artist", "title": "Song", "album": "Album", "date": "2008-01-01"})
    w._show_file()
    QTest.qWait(30)
    assert w.title.parentWidget() is w.album_l.parentWidget()
    assert w.file_l.parentWidget() is not w.title.parentWidget()
    assert w.length_l.parentWidget() is w.file_l.parentWidget() is w.key_l.parentWidget().parentWidget()
    assert (w.subtitle.text(), w.title.text(), w.album_l.text()) == ("Artist", "Song", "Album · 2008")
    assert w.length_l.text() == "4:07" and w.format_l.text() == "FLAC"
    assert "16" in w.file_l.text() and "44.1" in w.file_l.text()
    buttons = (w.open_b, w.library_b, w.save_b, w.close_b)
    assert all(b.isVisible() and b.height() == w.open_b.height() for b in buttons)
    assert all(a.geometry().right() < b.x() for a, b in zip(buttons, buttons[1:]))
    QTest.mouseClick(w.close_b, Qt.LeftButton)
    assert w.current is None and w.stack.currentIndex() == 0
    assert w.close_b.isVisible() and not w.close_b.isEnabled()
    assert w.album_l.isHidden() and w.format_l.isHidden() and w.subtitle.isHidden()
    assert not w.file_l.toolTip() and not w.album_l.text()


def test_album_tint_keeps_title_legible_and_changes_with_cover(wave_window):
    from PySide6.QtGui import QColor, QImage
    from countin.theme import contrast

    w = wave_window
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    image = QImage(120, 120, QImage.Format_RGB32)
    backgrounds = set()
    for colour in ("#ff0022", "#00bbcc", "#808080"):
        image.fill(QColor(colour))
        w._set_artwork(w.current, image)
        QTest.qWait(10)
        bg = w.song_card.grab().toImage().pixelColor(w.song_card.width() - 8, 20)
        backgrounds.add(bg.name())
        assert bg.value() < 70
        for label in (w.subtitle, w.title, w.album_l):
            assert contrast(label.palette().windowText().color(), bg) >= 4.5
    assert len(backgrounds) == 3


def test_wave_tips_fit_when_text_and_available_space_change(wave_window, qt_app):
    w = wave_window
    w.setStyleSheet(gui.style_sheet(qt_app))
    wave, card = w.wave, w.wave.tips
    w.show_busy("Count-In", "", .5, "0:10", docked=True)
    w.tip_timer.stop()
    wave.setFixedSize(1120, 218)
    qt_app.processEvents()
    tips = [*gui.TIPS, *(gui.i18n.EN[t] for t in gui.TIPS)]
    for text in ["Home", "Home " * 17, *tips]:
        card.set(gui.keys(text), True)
        wave._place_overlay()
        qt_app.processEvents()
        assert card.isVisible(), text
        assert card.text.height() >= card.text.heightForWidth(card.text.width()), text
        assert 0 <= card.y() and card.geometry().bottom() < wave.height() - wave.RULER
        assert not card.geometry().intersects(wave.pill.geometry())
    wave.setFixedHeight(46)
    qt_app.processEvents()
    assert not card.isVisible() and card.text.text() in wave.pill.toolTip()
    wave.setFixedHeight(218)
    qt_app.processEvents()
    assert card.isVisible() and card.text.text() not in wave.pill.toolTip()


def test_compact_wave_and_first_beat_drag(wave_window):
    w = wave_window
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    wave = w.wave
    w._refresh()
    assert wave.t0 == w.current.t0
    wave.show_range(-1., 6.)
    for width, height in [(2056, 1290), (1280, 720), (2056, 1290)]:
        w.resize(width, height)
        QTest.qWait(50)
        assert w.size().toTuple() == (width, height)
        assert w.open_b.mapTo(w, QPoint()).x() < w.title.mapTo(w, QPoint()).x()
        assert w.title.mapTo(w, QPoint()).x() < w.out_volume.mapTo(w, QPoint()).x()
        assert w.tempo_card.x() == w.metro_card.x() and w.tempo_card.y() < w.metro_card.y()
        assert w.open_b.width() <= 140
        assert w.open_b.parentWidget().height() == w.out_volume.parentWidget().height()
        assert w.out_pct.x() > w.out_volume.geometry().right()
        for control in (w.style_seg, w.click_voice, w.fill_build):
            assert control.height() == control.group.button(0).height() + 4
        assert w.play_b.width() == (68 if width > 1500 else 44)
        icon = w.play_b.icon().pixmap(w.play_b.iconSize()).toImage()
        assert icon.pixelColor(icon.rect().center()).alpha() > 0
        assert w.preroll_cb.geometry().right() < w.count_enabled.x()
        assert w.console.verticalScrollBar().maximum() == 0, _panel_sizes(w)
        assert w.transport_strip.horizontalScrollBar().maximum() == 0
        if width > 1500:
            # Platform layout margins differ. The wave should occupy about a quarter of the window.
            assert .23 <= wave.height() / w.height() <= .25
    start = QPoint(round(wave.x_of(0.)), 11)
    end = QPoint(round(wave.x_of(1.)), 11)
    QTest.mousePress(wave, Qt.LeftButton, pos=start)
    QTest.mouseMove(wave, end)
    QTest.mouseRelease(wave, Qt.LeftButton, pos=end)
    assert w.current.t0 == pytest.approx(1., abs=.005)


def test_old_tall_mixer_returns_unused_height_to_waveform(wave_window):
    w = wave_window
    w.resize(2054, 1200)
    w.console.setMaximumHeight(650)
    w.editor_split.setSizes([400, 508])
    old = w.editor_split.saveState()
    w.console.setMaximumHeight(310)
    w.editor_split.restoreState(old)
    for width, height in [(2054, 1200), (1280, 720), (2054, 1200)]:
        w.resize(width, height)
        QTest.qWait(35)
        assert w.editor_split.sizes()[1] == w.console.height()
        assert w.console.geometry().bottom() + 1 == w.editor_split.height()


def test_transport_clock_reserves_sign_and_fixed_digits(wave_window):
    w = wave_window
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    for width, height in ((1280, 720), (2056, 1290)):
        w.resize(width, height)
        QTest.qWait(30)
        widths = []
        for seconds in (-3.81, 0., 1.11, 58.88):
            w.wave.cursor_t = seconds
            w._nav_changed()
            label = w.lcd_time
            assert label.text().strip() == gui.fmt_time(seconds)[:-1]
            assert label.alignment() & Qt.AlignHCenter
            metrics = label.fontMetrics()
            widths.append((metrics.horizontalAdvance(label.text()[0]), metrics.horizontalAdvance(label.text())))
        assert len(set(widths)) == 1


def test_transport_pulse_follows_meter_without_metronome(wave_window):
    w = wave_window
    w.count_enabled.setChecked(True)
    w.click_all.setChecked(False)
    w.current.sections = [tempo.Section(0., 120., "4/4", 0.), tempo.Section(2., 90., "6/8", 2., fixed=True)]
    w._regrid()
    for t, expected in [
        (-4. - .9 / w.sr, (4, 0, True)), (-.1 / w.sr, (4, 3, True)),
        (-1.99, (4, 0, True)), (-.1, (4, 3, True)), (0., (4, 0, False)),
        (1.99, (4, 3, False)), (2., (6, 0, False)), (2.25, (6, 1, False)),
        (3.3, (6, 5, False)), (3.34, (6, 0, False)),
    ]:
        w.wave.cursor_t = t
        w._nav_changed()
        assert w.lcd_pulse.state == expected
        assert w.pulse.state[1] == -1
    w.wave.cursor_t = w.current.duration
    w._nav_changed()
    assert w.lcd_pulse.state[1:] == (-1, False)
    assert w.lcd_bar.text() == "—"
    w.count_enabled.setChecked(False)
    w.wave.cursor_t = -.1
    w._nav_changed()
    assert w.lcd_pulse.state[1:] == (-1, False)


def test_switches_keep_controls_and_wave_in_place(wave_window):
    w = wave_window
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    switches = (w.count_enabled, w.click_all, w.fill)
    for toggle in switches:
        toggle.setChecked(True)
    w.click_db.setValue(-7)
    w.click_voice.group.button(1).click()
    assert w.settings().click_voice == "stick"
    w._refresh()

    def geometry():
        controls = (w.wave, w.wave.overview, w.play_b, w.lcd_time, w.lcd_bar, w.lcd_pulse, w.speed_spin, w.console,
                    w.count_strip, w.bpm_spin, w.volume, w.click_voice, w.click_db, w.threshold, *switches)
        return [(widget.mapTo(w, QPoint()), widget.size()) for widget in controls], w.wave.overview._span()

    for width, height in [(1280, 720), (2056, 1290)]:
        w.resize(width, height)
        # Resizing posts nested Qt layout requests. A single wait can finish
        # during the first paint, before the splitter gets its final height.
        before = geometry()
        stable = 0
        for _ in range(50):
            QTest.qWait(20)
            current = geometry()
            stable = stable + 1 if current == before and not w.fit_timer.isActive() else 0
            before = current
            if stable == 3:
                break
        else:
            pytest.fail("Editor layout did not settle after resize")
        for switch in (*switches, *reversed(switches)):
            QTest.mouseClick(switch, Qt.LeftButton)
            QTest.qWait(25)
            assert geometry() == before
            for panel, toggle in zip(w.click_panels, switches):
                assert toggle.isEnabled()
                for child in panel.findChildren(gui.QWidget, options=Qt.FindDirectChildrenOnly):
                    if child is not toggle:
                        assert child.isEnabled() == toggle.isChecked()
            assert w.settings().click_voice == "stick" and w.click_db.value() == -7
        assert all(toggle.isChecked() for toggle in switches)


@pytest.mark.parametrize("voice", ["beep", "cowbell", "hihat", "stick", "ping"])
def test_metronome_voice_restore(wave_window, voice):
    w = wave_window
    w.click_all.setChecked(True)
    w.click_voice.set_value(voice)
    assert w.settings().click_voice == voice
    w.click_voice.group.button(0).click()
    assert w.settings().click_voice == "hihat"

def test_practice_chords_colours_and_low_notes():
    from countin.core import practice

    job = gui.Job(lambda: None)
    sr = 8000
    t = np.arange(sr * 2) / sr

    def tone(*frequencies):
        return sum(.1 * np.sin(2 * np.pi * f * t) for f in frequencies).astype(np.float32)[:, None]

    for audio, label in [(tone(261.63, 329.63, 392.), "C"), (tone(220, 261.63, 329.63), "Am"),
                         (tone(146.83, 220), "D5"), (tone(220), "—"), (tone(0), "—")]:
        rows = practice.chords(job, audio, sr)
        assert practice.chord_label([k for at, k in rows if at <= 1.][-1]) == label
    assert practice.chord_label(12, 2) == "Dm"
    assert practice.guitar_floor(job, tone(73.42, 146.83), sr) == 38
    assert practice.guitar_floor(job, tone(0), sr) is None
    low, mid, high = [practice.bands(job, tone(freq), sr)[10] for freq in (100, 500, 3500)]
    assert low[2] > mid[2] and mid[1] > low[1] and high[0] > mid[0]


def test_playback_and_render_balance_and_comparison():
    from countin.core.stems import attenuate

    player = gui.Player()
    player.sr = 8000
    guitar = np.tile(np.array([.24, -.21], np.float32), (1024, 1))
    base = guitar + .05
    player.gains = {"guitar": .5}
    player.pans = {"guitar": 100}
    stems = {"guitar": (guitar, 0)}
    heard = player._segment(base, stems, 0, 1024, [])
    exported = attenuate(base, {"guitar": guitar}, {"guitar": 20 * np.log10(.5)}, player.pans)
    np.testing.assert_allclose(heard, exported, atol=1e-6)
    np.testing.assert_allclose(heard[:, 0], .05, atol=1e-6)
    player.solo = {"guitar"}
    player.original = True
    original = player._segment(base, stems, 0, 1024, [])
    np.testing.assert_allclose(original[48:], base[48:])
    player.original = False
    solo = player._segment(base, stems, 0, 1024, [])
    np.testing.assert_allclose(solo[48:, 0], 0)
    np.testing.assert_allclose(solo[48:, 1], guitar[48:, 1] * .5)
    assert player.pans["guitar"] == 100 and player.solo == {"guitar"}
    mono = base[:, :1]
    np.testing.assert_array_equal(attenuate(mono, {"guitar": mono}, {}, player.pans), mono)


def test_practice_editor_and_rehearsal(wave_window, tmp_path, monkeypatch, qt_app):
    from countin.core.zones import Bar
    from countin.practice_view import pulse_at
    from countin.waveform import section_color

    assert section_color("Verse 1") == section_color("Verse 2") != section_color("Chorus")
    assert pulse_at(Bar(0., 2., [0., 1.], "6/8"), 1.4) == (6, 4)
    w = wave_window
    w.current.key = "practice"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w._preset("guitar")
    assert w.guitar.value() == gui.MUTE and w.vocals.value() == 0
    w._preset(None)
    assert all(slider.value() == 0 for slider in w.parts.values())
    before = gui.preview_settings(w.settings())
    w.pans["guitar"].setValue(-70)
    w.ab.click()
    assert w.player.original and w.settings().pans == {"guitar": -70}
    assert before == gui.preview_settings(w.settings())
    w._save_song()
    w.pans["guitar"].setValue(0)
    w._restore_song(w.current)
    assert w.player.pans == {"guitar": -70}
    w._set_markers([(0., "Verse 1"), (10., "Chorus")])
    w.wave.set_playhead(1., snap=False)
    w._rehearse()
    qt_app.processEvents()
    assert w.stage_view.section.text() == "Verse 1" and "Chorus" in w.stage_view.upcoming.text()
    QTest.keyClick(w.stage_view, Qt.Key_Escape)
    assert not w.stage_view.isVisible()
    w.wave.cursor_t = 1.
    w.wave.playhead_layer.sync()
    assert not w.wave.playhead_layer.bar_rect.isEmpty()
    w.wave.cursor_t = None
    w.wave.playhead_layer.sync()
    assert w.wave.playhead_layer.bar_rect.isEmpty()
    w._practice_clear()
    assert not w.player.pans and not w.player.original


def test_chord_switch_follows_view_menu_and_cancels_analysis(wave_window, qt_app):
    w = wave_window
    w.conserve_resources = False
    action = w.views["chords"]
    dialog = gui.PrefsDialog(w)
    try:
        dialog.menu.button(1).click()
        dialog.show()
        qt_app.processEvents()
        switch = dialog.show_chords
        assert switch.isVisible() and not switch.isChecked()
        QTest.mouseClick(switch, Qt.LeftButton)
        assert action.isChecked() and not w.wave.chords.isHidden()
        task = w.practice_task
        assert task is not None and task.args[0] == "chords"
        QTest.mouseClick(switch, Qt.LeftButton)
        assert not action.isChecked() and w.wave.chords.isHidden()
        assert task.cancelled.is_set() and w.practice_task is None
        assert QSettings().value("view/chords", type=bool) is False
        action.trigger()
        assert switch.isChecked() and not w.wave.chords.isHidden()
        assert QSettings().value("view/chords", type=bool) is True
        action.trigger()
        assert not switch.isChecked() and w.wave.chords.isHidden()
    finally:
        dialog.close()
        dialog.pool.waitForDone()
        dialog.deleteLater()


def test_practice_menu_and_song_settings(wave_window, tmp_path, monkeypatch):
    from countin import studio
    w = wave_window
    w.current.key = "studio"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w._set_speed(135)
    w.player.eq = {"guitar":(-3,2,1)}
    w.train_step, w.train_limit, w.train_laps, w.train_rest = 3,130,5,2
    w._save_song()
    w.player.eq = {}
    w.train_limit = 100
    w._restore_song(w.current)
    assert w.settings().speed == 1.35
    assert w.settings().eq == {"guitar":(-3,2,1)}
    assert (w.train_step,w.train_limit,w.train_laps,w.train_rest)==(3,130,5,2)
    for fn in (studio.trainer, studio.equalizer, studio.routine, studio.library, studio.setlists, studio.journal):
        QTimer.singleShot(5, lambda: QApplication.activeModalWidget().reject())
        fn(w)


def test_group_tap_uses_highlighted_sections(wave_window,monkeypatch):
    w = wave_window
    w.current.sections = [tempo.Section(at,120.,"4/4",at) for at in (0,10,20,30)]
    w.tempo_span = (0,10)
    w.lane.selection = {1,2}
    spans=[]
    monkeypatch.setattr(w, "_tap_span", lambda t,span: spans.append(span))
    w._tap()
    assert spans==[(10,30)]
    w.lane.selection = {0,2}
    w._tap()
    assert len(spans)==1
    w.wave.sel = (4,6)
    w._tap()
    assert spans[-1]==(4,6)


def test_controls_and_studio_dialogs(wave_window, tmp_path, monkeypatch, qt_app):
    from countin import studio, controls, guitarmatch
    from countin.core import eqmatch
    w = wave_window
    w.current.key = "studio-controls"
    monkeypatch.setattr(songs, "folder",lambda:tmp_path)
    assert controls.pedal([0x91, 12, 67]) == (("Note",12),True)
    assert controls.pedal([0x91, 12, 0]) == (("Note",12),False)
    assert controls.pedal([0xb0, 25, 127]) == (("CC",25),True)
    assert controls.pedal([0xb0, 25, 0]) == (("CC",25),False)
    w.controls.apply({"slower":["Ctrl+Alt+8","CC",42]})
    w.controls.trigger("slower")
    assert w.speed==99
    controls.mini(w)
    qt_app.processEvents()
    assert w.mini_player.isVisible()
    w.mini_player.findChild(gui.QPushButton, "dialogClose").click()
    assert not w.mini_player.isVisible()
    w.parts["guitar"].setValue(-6)
    mix = studio.snapshot(w)
    w.parts["guitar"].setValue(-2)
    monkeypatch.setattr(w, "_request_parts",lambda: None)
    studio.apply_mix(w, mix)
    assert w.parts["guitar"].value()==-6
    ref = np.zeros_like(eqmatch.CENTERS)
    for fn in (lambda: studio.mixes(w),lambda: studio.changes(w),
               lambda: guitarmatch.graphic_dialog(w,(ref,ref,None),44100)):
        QTimer.singleShot(10, lambda: QApplication.activeModalWidget().reject())
        fn()


def test_practice_eq_keeps_edits_between_channels_and_cancels(wave_window, monkeypatch):
    from PySide6.QtWidgets import QButtonGroup, QSlider
    from countin import studio

    w = wave_window
    w.sr = 44100
    monkeypatch.setattr(w, "_request_parts", lambda: None)
    assert "tuning" not in w.views
    from PySide6.QtGui import QAction
    trainer = next(a for a in w.findChildren(QAction) if a.text() == gui._("Настроить тренажёр…"))
    assert trainer.menuRole() == QAction.NoRole

    readings = []

    def adjust(accept):
        from PySide6.QtWidgets import QLabel
        d = QApplication.activeModalWidget()
        try:
            group = d.findChild(QButtonGroup)
            sliders = d.findChildren(QSlider)
            sliders[0].setValue(3)
            group.button(1).click()
            sliders[2].setValue(-4)
            group.button(0).click()
            readings.append([label.text() for label in d.findChildren(QLabel, "reading")])
        finally:
            d.accept() if accept else d.reject()

    QTimer.singleShot(15, lambda: adjust(False))
    studio.equalizer(w)
    assert w.player.eq == {}
    QTimer.singleShot(15, lambda: adjust(True))
    studio.equalizer(w)
    assert w.player.eq == {"guitar": (3,0,0), "vocals": (0,0,-4)}
    assert readings == [["+3", "0", "0"]] * 2


def test_practice_selection_toolbar_tracks_wave(wave_window):
    from PySide6.QtWidgets import QPushButton

    w = wave_window
    w.resize(1280,720)
    QTest.qWait(100)
    w.wave.sel = 2., 6.
    w._span_selected(False)
    assert w.quick_actions.isVisible()
    assert w.wave.rect().contains(w.quick_actions.geometry())
    clear = next(b for b in w.quick_actions.findChildren(QPushButton) if b.text() == "×")
    clear.click()
    assert w.wave.sel is None and w.quick_actions.isHidden()


def test_routine_restore(wave_window,monkeypatch,tmp_path):
    w = wave_window
    monkeypatch.setattr(songs,"folder",lambda:tmp_path)
    w.current.key = "routine"
    w.loop,w.loop_rate,w.loop_on = (0.,4.), .9, False
    before = w._edit_state()
    w.routine_saved = (*w._stored_loop(),False)
    w.routine = [(10.,13.,75),(10.,13.,80)]
    def play(*args,**kwargs):
        w.want_play = True
    monkeypatch.setattr(w,"_play_at",play)
    w._routine_step()
    assert w.loop == (10.,13.) and w.loop_rate == .75
    assert w._edit_state() == before
    w._save_song()
    w._stop()
    assert w.loop == (0.,4.) and w.loop_rate == .9 and not w.loop_on
    assert not w.routine and not w.routine_saved
    w._restore_song(w.current)
    assert w.loop == (0.,4.)


def test_trainer_button_configures_starts_edits_and_stops(wave_window, qt_app, monkeypatch):
    from PySide6.QtWidgets import QSpinBox, QPushButton
    w = wave_window
    starts = []
    monkeypatch.setattr(w, "_play_at", lambda start, preroll: starts.append((start, preroll)))
    monkeypatch.setattr(w, "_restart_preview", lambda: None)
    dialogs = []

    def click(command, speed=None):
        def respond():
            d = qt_app.activeModalWidget()
            if d is None:
                return
            fields = d.findChildren(QSpinBox)
            dialogs.append((d.windowTitle(), fields[0].value()))
            if speed is not None:
                fields[0].setValue(speed)
            button = next((b for b in d.findChildren(QPushButton) if b.text() == gui._(command)), None)
            if button:
                button.click()
            else:
                d.reject()

        before = len(dialogs)
        QTimer.singleShot(0, respond)
        QTest.mouseClick(w.trainer_b, Qt.LeftButton)
        assert len(dialogs) == before + 1 and dialogs[-1][0] == gui._("Тренажёр скорости")

    click("Закрыть")
    assert not w.trainer_b.isChecked() and not starts and w.loop is None
    w.loop, w.loop_rate = (1., 4.), .7
    click("Закрыть")
    assert dialogs[-1][1] == 70
    w.wave.sel = (5., 9.)
    click("Начать", 85)
    assert dialogs[-1][1] == 100
    assert w.loop == (5., 9.) and w.loop_on and starts == [(5., True)]
    assert w.trainer_a.isChecked() and w.trainer_b.isChecked()
    assert w.trainer_b.text() == "85 → 100%"
    w._advance_trainer()
    assert w.trainer_b.text() == "90 → 100%"
    click("Закрыть")
    assert w.trainer_b.isChecked() and w.trainer_steps == 1 and len(starts) == 1
    click("Применить", 80)
    assert w.loop_rate == .8 and len(starts) == 2 and w.trainer_steps == 0
    click("Остановить тренировку")
    assert not w.trainer_a.isChecked() and not w.trainer_b.isChecked() and not w.loop_on
    assert w.loop == (5., 9.) and w.trainer_b.text() == gui._("Тренажёр")
    w.wave.sel = w.loop = w.loop_rate = None
    click("Начать")
    assert w.loop == (0., w.current.duration) and starts[-1] == (0., True)
    w._remove_current_loop()
    assert not w.trainer_a.isChecked() and not w.trainer_b.isChecked()


def test_activity_only_reports_work(wave_window, qt_app):
    w = wave_window
    w.ready_preview = object()
    try:
        w._activity()
        assert not w.activity.text()
        w.play_start = 0.
        w._activity()
        assert not w.activity.text()
        before = w.version_l.geometry()
        w.practice_task = gui.Job(lambda job: None, stage=gui._("Анализ для репетиции"))
        w._activity()
        qt_app.processEvents()
        assert w.activity.text() and w.version_l.geometry() == before
        w.practice_task = None
        w._activity()
        assert not w.activity.text()
    finally:
        w.play_start = w.ready_preview = w.practice_task = None


def test_prefetch_next_speed(wave_window,qt_app):
    w = wave_window
    w.sr = 44100
    w.pcm = np.zeros((45*w.sr,2),np.float32)
    w.loop_on, w.loop, w.loop_rate = True, (3.,5.), .85
    w.trainer_a.setChecked(True)
    w.conserve_resources=True
    w.ready_preview=SimpleNamespace(starter=False)
    w.play_start=0.
    try:
        w._prefetch_next()
        assert w.prefetch is None
        w.conserve_resources=False
        w._prefetch_next()
        assert w.prefetch is not None
        assert w.preview_pool.waitForDone(8000)
        qt_app.processEvents()
        assert w.prefetch is None
        entries=w.preview_audio["loops"]
        assert len(entries)==1
        assert next(iter(entries))[8][0].speed == pytest.approx(.9)
    finally:
        w.play_start=w.ready_preview=None


def test_library_unifies_imports_and_recent_without_music_key(wave_window, tmp_path, monkeypatch):
    from countin import library, studio
    from countin.core import io

    w = wave_window
    root = tmp_path / "imports"
    root.mkdir()
    monkeypatch.setattr(songs, "imports_dir", lambda: root)
    monkeypatch.setattr(studio, "artwork", lambda p: tmp_path / "cache" / (Path(p).name + ".jpg"))
    track = root / "Example - 01234567.flac"
    copy = root / "Example - abcdef01.flac"
    local = tmp_path / "recent.mp3"
    audio = np.zeros((44100, 2), dtype=np.float32)
    info = io.AudioInfo(44100, 2, codec="flac", bits=24)
    io.encode(audio, info, track)
    copy.write_bytes(track.read_bytes())
    io.encode(audio, info, local)
    (root / "loading.part").write_bytes(b"unfinished")
    QSettings().setValue(gui.RECENT_KEY, [str(local), str(track)])
    studio.save("library", {str(track): {"position": 0.5, "star": True, "bpm": 120}})
    calls = []
    probe = io.probe

    def record(path, **kwargs):
        calls.append(path)
        return probe(path, **kwargs)

    monkeypatch.setattr(io, "probe", record)

    def show():
        d = library.LibraryDialog(w)
        d.show()
        for _i in range(500):
            QTest.qWait(10)
            if d.grid.count() == 2 and all(data.get("codec") for data in d.files.values()):
                return d
        pytest.fail("library scan failed")

    assert not w.music_token and w.library_b.isEnabled()
    d = show()
    assert set(calls) == {local, track}
    assert d.files[str(track)]["copies"] == [str(copy)]
    d.modes.button(4).click()
    assert d.grid.item(0).data(Qt.UserRole) == str(local)
    d.sort.setCurrentIndex(3)
    assert d.grid.item(0).data(Qt.UserRole) == str(track)
    d.modes.button(5).click()
    assert d.grid.count() == 1 and d.paths() == [str(track)]
    assert "FLAC" in d.details.text() and "24" in d.details.text() and "44.1" in d.details.text()
    assert d.resume.isEnabled() and d.star.isEnabled()
    d.study.click()
    d.modes.button(2).click()
    assert d.paths() == [str(track)]
    d.reject()
    calls.clear()
    d = show()
    assert not calls
    assert d.data(str(track))["star"] and d.data(str(track))["status"] == 2
    assert copy.exists()
    d.modes.button(5).click()
    d.star.click()
    d.done_b.click()
    d.reject()
    # Opening the second file makes it the representative of the same card.
    QSettings().setValue(gui.RECENT_KEY, [str(copy), str(local), str(track)])
    d = show()
    assert d.files[str(copy)]["copies"] == [str(track)]
    marks = studio.stored("library", {})
    for path in (str(track), str(copy)):
        assert marks[path]["star"] is False and marks[path]["status"] == 3
    assert "position" not in marks[str(copy)]
    assert not d.data(str(copy))["star"] and d.data(str(copy))["status"] == 3
    d.reject()
    calls.clear()
    io.encode(audio[:22050], info, local)
    d = show()
    assert calls == [local]
    d.reject()


@pytest.mark.parametrize("width,height,expected", [(1024, 768, (512, 384)), (180, 240, (180, 240))])
def test_upgrade_library_thumbnail_once(qt_app, tmp_path, monkeypatch, width, height, expected):
    from PySide6.QtGui import QImage
    from countin import library, studio
    from countin.core import io

    path = tmp_path / "track.flac"
    io.encode(np.zeros((4410, 2), np.float32), io.AudioInfo(44100, 2, codec="flac", bits=16), path)
    # Insert a FLAC PICTURE block after STREAMINFO, using a real JPEG and the bundled probe.
    art = QImage(width, height, QImage.Format_RGB32)
    art.fill(Qt.red)
    source = tmp_path / "source.jpg"
    assert art.save(str(source))
    jpeg = source.read_bytes()
    picture = (struct.pack(">II", 3, 10) + b"image/jpeg"
               + struct.pack(">6I", 0, width, height, 24, 0, len(jpeg)) + jpeg)
    raw = path.read_bytes()
    assert raw[:5] == b"fLaC\x00"
    path.write_bytes(raw[:42] + b"\x06" + len(picture).to_bytes(3, "big") + picture + raw[42:])
    cache = tmp_path / "cover.jpg"
    monkeypatch.setattr(studio, "artwork", lambda p: cache)
    info = io.probe(path)
    assert info.cover_stream is not None
    revision = library.source_revision(path)
    library.cache_metadata(path, revision, library.metadata(info))
    old = QImage(240, 240, QImage.Format_RGB32)
    old.fill(Qt.blue)
    assert old.save(str(cache))
    batch = []
    job = gui.Job(library.scan, [path], tmp_path / "imports")
    job.signals.decoded.connect(batch.append)
    job.signals.done.connect(batch.append)
    job.run()
    assert any(str(path) in changes for changes, imported in batch if imported is None)
    result = QImage(str(cache))
    assert result.size().toTuple() == expected and result.pixelColor(0, 0).red() > 240
    assert library.scan(gui.Job(library.scan), [path], tmp_path / "imports") == ({}, None)


def test_card_keeps_detail_when_moved_to_retina(qt_app, tmp_path):
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QIcon, QImage, QPainter
    from countin import library

    # One source pixel per Retina pixel. Scaling to 1x first loses the stripes.
    art = QImage(212, 212, QImage.Format_RGB32)
    art.fill(Qt.white)
    with QPainter(art) as painter:
        for x in range(0, 212, 2):
            painter.drawLine(x, 0, x, 211)
    source = tmp_path / "art.png"
    assert art.save(str(source))
    icon = QIcon(str(source))
    for dpr in (1., 1.25, 1.5, 2.):
        target = QImage(212, 212, QImage.Format_RGB32)
        target.setDevicePixelRatio(dpr)
        with QPainter(target) as painter:
            library.paint_cover(painter, QRect(0, 0, 106, 106), icon)
    assert target.pixelColor(100, 100).red() == 0
    assert target.pixelColor(101, 100).red() == 255


def test_recent_cards_fit_and_more_opens_recent(wave_window, tmp_path, monkeypatch):
    from countin import library, studio
    from countin.core import io

    w = wave_window
    monkeypatch.setattr(songs, "imports_dir", lambda: tmp_path / "imports")
    monkeypatch.setattr(studio, "artwork", lambda p: tmp_path / (Path(p).name + ".jpg"))
    paths = []
    for i in reversed(range(8)):
        path = tmp_path / f"Track {i}.flac"
        path.write_bytes(bytes(i + 1))
        info = io.AudioInfo(44100, 2, codec="flac", bits=16)
        library.cache_metadata(path, library.source_revision(path), library.metadata(info))
        paths.append(str(path))
    QSettings().setValue(gui.RECENT_KEY, paths)
    w.stack.setCurrentIndex(0)
    w._show_recent()
    w.library_index.start()
    row = w.recent_box
    grid = row.grid
    for _i in range(100):
        QTest.qWait(10)
        if w.library_index.job is None:
            break
    assert grid.count() == 8 and "44.1" in grid.item(0).text()
    assert [grid.item(i).data(Qt.UserRole) for i in range(8)] == paths
    for width in (1000, 1650, 920):
        row.setFixedWidth(width)
        QTest.qWait(30)
        shown = [grid.visualItemRect(grid.item(i)) for i in range(8) if not grid.item(i).isHidden()]
        assert row.more.isVisible() == (width < 8 * grid.gridSize().width())
        assert len(shown) == (8 if not row.more.isVisible() else (width-52)//grid.gridSize().width())
        assert all(not rect.isEmpty() and grid.viewport().rect().contains(rect) for rect in shown)
        assert grid.horizontalScrollBar().maximum() == 0

    tabs = []

    def close():
        dialog = QApplication.activeModalWidget()
        tabs.append(dialog.modes.checkedId())
        dialog.reject()

    QTimer.singleShot(30, close)
    row.more.click()
    assert tabs == [4]
    opened = []
    monkeypatch.setattr(w, "open_files", opened.append)
    QTest.mouseClick(grid.viewport(), Qt.LeftButton, pos=grid.visualItemRect(grid.item(1)).center())
    assert opened == [[Path(paths[1])]]


@pytest.mark.parametrize("kind", ["library", "pause", "report", "scale", "assets"])
def test_dialog_close_is_on_left_and_rejects(wave_window, tmp_path, monkeypatch, kind):
    from countin import library

    w = wave_window
    monkeypatch.setattr(songs, "imports_dir", lambda: tmp_path)
    dialog = {
        "library": lambda: library.LibraryDialog(w),
        "pause": lambda: gui.ZoneDialog(w, 0., 3., 120., 4),
        "report": lambda: gui.ReportDialog(w),
        "scale": lambda: gui.ScaleDialog(w),
        "assets": lambda: gui.AssetsDialog(w, "analysis"),
    }[kind]()
    dialog.show()
    QTest.qWait(20)
    close = dialog.findChild(gui.QPushButton, "dialogClose")
    assert close.isVisible() and close.isEnabled() and close.text() == gui._("Закрыть")
    assert close.x() < 32 and close.y() + close.height() > dialog.height() - 32
    if kind == "library":
        assert close.geometry().right() < dialog.star.x() and not dialog.load.isEnabled()
    results = []
    dialog.finished.connect(results.append)
    QTest.mouseClick(close, Qt.LeftButton)
    assert results == [gui.QDialog.Rejected] and not dialog.isVisible()


def test_library_tile_and_menu_open_same_dialog(wave_window, tmp_path, monkeypatch):
    from countin import library

    w = wave_window
    monkeypatch.setattr(songs, "imports_dir", lambda: tmp_path)
    dialogs = []

    def close():
        dialog = QApplication.activeModalWidget()
        dialogs.append(isinstance(dialog, library.LibraryDialog))
        dialog.reject()

    for action in (w.library_b.click, w.library_a.trigger):
        QTimer.singleShot(20, close)
        action()
    assert dialogs == [True, True]
