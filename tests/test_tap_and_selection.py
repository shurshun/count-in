from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QPoint, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu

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
        assert not dialog.findChildren(gui.QListWidget)
        buttons = dialog.findChildren(gui.QPushButton)
        assert len(buttons) == 2
        cancel = next(b for b in buttons if b.isDefault())
        assert cancel.text() == gui._("Отмена")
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
    buttons = (w.open_b, w.downloads_b, w.save_b, w.close_b)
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
        QTest.qWait(80)
        before = geometry()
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
