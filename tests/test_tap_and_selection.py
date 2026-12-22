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


def test_first_attack_action_cancel_undo_and_restore(wave_window, tmp_path, monkeypatch):
    w = wave_window
    t = w.current
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    t.key = "intro"
    t.analysis.first_downbeat = t.t0 = .047
    t.analysis.beats += .047
    t.sections = t.proposed = [tempo.Section(0., 120., "4/4", t.t0)]
    t.proposed_bars = tempo.bars(t.sections, t.analysis.beats, t.t0, t.duration)
    t.edits = (timeline.Edit(12., 14., .9),)
    w.pcm[:36] = .04
    w.pcm[36:120] = .25
    w._regrid()
    original = w.pcm.copy()
    before = w.wave.sel, w.wave.v0, w.wave.v1
    for choice in (gui.QMessageBox.Cancel, gui.QMessageBox.Yes):
        def answer():
            dialog = QApplication.activeModalWidget()
            dialog.button(choice).click()
        QTimer.singleShot(0, answer)
        w.attack_trim.trigger()
        if choice == gui.QMessageBox.Cancel:
            assert before == (w.wave.sel, w.wave.v0, w.wave.v1)
            assert t.t0 == .047 and len(t.edits) == 1
    first = t.t0
    assert .034 <= first <= .038
    assert t.edits[0].end == pytest.approx(first - .002)
    assert w.wave.t0 == first == t.bars[0].beats[0]
    assert t.bars[1:] == t.proposed_bars[1:]
    assert t.proposed_bars[0].beats[0] == .047
    w._save_song()
    w._undo()
    assert t.t0 == .047 and t.edits == (timeline.Edit(12., 14., .9),)
    w._restore_song(t)
    w._regrid()
    assert t.t0 == first and len(t.edits) == 2 and t.bars[0].start == first
    assert np.array_equal(w.pcm, original)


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

    def use_wave_menu(label, percent, via_badge=False):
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
        if via_badge:
            QTest.mouseClick(w.wave.loop_badge, Qt.LeftButton)
        else:
            QTest.mouseClick(w.wave, Qt.RightButton, pos=QPoint(round(w.wave.x_of(6.)), (w.wave.height() - w.wave.RULER) // 2))
        assert gui._("Текущая петля · {speed}% · повтор выключен", speed=percent) in found
        assert gui._(label) in found

    use_wave_menu("Скорость текущей петли…", 90)
    w._flush_song()
    w._restore_song(track)
    assert w.wave.loop == (4.0, 8.0, False)
    def layout():
        QTest.qWait(50)
        return w.wave.mapTo(w, QPoint()), w.wave.size(), w.console.geometry(), w.editor_split.sizes()

    before = layout()
    badge = w.wave.loop_badge
    assert badge.isVisible() and not badge.isChecked()
    assert abs(badge.geometry().center().x() - w.wave.x_of(6.)) < 2
    use_wave_menu("Включить повтор", 80, via_badge=True)
    assert layout() == before and badge.isChecked()
    clock = gui.edit_clock(track, w._playback_settings())
    assert clock.output_at(8.) - clock.output_at(4.) == pytest.approx(5.)
    assert w.speed == 90
    w.loop_b.click()

    use_wave_menu("Удалить текущую петлю", 80)
    assert layout() == before and not badge.isVisible()
    w._flush_song()
    saved = songs.load(track.key)
    assert saved["loop"] is saved["loop_rate"] is None
    assert saved["saved_loops"] == [named]
    w._restore_song(track)
    assert w.wave.loop is None and w.loop_b.isEnabled() and not w.loop_b.isChecked()
    w.wave.sel = None
    w.loop_b.click()
    assert w.selection_b.isChecked() and not w.loop_b.isChecked()
    w.wave.sel = (4., 8.)
    monkeypatch.setattr(w, "_play_at", lambda *_a, **_kw: None)
    w.loop_b.click()
    assert w.loop == (4., 8.) and w.loop_on and w.loop_b.isChecked()
    w._transport_loop()
    assert not w.loop_on and not w.loop_b.isChecked()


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


def _displayed_db(slider):
    from PySide6.QtWidgets import QStyleOptionSlider
    option = QStyleOptionSlider()
    slider.initStyleOption(option)
    return option.sliderPosition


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
    assert guitar.level == guitar.held == (0, 0)
    assert _displayed_db(w.guitar) == gui.MUTE
    assert w.part_l["guitar"].text() == "−∞" + gui._(" дБ")
    guitar.show_level((.8, .5), 1.05)
    assert guitar.level == guitar.held == (0, 0)
    w._show_peaks(1.1)
    assert guitar.level == guitar.held == (0, 0)
    w.mutes[0].click()
    assert _displayed_db(w.guitar) == w.guitar.value() == -6
    assert w.part_l["guitar"].text() == "-6" + gui._(" дБ")
    w.solo_b["guitar"].click()
    assert _displayed_db(w.vocals) == 0 and w.mix_rows["vocals"].graphicsEffect()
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
    assert edit.isHidden() and w.guitar.value() == -7 and w.player.gains["guitar"] == 0
    w.mutes[0].click()
    assert w.guitar.value() == -7
    w.mutes[0].click()
    QTest.mouseClick(label, Qt.LeftButton)
    QTest.keyClicks(edit, "-12")
    QTest.keyClick(edit, Qt.Key_Return)
    assert not w.mutes[0].isChecked() and w.guitar.value() == -12
    assert w.player.gains["guitar"] == pytest.approx(10**(-12/20))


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


def test_pause_even_default_and_explicit_override(wave_window, tmp_path, monkeypatch):
    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    s = QSettings()
    s.setValue("fill/buildup", True)
    w._load_defaults()
    assert w.fill_build.value() is False
    s.setValue("defaults/style", "buildup")
    assert gui.default_pause_build() is True
    s.setValue(gui.FILL_BUILD_KEY, False)
    assert gui.default_pause_build() is False
    w.current.key = "explicit"
    assert w.style_seg.value() == "buildup"
    w.fill_build.group.button(1).click()
    assert w.fill_build.value() is True
    w._flush_song()
    w._load_defaults()
    assert w.fill_build.value() is False
    w._restore_song(w.current)
    assert w.fill_build.value() is True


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


def test_mixer_switches_and_persistence(wave_window, tmp_path, monkeypatch):
    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.current.key = "mixer"
    w.stem_cache = (0, {k:w.pcm for k, *_ in gui.PARTS})
    m, s = w.mute_b, w.solo_b
    for k in w.parts:
        w.parts[k].setValue(-7)
        m[k].click()
        assert w.parts[k].value() == -7 and w.player.gains[k] == 0
        assert _displayed_db(w.parts[k]) == gui.MUTE
        w.parts[k].setValue(-8)
        assert m[k].isChecked() and w.player.gains[k] == 0
        s[k].click()
        assert not m[k].isChecked() and k in w.player.solo
        assert _displayed_db(w.parts[k]) == -8
        assert w.player.gains[k] == pytest.approx(10**(-8/20))
    assert w.player.solo == set(w.parts)
    for k in w.parts:
        m[k].click()
        assert not s[k].isChecked() and w.player.gains[k] == 0
    assert not w.player.solo
    assert set(w.settings().levels.values()) == {-np.inf} and w.settings().click_bus_db == -np.inf
    w._clear_mixer()
    s["vocals"].click()
    s["drums"].click()
    QTest.mouseClick(s["bass"], Qt.LeftButton, Qt.ShiftModifier)
    assert w.player.solo == {"bass"} and w.mix_rows["vocals"].graphicsEffect()
    QTest.mouseClick(m["guitar"], Qt.LeftButton, Qt.ShiftModifier)
    assert not w.player.solo and w._muted_parts() == w.parts.keys() - {"guitar"}
    assert w.mix_rows["vocals"].graphicsEffect() is None
    s["guitar"].click()
    mix = gui.studio.snapshot(w)
    w._save_song()
    w._clear_mixer()
    w.parts["click"].setValue(3)
    w._restore_song(w.current)
    assert w._muted_parts() == w.parts.keys() - {"guitar"} and not w.player.solo
    assert w.parts["click"].value() == -8
    assert _displayed_db(w.parts["click"]) == gui.MUTE
    w._clear_mixer()
    assert all(_displayed_db(f) == -8 for f in w.parts.values())
    gui.studio.apply_mix(w, mix)
    assert w.player.solo == {"guitar"} and w._muted_parts() == w.parts.keys() - {"guitar"}
    gui.studio.apply_mix(w, dict(levels={"guitar":gui.MUTE}, pans={}, solos=["guitar"], before_mute=[-11]))
    assert not w.player.solo and w._muted_parts() == {"guitar"}
    w._clear_mixer()
    assert w.guitar.value() == -11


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
    assert list(w.speed_presets) == [75, 80, 85, 90, 95, 100]
    _press(w.speed_presets[80])
    assert w.speed_spin.value() == 80 and w.settings().speed == .80
    _press(w.speed_presets[95])
    assert w.speed_spin.value() == 95 and w.settings().speed == .95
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


def _press(button):
    assert button.isVisible() and button.isEnabled(), (button.text(), button.toolTip())
    QTest.mouseClick(button, Qt.LeftButton)


def _button(parent, label):
    name = gui._(label)
    matches = [b for b in parent.findChildren(gui.QPushButton) if b.isVisible()
               and name in (b.text(), b.accessibleName(), b.toolTip())]
    assert len(matches) == 1, (name, matches)
    return matches[0]


def _modal(click, inspect):
    visited = []

    def respond():
        dialog = QApplication.activeModalWidget()
        if dialog is None:
            return
        try:
            inspect(dialog)
            visited.append(dialog.windowTitle())
        finally:
            if dialog.isVisible():
                dialog.reject()

    timer = QTimer(singleShot=True)
    timer.timeout.connect(respond)
    timer.start(10)
    try:
        click()
    finally:
        timer.stop()
    assert len(visited) == 1


def test_play_button_audio_and_stop(qt_app, tmp_path):
    from countin import smoke
    if gui.tone.native is None:
        pytest.skip("Requires the Rust extension built in the desktop CI job")
    w = gui.Window()
    try:
        smoke.exercise(qt_app, w, tmp_path)
    finally:
        w.close()
        w.deleteLater()


@pytest.fixture
def transport_window(wave_window):
    from countin import audio_devices
    if gui.tone.native is None:
        pytest.skip("Requires the Rust extension built in the desktop CI job")
    w = wave_window
    w.sr = 48000
    w.pcm = np.tile(np.array([[.05, -.05]], dtype="f"), (45*w.sr, 1))
    audio_devices.Route(output="Test · System", buffer=256).save()
    return w


def test_live_metronome_voice_and_gap_follow_waveform(transport_window, qt_app):
    from PySide6.QtWidgets import QCheckBox, QPushButton, QSpinBox
    from countin import smoke

    w = transport_window
    w.pcm.fill(0)
    w.fill.setChecked(False)
    w.count_enabled.setChecked(False)
    w.click_all.setChecked(True)
    _press(w.click_voice.group.button(1))
    w.wave.show_range(0., 6.)

    def settle():
        for _ in range(300):
            QTest.qWait(10)
            if w.play_start is not None and not (w.click_job or w.preview_task or w.want_play):
                QTest.qWait(35)  # Let the native control timer publish the new mix.
                return
        pytest.fail(w.status.text())

    def apply_gap():
        dialog = qt_app.activeModalWidget()
        dialog.findChildren(QCheckBox)[0].click()
        for spin in dialog.findChildren(QSpinBox):
            spin.setValue(1)
        dialog.findChild(QPushButton, "go").click()

    def marker_at(seconds):
        grid = w.wave._grid[1].toImage()
        dpr = grid.devicePixelRatio()
        return grid.pixelColor(round(w.wave.x_of(seconds) * dpr), round(32 * dpr)).alpha()

    with smoke.test_output() as output:
        _press(w.play_b)
        settle()
        stream = output.current

        def through(seconds):
            start = w.player.pos
            n = (round(seconds * w.sr) - start + stream.blocksize - 1) // stream.blocksize
            data = np.concatenate([stream.read() for _ in range(n)])[:, 0]
            assert output.current is stream and w.player.pos == start + len(data)
            return data

        assert np.any(through(.25)) and marker_at(2.5) == 255
        pos = w.player.pos
        _press(w.click_voice.group.button(0))
        _press(w.click_voice.group.button(2))
        settle()
        assert w.player.pos == pos
        hit = gui.rd.voice_samples("cowbell", w.sr)[1]
        offset = w.sr // 2 - pos
        actual = through(.9)[offset:offset + len(hit)]
        assert np.corrcoef(actual, hit)[0, 1] > .999

        for enabled in (True, False):
            pos = w.player.pos
            QTimer.singleShot(10, apply_gap)
            _press(w.gap_b)
            settle()
            assert w.player.pos == pos and bool(w.gap) == enabled
            assert w.wave.clicks == w.ready_preview.sound[2]
            assert marker_at(4.5) == 255
            assert (marker_at(2.5) < 255) == enabled
            audio = through(2.8 if enabled else 3.8)
            assert bool(np.any(audio[-int(.4 * w.sr):])) != enabled
        _press(w.play_b)


def test_tempo_warning_jumps_to_count_and_grid_without_seeking_active_audio(transport_window, qt_app):
    from countin import smoke
    w = transport_window
    t = w.current
    w.count_enabled.setChecked(True)
    w.bars_seg.set_value(2)
    t.proposed, t.proposed_bars = t.sections, t.bars
    t.sections = [t.sections[0], tempo.Section(10., 110., "4/4", 10., fixed=True)]
    w.note_text.setText(gui._("детектор не уверен, проверьте маркер «1» на слух"))
    w._regrid()
    w._refresh()
    w.wave.show_range(20., 30.)
    before = (t.sections.copy(), t.t0, t.edits, t.bars.copy())
    menu = w.beat_note.menu()
    assert w.grid_rows and not w.grid_comparison.toPlainText()
    menu.popup(w.beat_note.mapToGlobal(w.beat_note.rect().bottomLeft()))
    qt_app.processEvents()
    _press(w.show_first_b)
    assert not menu.isVisible()
    assert w.wave.v0 < w.wave.play_t == w.wave.first_click() < 0 < w.wave.v1
    with smoke.test_output() as output:
        _press(w.play_b)
        for _ in range(300):
            if w.play_start is not None:
                break
            QTest.qWait(10)
        assert w.play_start is not None
        active = output.current
        assert any(np.abs(active.read()).max() > .001 for _ in range(120))
        menu.popup(w.beat_note.mapToGlobal(w.beat_note.rect().bottomLeft()))
        qt_app.processEvents()
        view = w.grid_comparison
        target = w.grid_rows[0][0]
        assert view.find(gui.fmt_time(target))
        pos = view.cursorRect().center() - QPoint(4, 0)
        assert view.anchorAt(pos) == "#0"
        start, sample = w.play_start, w.player.pos
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=pos)
        assert not menu.isVisible() and w.wave.v0 < target < w.wave.v1
        assert w.section_i == 1
        assert output.current is active and w.play_start == start and w.player.pos == sample
        active.read()
        assert w.player.pos > sample
        _press(w.play_b)
    assert (t.sections, t.t0, t.edits, t.bars) == before


def test_count_in_margin_and_partial_start(transport_window):
    from countin import smoke
    w = transport_window
    w.fill.setChecked(False)
    w.count_enabled.setChecked(True)
    w.preroll_cb.setChecked(True)
    w.bars_seg.set_value(2)
    w._refresh()
    w._to_start()
    first = w.wave.play_t
    assert first < -2.
    with smoke.test_output() as output:
        for offset in (-.4, 0., 2.):
            w.wave.show_range(first - 1., 4.)
            pos = QPoint(round(w.wave.x_of(first + offset)), 110)
            QTest.mouseClick(w.wave, Qt.LeftButton, pos=pos)
            assert w.wave.play_t == pytest.approx(first + max(0., offset), abs=.02)
            _press(w.play_b)
            for _ in range(300):
                if w.play_start is not None:
                    break
                QTest.qWait(10)
            assert w.play_start is not None and not w.want_play and not w.resource_timer.isActive()
            assert w.ready_preview.source_at(w.player.pos / w.sr) == pytest.approx(w.wave.play_t, abs=1/w.sr)
            assert not w.player.ticks
            assert any(np.abs(output.current.read()).max() > .001 for _ in range(120))
            _press(w.play_b)


def test_speed_change_keeps_stream_and_discards_superseded_render(transport_window, monkeypatch):
    from threading import Event
    from countin import smoke, preview
    w = transport_window
    w.count_enabled.setChecked(False)
    w._set_speed(100)
    w._to_start()
    w._refresh()
    started, release = Event(), Event()
    stretch = preview.stretch_preview

    def delayed(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return stretch(*args, **kwargs)

    monkeypatch.setattr(preview, "stretch_preview", delayed)
    with smoke.test_output() as output:
        _press(w.play_b)
        for _ in range(300):
            if w.play_start is not None:
                break
            QTest.qWait(10)
        stream = output.current
        assert stream is not None and w.audio_reserved
        try:
            _press(w.speed_presets[85])
            assert started.wait(3)
            pending = w.preview_task
            before = w.player.pos
            for _ in range(12):
                assert np.abs(stream.read()).max() > .001
            assert w.player.pos > before and not w.resource_timer.isActive()
            _press(w.speed_presets[90])
            assert pending.cancelled.is_set()
            position = w.ready_preview.source_at(w.player.pos / w.sr)
        finally:
            release.set()
        for _ in range(1000):
            if not w.want_play:
                break
            QTest.qWait(10)
        assert w.ready_preview.sound[0] == .9 and not w.want_play
        assert w.ready_preview.source_at(w.player.pos / w.sr) == pytest.approx(position, abs=1/w.sr)
        assert output.current is stream and stream.active and w.ready_preview.starter
        assert np.abs(stream.read()).max() > .001
        # Simulate reaching the lookahead threshold before the full mix is ready.
        for _ in range(2):
            old = w.ready_preview
            w.player.seek(len(w.player.src[0]) - 2*w.sr, [])
            position = old.source_at(w.player.pos / w.sr)
            w._tick()
            for _ in range(500):
                if w.ready_preview is not old:
                    break
                QTest.qWait(10)
            assert w.ready_preview.input_span[1] > old.input_span[1]
            assert w.ready_preview.source_at(w.player.pos / w.sr) == pytest.approx(position, abs=1/w.sr)
            assert not w.full_preview_timer.isActive()
            assert output.current is stream and np.abs(stream.read()).max() > .001
        _press(w.play_b)
        assert stream.closed


def test_cancel_backing_and_switch_during_preparation(wave_window, monkeypatch, tmp_path):
    import soundfile as sf
    from threading import Event
    from countin import smoke, preview, audio_devices
    if gui.tone.native is None:
        pytest.skip("Requires the Rust extension built in the desktop CI job")
    w = wave_window
    w.current.key = "cancel-test"
    w.sr = 48000
    w.pcm = np.tile(np.array([[.05, -.05]], dtype="f"), (45*w.sr, 1))
    for switch in (w.count_enabled, w.click_all, w.fill):
        switch.setChecked(False)
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    folder = tmp_path / "takes" / w.current.key / f"{w.sr}-0-{len(w.pcm)}"
    folder.mkdir(parents=True)
    # Unity-speed playback now bypasses stretching. Exercise cancellation with a slowed take.
    sf.write(folder / "take-v2-85-0-example.wav", w.pcm[:2*w.sr, 0], w.sr)
    audio_devices.Route(output="Test · Unplugged").save()
    _press(w.mode_buttons.group.button(1))
    panel = w.take_panel
    assert gui.QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert panel.can_play()
    release = Event()
    stretch = preview.stretch_preview
    calls = []

    def slow(*args, **kwargs):
        calls.append(len(args[0]))
        assert release.wait(5)
        return stretch(*args, **kwargs)

    monkeypatch.setattr(preview, "stretch_preview", slow)
    button = panel.findChild(gui.QPushButton, "go")
    cancel = w.findChild(gui.QPushButton, "cancelBacking")
    with smoke.test_output() as output:
        # Measure after the initial Record layout and its deferred splitter adjustment.
        QTest.qWait(100)
        assert not w.fit_timer.isActive()
        before = w.wave.geometry()
        try:
            for target in (cancel, w.play_b):
                _press(button)
                QTest.qWait(250)
                assert panel.preparing() and not panel.busy()
                assert cancel.isVisible() and QApplication.activeModalWidget() is None
                assert before == w.wave.geometry()
                _press(target)
                assert not panel.preparing() and panel.isEnabled() and not cancel.isVisible()
        finally:
            release.set()
        assert gui.QThreadPool.globalInstance().waitForDone(5000)
        for _ in range(200):
            QTest.qWait(10)
            if w.player.stream is not None or not w.want_play:
                break
        assert not panel.busy() and len(calls) >= 2
        assert max(calls[:2]) <= round(2.25*w.sr)
        assert w.player.stream is not None, w.status.text()
        assert output.current.native_callback is w.player.stream.native_callback
        _press(w.play_b)
        assert output.current.closed


def test_sidebar_pages_and_device_profile(wave_window, monkeypatch, tmp_path):
    from countin import audio_devices as audio
    from countin.core import stemcache
    from PySide6.QtWidgets import QCheckBox
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    files = [stemcache.folder() / "one" / "stem.wav", songs._analysis_path("one"),
             tmp_path / "playback-v1" / "one.npy"]
    for path in files:
        assert path.is_relative_to(tmp_path)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"test")
    reports = []
    clipboard = SimpleNamespace(setText=reports.append)
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    device = audio.Device(0, "Core Audio", "Quad Cortex mini", 8, 8, 48000)
    scans = []

    def devices(refresh=False):
        scans.append(refresh)
        return [device]

    monkeypatch.setattr(audio, "devices", devices)
    monkeypatch.setattr(gui.QFileDialog, "getExistingDirectory", lambda *a: str(tmp_path))
    d = gui.PrefsDialog(wave_window)
    d.show()
    assert d.pool.waitForDone(5000)
    QApplication.processEvents()
    for button in d.menu.buttons():
        _press(button)
        assert d.pages.currentIndex() == d.menu.id(button)
        if d.cache_b.isVisible():
            for clear in [d.cache_b, *(v[1] for v in d.extra_cache.values())]:
                _press(clear)
                assert d.pool.waitForDone(5000)
                QApplication.processEvents()
                assert not clear.isEnabled()
            assert not any(path.exists() for path in files)
        for box in d.findChildren(QCheckBox):
            if not box.isVisible():
                continue
            if box.text() == gui._("Щадящий режим воспроизведения"):
                previous = wave_window.conserve_resources
                box.click()
                assert wave_window.conserve_resources != previous
                box.click()
            if box.text() == gui._("Диагностика производительности"):
                previous = box.isChecked()
                if not previous:
                    box.click()
                _press(_button(d, "Копировать отчёт"))
                assert reports[-1]
                _modal(lambda: _press(_button(d, "Диагностика звука")),
                       lambda form: _press(_button(form, "Копировать отчёт")))
                assert len(reports) == 2
                if not previous:
                    box.click()
        if d.next_to.isVisible():
            _press(d.to_dir)
            assert QSettings().value(gui.OUT_DIR) == str(tmp_path)
            _press(_button(d, "Выбрать…"))
            if not d.group.isChecked():
                d.group.click()
            for box in d.levels.values():
                before = box.isChecked()
                box.click()
                assert box.isChecked() != before
                box.click()
            d.group.click()
            d.open_after.click()
            assert QSettings().value(gui.OUT_REVEAL, type=bool) == d.open_after.isChecked()
            d.next_to.click()
            assert not QSettings().value(gui.OUT_DIR)
        options = d.song_options
        if options.isVisible():
            options.gain.setValue(-5)
            options.pan.setValue(30)
            for reset in options.findChildren(gui.QPushButton):
                if reset.accessibleName() == gui._("Сбросить"):
                    _press(reset)
            assert options.gain.value() == options.pan.value() == 0
            _press(options.scope.group.button(1))
            for speed, choice in options.presets.items():
                _press(choice)
                assert wave_window.speed == speed
            _press(options.scope.group.button(0))
            _press(options.copy)
            assert options.speed.value() == wave_window.speed
            for key, switch in options.switches.items():
                _press(switch)
                assert gui.song_defaults()[key] == switch.isChecked()
    _press(d.audio_page)
    setup = d.audio_setup
    _press(setup.refresh)
    assert scans == [True, True]
    _press(setup.profile)
    assert setup.selected() == audio.Route.cortex(device, False)
    _press(setup.swap)
    assert setup.selected().di != audio.Route.cortex(device, False).di
    _press(setup.apply)
    assert audio.Route.load() == audio.Route.cortex(device, True)
    def diagnostics(form):
        # The interface disappears while the diagnostics dialog is open.
        monkeypatch.setattr(audio, "devices", lambda refresh=False: [])
        monkeypatch.setattr(gui.QMessageBox, "question", lambda *a: gui.QMessageBox.No)
        _press(_button(form, "Калибровка Wet"))
        _press(_button(form, "Тест выхода"))
        assert any(gui._("Проверьте подключение и выбор интерфейса в настройках звука.") in label.text()
                   for label in form.findChildren(gui.QLabel))
        _press(_button(form, "Сбросить"))

    _modal(lambda: _press(_button(setup, "Диагностика")), diagnostics)
    _press(d.findChild(gui.QPushButton, "dialogClose"))
    assert not d.isVisible()


def test_optional_beat_model_can_be_deferred_offline(wave_window, monkeypatch, tmp_path):
    monkeypatch.setattr(gui.assets, "search_dirs", lambda: [tmp_path])
    with (tmp_path / "final0.ckpt").open("wb") as checkpoint:
        checkpoint.truncate(gui.assets.FILES["final0.ckpt"][0])
    dialogs = []

    def later(dialog):
        dialogs.append(dialog)
        dialog.show()
        _press(dialog.later_b)

    monkeypatch.setattr(gui, "run_dialog", later)
    assert gui.ensure_assets(wave_window)
    assert gui.ensure_assets(wave_window)
    assert len(dialogs) == 1
    assert not gui.ensure_assets(wave_window, "separator")
    assert len(dialogs) == 2


def test_assets_retry_and_report_privacy(wave_window, monkeypatch, tmp_path):
    from countin.core import cloud
    d = gui.AssetsDialog(wave_window, "analysis")
    d.show()
    monkeypatch.setattr(gui.QFileDialog, "getExistingDirectory", lambda *a: str(tmp_path))
    _press(d.folder_b)
    assert d.note.text() == gui._("В этой папке нет моделей Count-In")

    def offline(progress, cancelled, group):
        raise OSError("offline")

    monkeypatch.setattr(gui.assets, "download", offline)
    _press(d.get_b)
    assert d.pool.waitForDone(5000)
    QApplication.processEvents()
    assert "offline" in d.note.text() and d.get_b.isEnabled()
    _press(d.later_b)
    sent = []
    monkeypatch.setattr(cloud, "report", sent.append)
    report = gui.ReportDialog(wave_window)
    report.show()
    _press(report.ok)
    assert not sent and report.note.text()
    report.send_info.click()
    report.send_log.click()
    report.text.setPlainText("  Play  ")
    _press(report.ok)
    assert report.pool.waitForDone(5000)
    QApplication.processEvents()
    assert sent == [{"text": "Play", "contact": ""}]
    _press(report.ok)
    assert report.result() == 1


def test_open_and_export_dialogs(wave_window, monkeypatch):
    from countin.core.io import AudioInfo
    w = wave_window
    paths = [w.current.path, w.current.path.with_name("another.wav")]
    opened, dialogs = [], []
    monkeypatch.setattr(w, "open_files", opened.append)
    monkeypatch.setattr(gui.QFileDialog, "getOpenFileNames", lambda *a: (list(map(str, paths)), ""))
    _press(w.open_b)
    assert opened == [paths]
    monkeypatch.setattr(gui.QFileDialog, "getOpenFileName", lambda *a: (dialogs.append(a[-1]) or "", ""))
    _press(w.import_gp_b)
    assert "Guitar Pro" in dialogs[-1] and not w.job
    w.info = AudioInfo(44100, 2, codec="flac", bits=24)

    def cancel(dialog):
        dialogs.append(type(dialog))
        return gui.QDialog.Rejected

    monkeypatch.setattr(gui, "run_dialog", cancel)
    _press(w.save_b)
    assert dialogs[-1] is gui.ExportDialog and not w.job


@pytest.mark.parametrize("action", ["Петля", "Пауза", "Скорость…", "Вырезать", "Экспорт"])
def test_selection_commands(wave_window, monkeypatch, action):
    from countin.core.io import AudioInfo
    w = wave_window
    w.wave.sel = 2., 6.
    w._span_selected(False)
    w.info = AudioInfo(44100, 2, codec="flac", bits=24)
    prompts = []
    starts = []
    monkeypatch.setattr(w, "_play_at", lambda at, preroll: starts.append((at, preroll)))
    monkeypatch.setattr(gui.QFileDialog, "getSaveFileName",
                        lambda *a: (prompts.append(a[2]) or "", ""))
    monkeypatch.setattr(gui.QInputDialog, "getInt", lambda *a: (80, True))
    monkeypatch.setattr(gui, "run_dialog", lambda d: gui.QDialog.Accepted)
    _press(_button(w.quick_actions, action))
    if action == "Петля":
        assert w.loop_on and w.loop == (2., 6.)
        assert starts == [(2., True)]
    elif action == "Пауза":
        assert gui.zn.bounds(w.current.bars, w.current.zones[0]) == (2., 6.)
    elif action == "Экспорт":
        assert prompts[0].endswith("song_selection.wav") and not w.job
    else:
        clock = timeline.Timeline(w.current.duration, 1., w.current.edits)
        assert clock.output_at(6.) - clock.output_at(2.) == (5. if action == "Скорость…" else 0.)


def test_toolbar_menus(wave_window, monkeypatch):
    w = wave_window
    monkeypatch.setattr(w, "_play_at", lambda *a, **kw: None)
    w.wave.sel = 2., 6.
    w._span_selected(False)
    menus = []

    def close():
        menu = QApplication.activePopupWidget()
        if menu is not None:
            menus.append([a.text() for a in menu.actions()])
            menu.close()

    QTimer.singleShot(20, close)
    _press(w.selection_actions)
    assert gui._("Вырезать выделение") in menus[0]
    _press(_button(w.quick_actions, "Петля"))
    w.note_text.setText(gui._("детектор не уверен, проверьте маркер «1» на слух"))
    w.beat_note.show()
    for button in [w.saved_loops_b, _button(w, "Пресеты"), w.beat_note]:
        menu = button.menu()
        shows = []
        menu.aboutToShow.connect(lambda: shows.append(True))
        QTimer.singleShot(20, menu.close)
        _press(button)
        QTest.qWait(30)
        assert shows and menu.actions()
    menu = w.tracks.menu()
    configured = False

    def configure_tracks():
        nonlocal configured
        try:
            for key, switch in w.mix_visibility.items():
                _press(switch)
                assert w.mix_rows[key].isHidden()
            _press(_button(menu, "Авто"))
            assert not w.channel_overrides
            _press(_button(menu, "×"))
            configured = True
        finally:
            if not configured:
                menu.close()

    # Bind to the popup lifetime, including platforms where click runs a nested loop.
    configure = QTimer(menu, singleShot=True)
    configure.timeout.connect(configure_tracks)
    menu.aboutToShow.connect(lambda: configure.start(0))
    _press(w.tracks)
    for _attempt in range(200):
        if configured and not menu.isVisible():
            break
        QTest.qWait(10)
    assert configured and not menu.isVisible()
    monkeypatch.setattr(w, "_request_parts", lambda: True)
    for active in (True, False):
        w.suppress_lead.click()
        assert w.player.suppress_lead == active


def test_alternate_transport(wave_window, monkeypatch):
    from countin import controls
    from countin.equalizer import Equalizer
    from countin.practice_view import Rehearsal
    w = wave_window
    starts = []
    w.wave.play_t = 3.
    monkeypatch.setattr(w, "_play_at", lambda start, preroll: starts.append((start, preroll)))
    w.loop = (2., 5.)
    w._apply_loop()
    controls.mini(w)
    _press(_button(w.mini_player, "Петля"))
    assert w.loop_on
    _press(_button(w.mini_player, "Петля"))
    assert not w.loop_on
    starts.clear()
    w.wave.play_t = 3.
    _press(_button(w.mini_player, "Играть / пауза"))
    assert starts == [(3., True)]
    w.mini_player.close()
    for dialog in (Rehearsal(w), Equalizer(w)):
        dialog.show()
        starts.clear()
        _press(dialog.play)
        assert starts == [(3., True)]
        _press(dialog.findChild(gui.QPushButton, "dialogClose"))
        assert not dialog.isVisible()


def test_toolbar_controls(wave_window, monkeypatch):
    w = wave_window
    files = []
    monkeypatch.setattr(gui.QFileDialog, "getOpenFileName", lambda *a: (files.append(a[-1]) or "", ""))
    _press(w.style_seg.group.button(2))
    assert "*.mid" in files[0] and w.style_seg.value() == "buildup"
    w.current.proposed = list(w.current.sections)
    for speed, b in w.speed_presets.items():
        _press(b)
        assert w.speed == w.speed_spin.value() == speed
    _press(w.speed_presets[100])
    for text, field, expected in [
        ("Медленнее на 1%", "speed", 99), ("Быстрее на 1%", "speed", 100),
        ("На полтона ниже", "semis", -1), ("На полтона выше", "semis", 0)]:
        _press(_button(w, text))
        assert getattr(w, field) == expected
    for text, bpm in [("Увеличить темп участка", 120.1), ("Уменьшить темп участка", 120),
                      ("÷2", 60), ("×2", 120)]:
        _press(_button(w, text))
        assert w.current.bpm == bpm
    for on in (True, False):
        _press(w.selection_b)
        assert w.wave.selection_mode == on
    start = w.wave.v1 - w.wave.v0
    _press(_button(w, "Приблизить"))
    assert w.wave.v1 - w.wave.v0 < start
    _press(_button(w, "Отдалить"))
    assert w.wave.v1 - w.wave.v0 > start / 2
    _press(_button(w, "Весь трек"))
    assert w.wave.v0 <= 0 and w.wave.v1 >= w.current.duration
    w.wave.play_t = 3.
    monkeypatch.setattr(gui.QInputDialog, "getText", lambda *a, **kw: ("Intro", True))
    _press(w.add_marker_b)
    assert w.current.markers == [(3., "Intro")]
    urls = []
    monkeypatch.setattr(gui.QDesktopServices, "openUrl", urls.append)
    _press(_button(w, "?"))
    assert urls[0].path().endswith("/guide/")
    w.preroll_cb.click()
    assert QSettings().value(gui.PREROLL_KEY, type=bool) == w.preroll_cb.isChecked()
    w.volume.setValue(-6)
    _press(_button(w, "Сохранить эти настройки как настройки по умолчанию"))
    w.volume.setValue(-14)
    _press(_button(w, "Вернуть настройки по умолчанию"))
    assert w.volume.value() == -6
    w.bpm_spin.setValue(133)
    _press(_button(w, "Вернуть темп, найденный детектором"))
    assert w.current.bpm == 120
    w.bpm_spin.setValue(134)
    _press(w.reset_tempo_map_b)
    assert w.current.sections == w.current.proposed and w.current.bpm == 120


def test_pause_commands(wave_window, monkeypatch):
    w = wave_window
    w.wave.zones = [gui.zn.Zone(2, 3), gui.zn.Zone(6, 7)]
    starts = []
    monkeypatch.setattr(w, "_play_at", starts.append)
    for label, index in [("Следующая пауза (→)", 0), ("Следующая пауза (→)", 1),
                         ("Предыдущая пауза (←)", 0)]:
        _press(_button(w, label))
        assert w.wave.current_zone == index
        assert starts[-1] == w.wave.bars[w.wave.zones[index].first - 1].start
    _press(_button(w, "К отсчёту (Home)"))
    assert w.wave.current_zone is None and w.wave.play_t <= 0
    for label in ("Готово", "Как в песне", "Убрать паузу"):
        d = gui.ZoneDialog(w, 1., 3., 120., 4)
        d.show()
        d.count_in.click()
        assert d.count_in.isChecked()
        _press(_button(d, label))
        assert not d.isVisible() and d.reset == (label == "Как в песне")
        assert d.removed == (label == "Убрать паузу")
        assert d.result() == int(label == "Готово")


def test_click_switches_and_resets_are_independent(wave_window):
    w = wave_window
    w.fill_db.setValue(-8)
    w.click_db.setValue(-5)
    w.volume.setValue(-9)
    w.count_enabled.setChecked(False)
    assert not w.settings().count_enabled and not w.volume.isEnabled()
    assert not _button(w, "Вернуть отсчёт по умолчанию").isEnabled()
    _press(w.click_all)
    _press(w.click_voice.group.button(2))
    assert w.settings().click_voice == "cowbell"
    _press(_button(w, "Сбросить метроном"))
    assert w.click_db.value() == 0 and w.fill_db.value() == -8 and w.volume.value() == -9
    assert not w.count_enabled.isChecked()
    w.click_db.setValue(-3)
    _press(w.count_enabled)
    _press(_button(w, "Вернуть отсчёт по умолчанию"))
    assert w.settings().count_enabled and w.volume.value() == 0
    assert w.fill_db.value() == -8 and w.click_db.value() == -3
    w.volume.setValue(-4)
    _press(_button(w, "Сбросить настройки пауз"))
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
        d = gui.ExportDialog(None, target, has_eq=True)
        d.show()
        QTest.qWait(15)
        return d

    for mode in (1, 0):
        d = dialog()
        d.modes.button(mode).click()
        for i, fmt in enumerate(d.fmt.values):
            _press(d.fmt.group.button(i))
            assert d.fmt.value() == fmt
        _press(d.fmt.group.button(d.fmt.values.index("wav")))
        for control in (d.norm, d.apply_eq):
            before = control.isChecked()
            control.click()
            assert control.isChecked() != before
            control.click()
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
        if not box.isChecked():
            box.click()
        box.click()
        assert not box.isChecked()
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
    _press(d.findChild(gui.QPushButton, "dialogClose"))
    assert QSettings().value(gui.EXPORT_MODE) == "multi"


def test_fader_drag_and_panels(wave_window):
    w = wave_window
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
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


def test_transport_downbeat_matches_metronome(wave_window):
    w = wave_window
    w.count_enabled.setChecked(True)
    w.click_all.setChecked(True)
    # Wait for the transport to fill its viewport before sampling segment interiors.
    QTest.qWait(50)
    assert w.lcd_pulse.width() >= 24
    for t in (-2., 0.):
        w.wave.cursor_t = t
        w._nav_changed()
        strip = w.lcd_pulse.grab().toImage()
        dots = w.pulse.grab().toImage()
        step = min(dots.height() * 1.2, dots.width() / 4)
        first = dots.pixelColor(round(dots.width() / 2 - 1.5 * step), dots.height() // 2)
        assert first.name() == "#efab4e"
        assert strip.pixelColor(strip.width() // 8, strip.height() // 2) == first
        w.wave.cursor_t = t + .5
        w._nav_changed()
        strip = w.lcd_pulse.grab().toImage()
        assert strip.pixelColor(strip.width() // 8, strip.height() // 2) != first
        assert strip.pixelColor(3 * strip.width() // 8, strip.height() // 2) == gui.practice_view._transport_ink(t < 0)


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
                    if child is w.gap_b:
                        assert child.isEnabled()  # Can start a drill with the metronome off.
                    elif child is not toggle:
                        assert child.isEnabled() == toggle.isChecked()
            assert w.settings().click_voice == "stick" and w.click_db.value() == -7
        assert all(toggle.isChecked() for toggle in switches)


@pytest.mark.parametrize("voice", ["beep", "cowbell", "hihat", "stick", "ping"])
def test_metronome_voice_restore(wave_window, voice, tmp_path, monkeypatch):
    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.current.key = "voice"
    w.click_all.setChecked(True)
    w.click_voice.set_value(voice)
    w._save_song()
    assert songs.load(w.current.key)["click_voice"] == voice
    w.click_voice.set_value("hihat")
    w._restore_song(w.current)
    assert w.settings().click_voice == voice
    w.click_voice.group.button(0).click()
    assert w.settings().click_voice == "hihat"
    assert w.click_voice.values == ["hihat", "stick", "cowbell"]
    w.click_voice.group.button(2).click()
    assert w.settings().click_voice == "cowbell"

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


def test_tempo_popup_commands(wave_window, monkeypatch):
    w = wave_window
    spans = []
    monkeypatch.setattr(w, "_tap_span", lambda t, span: spans.append(span))
    for command in ("Готово", "Темп на слух"):
        w._edit_tempo_section(0, QPoint(30, 30), (2., 6.))
        popup = QApplication.activePopupWidget()
        if command == "Готово":
            popup.findChild(gui.QDoubleSpinBox).setValue(132.)
        _press(_button(popup, command))
        QApplication.processEvents()
        assert any(section.bpm == 132 for section in w.current.sections)
    assert spans == [(2., 6.)]


def test_group_tap_uses_highlighted_sections(wave_window,monkeypatch):
    w = wave_window
    w.current.sections = [tempo.Section(at,120.,"4/4",at) for at in (0,10,20,30)]
    w.tempo_span = (0,10)
    w.lane.selection = {1,2}
    spans=[]
    monkeypatch.setattr(w, "_tap_span", lambda t,span: spans.append(span))
    _press(w.findChild(gui.QPushButton, "tapMain"))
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
    monkeypatch.setattr(w, "_auto_zones", lambda: None)
    monkeypatch.setattr(w, "_request_parts", lambda: None)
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
    mini = w.mini_player
    for label, expected in [("−1%", 98), ("+1%", 99)]:
        _press(_button(mini, label))
        assert w.speed == expected
    w.wave.play_t = 5
    _press(_button(mini, "К отсчёту"))
    assert w.wave.play_t <= 0
    opened = []
    monkeypatch.setattr(w, "open_files", opened.append)
    w.setlist = [tmp_path / "first.wav", w.current.path, tmp_path / "last.wav"]
    _press(_button(mini, "Предыдущая песня"))
    _press(_button(mini, "Следующая песня"))
    assert opened == [[w.setlist[0]], [w.setlist[2]]]
    _press(_button(mini, "⤢"))
    assert w.isVisible() and not mini.isVisible()
    controls.mini(w)
    w.mini_player.findChild(gui.QPushButton, "dialogClose").click()
    assert not w.mini_player.isVisible()
    w.parts["guitar"].setValue(-6)
    mix = studio.snapshot(w)
    w.parts["guitar"].setValue(-2)
    studio.apply_mix(w, mix)
    assert w.parts["guitar"].value()==-6
    ref = np.zeros_like(eqmatch.CENTERS)
    def save_mix(dialog):
        dialog.findChild(gui.QLineEdit).setText("Rhythm")
        _press(_button(dialog, "Сохранить"))
        assert "Rhythm" in studio.stored("mix/"+w.current.key, {})
        w.guitar.setValue(-8)
        _press(_button(dialog, "Применить"))

    _modal(lambda: studio.mixes(w), save_mix)
    assert w.guitar.value() == -6
    w._snap_undo()
    w._set_markers([(2., "Verse")])

    def history(dialog):
        listing = dialog.findChild(QListWidget)
        last = listing.currentRow()
        _press(_button(dialog, "Отменить"))
        assert listing.currentRow() == last-1
        _press(_button(dialog, "Вернуть"))
        assert listing.currentRow() == last
        _press(_button(dialog, "Отменить"))
        _press(_button(dialog, "Восстановить"))

    _modal(lambda: studio.changes(w), history)
    assert not w.current.markers
    copied = []
    from PySide6.QtGui import QGuiApplication
    monkeypatch.setattr(QGuiApplication, "clipboard", lambda: SimpleNamespace(setText=copied.append))
    _modal(lambda: guitarmatch.graphic_dialog(w,(ref,ref,None),44100),
           lambda d: _press(_button(d, "Копировать настройки")))
    assert "Hz" in copied[0]


def test_practice_journal_and_routine(wave_window, tmp_path, monkeypatch):
    from countin import studio
    from datetime import datetime, timedelta
    w = wave_window
    w.current.key = "journal"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    previous, current = tmp_path / "old.wav", tmp_path / "new.wav"
    now = datetime.now()
    entries = {}
    for path, day in ((previous, now-timedelta(days=7)), (current, now)):
        path.touch()
        entries[str(path)] = dict(position=5., history=[[day.timestamp(), 45, None, 80, 90]])
    studio.save("library", entries)
    opened = []
    monkeypatch.setattr(w, "open_files", opened.append)

    def navigate(dialog):
        listing = dialog.findChild(QListWidget)
        for label, path in [("‹", previous), ("›", current)]:
            _press(_button(dialog, label))
            assert listing.currentItem().data(Qt.UserRole) == str(path)
        _press(_button(dialog, "Продолжить"))

    _modal(lambda: studio.journal(w), navigate)
    assert opened == [[current]] and w.resume_library == (current, 5.)
    starts = []
    monkeypatch.setattr(w, "_play_at", lambda at, preroll: starts.append((at, preroll, w.loop)))
    w.wave.sel = (1., 4.)

    def launch(dialog):
        _press(_button(dialog, "Добавить"))
        _press(_button(dialog, "Запустить"))

    _modal(lambda: studio.routine(w), launch)
    assert starts == [(1., True, (1., 4.))]
    assert studio.stored("routine/journal", [])[0][1:3] == [1., 4.]
    assert not w.routine and w.loop is None  # Failed playback restores the previous loop.


def test_practice_eq_keeps_edits_between_channels_and_cancels(wave_window, monkeypatch):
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
        d = QApplication.activeModalWidget()
        try:
            d.track.setCurrentIndex(d.track.findData("guitar"))
            d.set_value(2, 3)
            d.track.setCurrentIndex(d.track.findData("vocals"))
            d.set_value(2, -4)
            d.track.setCurrentIndex(d.track.findData("guitar"))
            readings.append(d.point[2])
        finally:
            d.accept() if accept else d.reject()

    QTimer.singleShot(15, lambda: adjust(False))
    w.eq_b.click()
    assert w.player.eq == {} and w.player.eq_preview is None
    QTimer.singleShot(15, lambda: adjust(True))
    studio.equalizer(w)
    assert w.player.eq == {"guitar": (("peaking",1000,3,1),), "vocals": (("peaking",1000,-4,1),)}
    assert readings == [3, 3] and w.eq_b.isChecked()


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
                count = d.findChild(gui.QCheckBox)
                count.click()
                assert count.isChecked() != w.loop_count_a.isChecked()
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


@pytest.mark.parametrize("width", [940, 1600])
def test_footer_keeps_one_line_and_restores_progress(wave_window, qt_app, mixer_theme, width):
    from PySide6.QtTest import QSignalSpy

    w = wave_window
    w.resize(width, 800)
    w.activity_timer.stop()
    w.version_l.setText("v0.12.16.dev178+local.1")
    qt_app.processEvents()
    footer = w.findChild(gui.QFrame, "footer")
    before = footer.geometry()
    assert before.left() > 0 and before.right() < w.width()
    message = "Audio export failed " * 12 + "\n" + "FFmpeg log\n" * 20
    w.status.setText(message, error=True)
    w.activity.setText("Background task " * 8)
    w.activity.show()
    w.reveal_b.show()
    w.release = gui.update.Release("0.12.16.dev179", "https://example.org/")
    w.staged = w.current.path
    try:
        w._show_version()
    finally:
        w.staged = None
    qt_app.processEvents()
    assert w.status.error and w.status.text() == w.status.toolTip() == message
    assert footer.geometry() == before
    assert w.status.height() <= footer.height()
    for widget in (w.status, w.reveal_b, w.update_b, w.version_l):
        center = widget.mapTo(footer, widget.rect().center())
        assert abs(center.y() - footer.rect().center().y()) <= 1
        if widget is not w.status:
            assert widget.width() >= widget.minimumSizeHint().width()

    w.backing_caption.setText("Backing track · 90%")
    w.status_stack.setCurrentIndex(1)
    qt_app.processEvents()
    cancel = w.findChild(gui.QPushButton, "cancelBacking")
    assert not w.activity.isVisible() and cancel.isVisible()
    assert cancel.width() >= cancel.minimumSizeHint().width()
    assert cancel.geometry().right() < w.status_stack.width()
    w.notice_timer.setInterval(10)
    expired = QSignalSpy(w.notice_timer.timeout)
    w._show_output_notice("Output device changed")
    assert w.output_notice.isVisible() and not w.status_stack.isVisible()
    assert expired.wait(2000)
    assert cancel.isVisible() and not w.output_notice.isVisible()
    w.status_stack.setCurrentIndex(0)
    w.status.clear()
    qt_app.processEvents()
    assert not w.status.error and not w.status.toolTip() and w.activity.isVisible()
    assert footer.geometry() == before
    w.release = None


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
            if w.library_index.job is None and d.grid.count() == 2 and all(data.get("codec") for data in d.files.values()):
                return d
        pytest.fail("library scan failed")

    def select_download(dialog):
        _press(dialog.modes.button(5))
        assert dialog.grid.count() == 1 and not dialog.paths()
        assert not dialog.resume.isEnabled() and not dialog.load.isEnabled()
        rect = dialog.grid.visualItemRect(dialog.grid.item(0))
        QTest.mouseClick(dialog.grid.viewport(), Qt.LeftButton, pos=rect.center())

    assert not w.music_token and w.library_b.isEnabled()
    d = show()
    assert set(calls) == {local, track}
    assert d.files[str(track)]["copies"] == [str(copy)]
    d.modes.button(4).click()
    assert d.grid.item(0).data(Qt.UserRole) == str(local)
    d.sort.setCurrentIndex(3)
    assert d.grid.item(0).data(Qt.UserRole) == str(track)
    select_download(d)
    assert d.paths() == [str(track)]
    assert "FLAC" in d.details.text() and "24" in d.details.text() and "44.1" in d.details.text()
    assert d.resume.isEnabled() and d.star.isEnabled()
    opened = []
    monkeypatch.setattr(w, "open_files", opened.append)
    _press(d.modes.button(0))
    assert d.grid.count() == 2
    _press(d.modes.button(1))
    assert d.paths() == [str(track)]
    folders = []
    monkeypatch.setattr(library.QDesktopServices, "openUrl", lambda url: not folders.append(Path(url.toLocalFile())))
    _press(d.folder)
    assert folders == [root]
    monkeypatch.setattr(library.QInputDialog, "getText", lambda *a: ("Practice", True))
    monkeypatch.setattr(library.QInputDialog, "getItem", lambda *a: (a[3][0], True))

    def edit_set():
        dialog = QApplication.activeModalWidget()
        try:
            _press(_button(dialog, "Добавить"))
            assert studio.stored("sets", {})["Practice"] == [str(track), str(local)]
            _press(_button(dialog, "Удалить"))
            assert studio.stored("sets", {})["Practice"] == [str(track)]
            _press(_button(dialog, "Начать сет"))
        finally:
            if dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(10, edit_set)
    _press(d.create)
    assert opened == [[track]] and not d.isVisible()
    opened.clear()
    d = show()
    select_download(d)
    _press(d.resume)
    assert opened == [[track]] and w.resume_library == (track, .5)
    d = show()
    select_download(d)
    d.study.click()
    d.modes.button(2).click()
    assert d.paths() == [str(track)]
    d.reject()
    calls.clear()
    d = show()
    assert not calls
    assert d.data(str(track))["star"] and d.data(str(track))["status"] == 2
    assert copy.exists()
    select_download(d)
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
    select_download(d)
    _press(d.load)
    assert opened[-1] == [copy] and w.resume_library is None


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


@pytest.mark.parametrize("dark", [True, False])
def test_dropdown_readability_and_keyboard(wave_window, qt_app, monkeypatch, dark):
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QStyle, QStyleOptionViewItem
    from countin import theme
    from countin.equalizer import Equalizer

    monkeypatch.setattr(gui, "is_dark", lambda app: dark)
    monkeypatch.setattr(theme, "is_dark", lambda app: dark)
    w = wave_window
    w.setStyleSheet(gui.style_sheet(qt_app))
    dlg = Equalizer(w)
    dlg.show()
    qt_app.processEvents()
    try:
        for combo in (dlg.track, dlg.presets, w.count_voice, w.meter_seg):
            view = combo.view()
            view.ensurePolished()
            palette = view.palette()
            for text, base in [(QPalette.Text, QPalette.Base), (QPalette.HighlightedText, QPalette.Highlight)]:
                assert theme.contrast(palette.color(text), palette.color(base)) >= 4.5
            assert (palette.color(QPalette.Base).lightness() < 128) == dark
            current = combo.currentIndex()
            for row in (current, (current+1) % combo.count()):
                option = QStyleOptionViewItem()
                option.state = QStyle.State_Enabled | QStyle.State_Selected
                combo.itemDelegate().initStyleOption(option, combo.model().index(row, 0))
                assert bool(option.state & QStyle.State_Selected) == (row == current)
                assert bool(option.state & QStyle.State_MouseOver) == (row != current)
        dlg.track.showPopup()
        QTest.keyClick(dlg.track.view(), Qt.Key_Down)
        QTest.keyClick(dlg.track.view(), Qt.Key_Return)
        assert dlg.track.currentIndex() == 1
    finally:
        dlg.reject()


def test_tempo_first_click_selects_number(wave_window):
    spin = wave_window.bpm_spin
    wave_window.activateWindow()
    spin.clearFocus()
    QApplication.processEvents()
    field = spin.lineEdit()
    QTest.mouseClick(field, Qt.LeftButton)
    QApplication.processEvents()
    assert field.selectedText() == spin.cleanText()
    QTest.keyClicks(field, "132")
    QTest.keyClick(field, Qt.Key_Return)
    assert wave_window.current.bpm == 132


def test_eq_hint_references(monkeypatch):
    from countin import i18n
    from countin.equalizer import hint
    monkeypatch.setattr(i18n, "_lang", "ru")
    refs = (31.25, 62.5, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)
    assert [hint(f).split("  ·")[0] for f in refs] == [
        "31,25 Гц", "62,5 Гц", "125 Гц", "250 Гц", "500 Гц",
        "1 кГц", "2 кГц", "4 кГц", "8 кГц", "16 кГц"]
    for low, high in zip(refs, refs[1:]):
        assert hint((low+high)/2) == hint(low)
        assert hint((low+high)/2 + .01) == hint(high)
    assert hint(20) == hint(46) == hint(31.25)
    assert hint(714) == hint(500) and hint(20000) == hint(16000)
    monkeypatch.setattr(i18n, "_lang", "en")
    assert hint(64).startswith("62.5 Hz")


def test_eq_full_mix_without_stems(wave_window, tmp_path, monkeypatch):
    from countin.equalizer import Equalizer, CENTRES
    from countin.core import tone
    w = wave_window
    w.current.key = "mix-test"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    monkeypatch.setattr(w, "_request_parts", lambda: pytest.fail("Mix EQ requested separation"))
    dlg = Equalizer(w)
    dlg.show()
    QApplication.processEvents()
    assert dlg.track.currentData() == tone.MIX
    for i in range(dlg.track.count()):
        dlg.track.setCurrentIndex(i)
        assert tuple(b[1] for b in dlg.bands) == CENTRES[dlg.track.currentData()]
        assert not dlg.curves()
    dlg.track.setCurrentIndex(0)
    assert len(dlg.bands) == 10 and not dlg.plus.isEnabled()
    assert all(b.width() == b.height() == 32 for b in [*dlg.numbers, dlg.plus])
    for i in range(10):
        _press(dlg.numbers[i])
        assert dlg.index == i and not dlg.point[4]
        _press(dlg.numbers[i])
        assert dlg.point[4]
        dlg.set_value(2, -1)
    assert not w._needs_parts(w.settings())
    _press(dlg.power)
    assert not dlg.curves()
    _press(dlg.power)
    assert dlg.curves()
    _press(dlg.freeze)
    assert dlg.freeze.isChecked()
    _press(dlg.spec)
    assert not dlg.freeze.isEnabled()
    _press(dlg.spec)
    _press(dlg.match)
    assert dlg.match.isChecked()
    _press(dlg.remove)
    assert len(dlg.bands) == 9
    _press(dlg.plus)
    assert len(dlg.bands) == 10
    dlg.set_value(2, -1)
    _press(_button(dlg, "Применить"))
    assert len(w.player.eq[tone.MIX]) == 10 and not w._needs_parts(w.settings())
    assert not w._separate_now(w.settings())
    w._save_song()
    w.player.eq, w.player.eq_banks = {}, {}
    w._restore_song(w.current)
    assert len(w.player.eq[tone.MIX]) == 10
    dlg = Equalizer(w)
    assert dlg.curves() == w.player.eq
    dlg.flip()
    assert not dlg.curves()
    dlg.flip()
    dlg.show()
    _press(_button(dlg, "Сбросить"))
    assert not dlg.curves() and len(dlg.bands) == 10
    _press(dlg.findChild(gui.QPushButton, "dialogClose"))
    assert len(w.player.eq[tone.MIX]) == 10


def test_eq_edit_in_place_and_hints(wave_window):
    from countin.equalizer import BandEdit, Equalizer, hint
    w = wave_window
    w.stem_cache = (0, {"guitar": w.pcm})
    dlg = Equalizer(w)
    dlg.show()
    dlg.activateWindow()
    QApplication.processEvents()

    def edit(widget, rect, text, key=Qt.Key_Return):
        QTest.mouseClick(widget, Qt.LeftButton, Qt.NoModifier, rect.center().toPoint())
        field = QApplication.focusWidget()
        assert isinstance(field, BandEdit) and field.selectedText() == field.text()
        QTest.keyClicks(field, text)
        if key:
            QTest.keyClick(field, key)
        return field

    try:
        assert dlg.hints.isChecked() and dlg.note.isVisible()
        f, gain, q = dlg.dials
        edited_index = dlg.index
        edit(f, f.readout, "848,15")
        assert dlg.point[1] == 848.15 and dlg.note.text() == hint(1000)
        edit(gain, gain.readout, "-3.5")
        edit(q, q.readout, "2.25")
        assert dlg.point[2:4] == [-3.5, 2.25]
        edit(dlg.graph, dlg.graph.frequency_rect(), "300", Qt.Key_Escape)
        assert dlg.point[1] == 848.15 and dlg.isVisible()
        edit(dlg.graph, dlg.graph.frequency_rect(), "250")
        assert dlg.point[1] == 250 and hint(250) in dlg.note.text()
        field = edit(q, q.readout, "18")
        assert field.isVisible() and dlg.point[3] == 2.25
        QTest.keyClick(field, Qt.Key_Escape)
        edit(gain, gain.readout, "4", None)
        QTest.mouseClick(dlg.compare, Qt.LeftButton)
        assert dlg.bank["A"]["bands"][edited_index][2] == 4 and dlg.point[2] == 0
        dlg.hints.click()
        assert dlg.note.isHidden()
    finally:
        dlg.reject()
    reopened = Equalizer(w)
    assert not reopened.hints.isChecked()
    reopened.reject()


@pytest.mark.parametrize("channel", ["mix", "guitar"])
def test_eq_headphones_drag_and_band_toggle(wave_window, channel):
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from countin.equalizer import Equalizer, hint
    w = wave_window
    if channel == "guitar":
        w.stem_cache = (0, {"guitar": w.pcm})
    dlg = Equalizer(w)
    dlg.track.setCurrentIndex(dlg.track.findData(channel))
    dlg.show()
    QApplication.processEvents()
    w.play_start = 0.
    try:
        graph = dlg.graph
        pt = graph.phones().center().toPoint()
        QTest.mousePress(graph, Qt.LeftButton, Qt.NoModifier, pt)
        assert w.player.eq_preview[1] == channel
        QTest.mouseMove(graph, pt + QPoint(35, -18))
        assert dlg.listening and dlg.note.text() == hint(dlg.point[1])
        QTest.mouseRelease(graph, Qt.LeftButton, Qt.NoModifier, pt + QPoint(35, -18))
        assert dlg.point[1] > 1000 and dlg.point[2] > 0 and dlg.point[4]
        assert w.player.eq_preview[1] is None and w.player.eq == {}
        dlg.numbers[dlg.index].click()
        assert not dlg.point[4] and w.player.eq_preview[0] == {}
        QTest.mouseClick(graph, Qt.LeftButton, Qt.NoModifier, graph.pos(dlg.point).toPoint())
        assert dlg.point[4] and channel in w.player.eq_preview[0]
        dlg.compare.click()
        assert dlg.bank["side"] == "B" and w.player.eq_preview[0] == {}
        dlg.compare.click()
        assert dlg.point[2] > 0
    finally:
        w.play_start = None
        dlg.reject()
    assert w.player.eq_preview is None and w.player.eq == {}


def test_eq_user_presets_are_independent_of_song_and_bank(wave_window, monkeypatch, tmp_path):
    from countin import studio
    from countin.equalizer import Equalizer, band
    from PySide6.QtWidgets import QInputDialog, QMessageBox
    w = wave_window
    w.stem_cache = (0, {"guitar": w.pcm})
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.current.key = "guitar-test"
    studio.save("equalizer", {"Dev 202": [band(200, -3)]})
    d = Equalizer(w)
    d.track.setCurrentIndex(d.track.findData("guitar"))
    d.load_preset(d.presets.findData("Dev 202"))
    assert d.point[1:3] == [200, -3]
    d.set_value(1, 850)
    d.add(4500, 2)
    d.toggle(1)
    names = iter(["  Рифф  ", "Ритм"])
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: (next(names), True))
    d.show()
    _press(_button(d, "Сохранить пресет"))
    assert d.presets.currentText() == "Рифф"
    QTimer.singleShot(10, d.actions.close)
    _press(d.manage)
    QTest.qWait(20)
    assert not d.overwrite.isEnabled() and d.rename.isEnabled()
    d.set_value(2, -1)
    assert d.overwrite.isEnabled()
    assert d.custom["Рифф"]["bands"][1][2] == 2
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.No)
    d.overwrite.trigger()
    assert d.custom["Рифф"]["bands"][1][2] == 2
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    d.overwrite.trigger()
    d.rename.trigger()
    assert d.presets.currentText() == "Ритм"
    d.flip()
    d.set_value(2, 1)
    d.flip()
    d.accept()
    w._save_song()
    w.player.eq, w.player.eq_banks = {}, {}
    w._restore_song(w.current)
    assert w.player.eq == {"guitar": (("peaking", 850, -3, 1),)}
    d = Equalizer(w)
    d.track.setCurrentIndex(d.track.findData("guitar"))
    assert d.presets.currentText() == "Ритм"
    d.track.setCurrentIndex(d.track.findData("vocals"))
    assert d.point == band()
    d.load_preset(d.presets.findData("Ритм"))
    assert d.bands == [band(850, -3), ["peaking", 4500, -1, 1, False]]
    d.show()
    _press(d.numbers[1])
    assert d.point[4]
    _press(d.numbers[1])
    assert not d.point[4]
    d.remove_preset.trigger()
    assert list(studio.stored("equalizer", {})) == ["Dev 202"]
    assert d.bands[0] == band(850, -3)
    d.reject()
    assert w.player.eq == {"guitar": (("peaking", 850, -3, 1),)}


def test_eq_export_opt_in_per_job(wave_window, monkeypatch, tmp_path):
    w = wave_window
    eq = {"guitar": (("peaking", 800, -4, 1),)}
    w.player.eq = eq
    w.info = SimpleNamespace()
    w.fill.setChecked(False)
    captured = []
    monkeypatch.setattr(gui, "target_path", lambda *args: tmp_path/"song_countin.wav")
    monkeypatch.setattr(gui, "multitrack_dir", lambda *args: tmp_path/"tracks")
    monkeypatch.setattr(w, "_run", lambda fn, track, s, *args, **kw: captured.append((fn, s.eq)))
    for mode in (0, 1, 2):
        for include in (True, False):
            defaults = []
            def choose():
                d = QApplication.activeModalWidget()
                d.modes.button(mode).click()
                d.boxes[gui.EXPORT_PARTS].setChecked(True)
                defaults.append((d.apply_eq.isEnabled(), d.apply_eq.isChecked()))
                d.apply_eq.setChecked(include)
                d.ok.click()
            QTimer.singleShot(5, choose)
            w._save()
            assert defaults == [(True, False)]
            assert captured[-1] == (gui.export_job if mode == 2 else gui.save_job, eq if include else {})
            assert w.settings().eq == eq
    monkeypatch.setattr(gui.QFileDialog, "getSaveFileName", lambda *args: (str(tmp_path/"part.wav"), "WAV (*.wav)"))
    w._export_selection((1., 2.))
    assert captured[-1] == (gui.save_job, {})
    w._export_selection((1., 2.), apply_eq=True)
    assert captured[-1] == (gui.save_job, eq)


def test_studio_reference_arrives_after_take(wave_window, tmp_path, monkeypatch):
    import soundfile as sf
    from PySide6.QtCore import QThreadPool
    from PySide6.QtWidgets import QApplication
    from countin.reamp import ReampDeck
    from countin.take_editor import TakeWave
    from countin.take_eq import GuitarEQ

    w = wave_window
    w.current.key = "reamp-late"
    from countin import audio_devices as audio
    audio.Route.cortex(audio.Device(0, "Test", "Quad Cortex mini", 8, 8, 48000)).save()
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    folder = tmp_path / "takes" / w.current.key / "1000-0-45000"
    folder.mkdir(parents=True)
    sf.write(folder / "take-1.wav", w.pcm[:2000, 0], w.sr)
    w._set_mode("reamp")
    panel = w.take_panel
    deck = panel.findChild(ReampDeck)
    wave = panel.findChild(TakeWave)
    eq = panel.findChild(GuitarEQ)
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert panel.can_play() and wave.reference is None
    _press(_button(panel, "Guitar Match"))
    assert not eq.auto.isEnabled() and gui._("Нет оригинальной гитары. Подготовьте дорожки в микшере.") == eq.hint.text()
    _press(_button(panel, "DI"))
    _press(_button(panel, "Wet · USB"))
    assert eq.direct_wet
    _press(_button(panel, "DI"))
    assert not deck.compare["original"].isEnabled()
    wave.grab()
    w.stem_cache = (0, {"guitar": w.pcm*.2, "vocals": w.pcm*.3})
    panel.stems_ready()
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert wave.reference is not None and deck.scene.accompaniment == "minus"
    assert eq.auto.isEnabled() and "Count-In" in eq.hint.text()
    _press(eq.monitor)
    assert eq.auto.isEnabled() and "Wet · USB" in eq.hint.text()
    eq.channel.activated.emit(eq.channel.findData("vocals"))
    assert not eq.auto.isEnabled() and "Wet" in eq.hint.text()
    _press(_button(panel, "DI"))
    assert not eq.auto.isEnabled() and "Wet · USB" in eq.hint.text()
    _press(_button(panel, "Wet · USB"))
    _press(eq.direct)
    assert eq.auto.isEnabled() and not eq.monitor.isChecked()
    assert deck.background.currentData() == "minus"
    deck.background.activated.emit(deck.background.findData("click"))
    assert deck.active == [False, False, False] and not deck.mine.muted
    deck.compare["original"].click()
    assert deck.active == [False, True, False]
    deck.compare["mine"].click()
    assert deck.active == [False, False, True]
    assert not deck.spread.isEnabled()
    deck.background.activated.emit(deck.background.findData("mix"))
    assert all(deck.active)
    deck.buttons[1][1].click()
    assert deck.active == [False, True, False]
    eq.channel.activated.emit(eq.channel.findData("vocals"))
    _press(eq.before)
    assert eq.key == "vocals" and eq.bypassed == {"vocals"}
    _press(eq.after)
    assert not eq.bypassed
    eq.direct_wet = True
    eq.choose("wet")
    assert not any(b.isEnabled() for b in (eq.before, eq.after, eq.amount, eq.edit))
    eq.direct_wet = False
    eq.sync()
    assert all(b.isEnabled() for b in (eq.before, eq.after, eq.amount, eq.edit))
    w._set_mode("play")


@pytest.fixture
def reamp_deck(wave_window, tmp_path, monkeypatch):
    import soundfile as sf
    from PySide6.QtCore import QThreadPool
    from countin.reamp import ReampDeck

    w = wave_window
    w.current.key = "pan-compare"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    folder = tmp_path / "takes" / w.current.key / "1000-0-45000"
    folder.mkdir(parents=True)
    sf.write(folder / "take-1.wav", w.pcm[:2000, 0], w.sr)
    w.stem_cache = (0, {"guitar": w.pcm*.2})
    w._set_mode("reamp")
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert w.take_panel.can_play()
    return w.take_panel.findChild(ReampDeck)


def test_reamp_match_panel_keeps_transport_and_route(wave_window, reamp_deck, monkeypatch):
    from countin import audio_devices
    from countin.audio_setup import AudioSetup
    from countin.reamp import RouteLabel
    from countin.take_editor import TakeWave
    from countin.take_eq import GuitarEQ
    from PySide6.QtWidgets import QProgressBar

    w = wave_window
    panel = w.take_panel
    eq = panel.findChild(GuitarEQ)
    wave = panel.findChild(TakeWave)
    match = _button(panel, "Guitar Match")
    play = _button(panel, "Играть")
    route = panel.findChild(RouteLabel)
    meters = panel.findChildren(QProgressBar)
    assert len(meters) == 3
    assert not eq.isVisible() and wave.isVisible() and route.isVisible()
    monkeypatch.setattr(audio_devices, "devices", lambda refresh: [])

    def check_route(dialog):
        setup = dialog.findChild(AudioSetup)
        assert all(field.isVisible() for field in (setup.output, setup.input, setup.send, setup.wet))
        _press(_button(dialog, "Закрыть"))

    _modal(lambda: _press(_button(panel, "Звук")), check_route)
    fader = reamp_deck.gains[0][0]
    fader.setValue(-7)
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    for size in [(1280, 720), (1920, 1080)]:
        w.resize(*size)
        QTest.qWait(120)
        def positions():
            QApplication.processEvents()
            assert all(m.isVisible() for m in meters)
            return [x.mapTo(w, QPoint()).toTuple() for x in (play, panel.repeat, fader, w.play_b)]
        initial, width = positions(), wave.width()
        _press(match)
        assert eq.isVisible() and positions() == initial
        assert 0 < wave.width() < width
        side = eq.width()
        _press(_button(panel, "Развернуть спектр"))
        assert positions() == initial and not wave.isVisible() and eq.width() > side
        _press(_button(panel, "Вернуть дорожки"))
        assert positions() == initial and wave.isVisible() and eq.width() == side
        _press(match)
        assert not eq.isVisible() and positions() == initial and wave.width() == width
        assert fader.value() == -7
    _press(match)
    _press(_button(panel, "Развернуть спектр"))
    w._set_mode("record")
    assert not eq.isVisible() and wave.isVisible() and not match.isVisible()
    w._set_mode("reamp")
    assert not match.isChecked() and not eq.isVisible() and wave.isVisible()


def test_reamp_matches_recorded_wet_only(wave_window, tmp_path, monkeypatch):
    import soundfile as sf
    from PySide6.QtCore import QThreadPool
    from countin.take_eq import GuitarEQ
    from countin.core import tone

    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    from countin import audio_devices as audio
    audio.Route.cortex(audio.Device(0, "Test", "Quad Cortex mini", 8, 8, 48000)).save()
    w.current.key = "saved-wet-match"
    w.sr = 48000
    w.pcm = np.zeros((45*w.sr, 2), np.float32)
    w.pcm[:w.sr] = np.random.default_rng(2).normal(0, .05, (w.sr, 2))
    w.stem_cache = (0, {"guitar": w.pcm})
    wet = tone.apply_curve(w.pcm[:w.sr], w.sr, (("peaking", 1000., -6., 1.),), lambda: None)
    folder = tmp_path / "takes" / w.current.key / f"{w.sr}-0-{len(w.pcm)}"
    folder.mkdir(parents=True)
    sf.write(folder / "take-1.wav", np.column_stack((np.zeros(w.sr), wet)), w.sr)
    w._set_mode("reamp")
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    eq = w.take_panel.findChild(GuitarEQ)
    _press(_button(w.take_panel, "Guitar Match"))
    _press(_button(w.take_panel, "DI"))
    assert not eq.auto.isEnabled() and gui._("Запись Wet") in eq.hint.text()
    _press(_button(w.take_panel, "Запись Wet"))
    _press(eq.auto)
    assert not eq.auto.isEnabled() and not w.take_panel.capturing()
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert eq.auto.isEnabled() and eq.levels is not None, eq.note.text()
    before = eq.state()
    _press(_button(w.take_panel, "Guitar Match"))
    assert not eq.isVisible() and eq.state() == before
    _press(_button(w.take_panel, "Guitar Match"))
    assert eq.isVisible() and eq.state() == before
    assert any(700 < f < 1500 and g > 1 for kind, f, g, q in eq.curve("wet"))
    assert not eq.curve("di")
    _press(_button(w.take_panel, "Wet · USB"))
    assert eq.direct.isChecked() and not eq.monitor.isChecked() and not eq.after.isEnabled()
    _press(eq.listen_eq)
    assert eq.monitor.isChecked() and eq.after.isEnabled() and not eq.listen_eq.isVisible()
    _press(eq.before)
    assert not eq.curve("wet")
    _press(eq.after)
    assert eq.curve("wet")
    w._set_mode("play")


def test_take_mute_matches_reamp_and_preserves_gain(wave_window, reamp_deck):
    from countin.editor_controls import Fader, Meter, MuteSlider

    w, deck = wave_window, reamp_deck
    _press(w.mix_shortcut)
    strip = w.take_panel.mix_strip
    mute, solo, _ = strip.controls
    fader, meter = strip.findChild(Fader), strip.findChild(Meter)
    mirror = deck.mine_controls[0]
    fader.setValue(-9)
    meter.show_level((.5, .7), 1.)
    _press(mute)
    assert deck.mine.muted and deck.buttons[2][0].isChecked()
    assert _displayed_db(fader) == _displayed_db(mirror) == gui.MUTE
    assert meter.level == meter.held == (0, 0)
    deck.buttons[2][0].click()
    assert not mute.isChecked() and not deck.mine.muted
    assert _displayed_db(fader) == _displayed_db(mirror) == -9
    assert deck.mine.level == pytest.approx(10**(-9/20))
    w.solo_b["bass"].click()
    assert strip.graphicsEffect() and _displayed_db(fader) == -9
    _press(solo)
    assert strip.graphicsEffect() is None and _displayed_db(fader) == -9
    w._clear_mixer()
    _press(w.mix_shortcut)
    assert strip.graphicsEffect() is None
    for i in (0, 1):
        gain = deck.names[i].parentWidget().findChild(MuteSlider)
        gain.setValue(-4)
        deck.buttons[i][0].click()
        assert _displayed_db(gain) == gui.MUTE
        deck.buttons[i][0].click()
        assert _displayed_db(gain) == -4
    w._set_mode("play")


def test_guitar_match_buttons(wave_window, tmp_path, monkeypatch):
    import soundfile as sf
    from PySide6.QtGui import QGuiApplication
    from countin.guitarmatch import GuitarMatchDialog
    w = wave_window
    w.sr = 44100
    w.pcm = np.random.default_rng(3).normal(0, .05, (w.sr * 4, 2)).astype("f")
    w.stem_cache = (0, {"guitar": w.pcm * .5})
    src, dest = tmp_path / "riff.wav", tmp_path / "matched.wav"
    sf.write(src, w.pcm * .45, w.sr)
    monkeypatch.setattr(gui.QFileDialog, "getOpenFileName", lambda *a: (str(src), ""))
    monkeypatch.setattr(gui.QFileDialog, "getSaveFileName", lambda *a: (str(dest), ""))
    copied = []
    monkeypatch.setattr(QGuiApplication, "clipboard", lambda: SimpleNamespace(setText=copied.append))
    _press(w.match_b)
    d = w.findChild(GuitarMatchDialog)
    assert d.isVisible() and not d.save_b.isEnabled()

    def wait():
        assert d.pool.waitForDone(10000)
        QApplication.processEvents()
        assert d.job is None

    _press(_button(d, "Выбрать файл…"))
    wait()
    assert d.result is not None, d.note.text()
    _press(d.copy_b)
    assert src.name in copied[-1]
    _press(d.graphic_b)
    assert d.pool.waitForDone(10000)
    _modal(QApplication.processEvents, lambda form: _press(_button(form, "Копировать настройки")))
    assert len(copied) == 2 and "Hz" in copied[-1]
    _press(d.save_b)
    assert sf.info(dest).frames == len(w.pcm)
    _press(d.add_b)
    wait()
    assert w.current.extra is not None
    _press(d.add_b)
    assert w.current.extra is None
    played = []
    monkeypatch.setattr(d.player, "play", lambda *args: played.append(args))
    _press(d.play_b)
    assert played[0][0].shape == w.pcm.shape and "eq" in played[0][1]
    d.eq_on.click()
    assert d.player.gains == {"eq": 1.}
    _press(d.exit_b)
    assert not d.isVisible()


def test_take_source_switch_preserves_audio_clock(wave_window, tmp_path, monkeypatch):
    import soundfile as sf
    from countin import audio_devices as audio, smoke, take_mix

    if gui.tone.native is None:
        pytest.skip("Requires the Rust extension built in the desktop CI job")
    w = wave_window
    w.current.key = "source-switch"
    w.sr = 48000
    w.pcm = np.zeros((45*w.sr, 2), "f")
    w.count_enabled.setChecked(True)
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    folder = tmp_path / "takes" / w.current.key / f"{w.sr}-0-{len(w.pcm)}"
    folder.mkdir(parents=True)
    data = np.tile(np.array([[.1, -.2, -.3]], dtype="f"), (5*w.sr, 1))
    sf.write(folder / "take.wav", data, w.sr, subtype="FLOAT")
    audio.Route(output="Test · Unplugged").save()
    starts = []
    original = take_mix.TakePlayer.play

    def observe(player, *args, **kwargs):
        starts.append(player)
        return original(player, *args, **kwargs)

    monkeypatch.setattr(take_mix.TakePlayer, "play", observe)
    with smoke.test_output() as output:
        _press(w.mode_buttons.group.button(1))
        panel = w.take_panel
        assert gui.QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
        di, wet = _button(panel, "DI"), _button(panel, "Wet")
        assert wet.isChecked()
        _press(_button(panel, "С миксом"))
        _press(panel.findChild(gui.QPushButton, "go"))
        assert gui.QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
        player, = starts
        stream = output.current
        for _ in range(5):
            stream.read()
        from PySide6.QtTest import QSignalSpy
        tick = QSignalSpy(panel.findChild(QTimer, "takeTransport").timeout)
        assert tick.wait(2000)
        for button in (wet, di, di, wet, wet, di):
            before = player.pos, player.frames_played, player._transport_revision
            _press(button)
            assert button.isChecked() and w.count_enabled.isChecked()
            assert starts == [player] and output.current is stream and stream.active
            assert (player.pos, player.frames_played, player._transport_revision) == before
            assert not w.lcd_time.text().strip().startswith("−")
            stream.read()
            block = stream.read()
            assert player.pos == before[0] + 2*stream.blocksize
            if button is wet:
                assert np.all(block[:, 1] < block[:, 0]) and np.max(block) < 0
            else:
                assert np.min(block) > 0
                np.testing.assert_array_equal(block[:, 0], block[:, 1])
        _press(_button(panel, "Стоп"))
        assert stream.closed


def test_record_incremental_paint_matches_rebuild(qt_app):
    from countin.take_editor import TakeWave
    wave = TakeWave()
    wave.resize(512, 192)
    wave.start_recording(48000, 48000, "DI + Wet")
    data = np.zeros((32000, 3), "f")
    data[::151, 0] = -.69
    data[::97, 2] = .85
    for end in (200, 235, 240, 25000, 32000):
        wave.monitor(data[:end])
        wave.grab()
        assert wave.painted_end == wave.live_end
    partial = wave.grab().toImage()
    wave.redraw()
    assert partial == wave.grab().toImage()
    wave.start_recording(48000, 48000, "DI + Wet")
    assert partial != wave.grab().toImage()
    wave.close()


@pytest.mark.parametrize("di,wet_channels", [(1, (3, 4)), (1, ()), (0, (3,)), (0, (3, 4)), (1, (3,))])
def test_studio_record_and_reamp_buttons(wave_window, tmp_path, monkeypatch, di, wet_channels):
    from dataclasses import replace
    import soundfile as sf
    from PySide6.QtCore import QThreadPool
    from countin import audio_devices as audio
    from countin.take_eq import GuitarEQ

    w = wave_window
    w.current.key = "record-and-reamp"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.count_enabled.setChecked(False)
    device = audio.Device(0, "Test", "Quad Cortex mini", 8, 8, 48000)
    route = replace(audio.Route.cortex(device), di=di, wet=wet_channels)
    route.save()
    streams = []

    class Duplex:
        active = False

        def __init__(self, sd, *, channels, callback, **kwargs):
            assert channels == (8, 8)
            self.callback = callback
            streams.append(self)

        def start(self):
            self.active = True

        def close(self):
            self.active = False

        def feed(self, block):
            out = np.zeros_like(block)
            timing = SimpleNamespace(outputBufferDacTime=0., inputBufferAdcTime=0.)
            flags = SimpleNamespace(input_overflow=False, output_underflow=False)
            try:
                self.callback(block, out, len(block), timing, flags)
            except audio.driver().CallbackStop:
                self.active = False
            return out

    monkeypatch.setattr(audio, "device_stream", Duplex)
    monkeypatch.setattr(audio, "devices", lambda refresh: [])
    _press(w.mode_buttons.group.button(1))
    panel = w.take_panel
    record = _button(panel, "Записать " + route.record_label)
    def wait_preparation():
        assert QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
        assert not panel.preparing()

    _press(record)
    wait_preparation()
    assert not panel.busy() and not streams and audio.Route.load() == route
    monkeypatch.setattr(audio, "devices", lambda refresh: [device])
    _press(record)
    wait_preparation()
    assert panel.capturing()
    _press(w.mode_buttons.group.button(2))
    assert w.mode_buttons.value() == w._take_mode == "record" and panel.capturing()
    _press(w.mode_buttons.group.button(0))
    assert w.mix_shortcut.isChecked() and w.play_console.isVisible() and panel.capturing()
    _press(w.mode_buttons.group.button(1))
    assert panel.isVisible() and panel.capturing() and not w.mix_shortcut.isChecked()
    signal = np.zeros((24000, 8), "f")
    signal[:, 0] = .2 * np.sin(np.arange(len(signal)) * .03)
    signal[:, 2:4] = [.1, -.1]
    assert not streams[-1].feed(signal).any()
    _press(next(b for b in panel.findChildren(gui.QPushButton, "transport")
                if b.accessibleName() == gui._("Стоп")))
    assert not streams[-1].active and not panel.busy()
    take, = (tmp_path / "takes").rglob("take-*.wav")
    recorded, rate = sf.read(take, always_2d=True)
    expected = ([0] if di else []) + [c-1 for c in wet_channels]
    assert rate == 48000 and np.array_equal(recorded, signal[:, expected])
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert _button(panel, "Wet").isChecked() == bool(wet_channels)
    assert _button(panel, "DI").isEnabled() == bool(di)
    if di and len(wet_channels) == 2:
        w.stem_cache = (0, {"guitar": w.pcm.copy()})
    _press(w.mode_buttons.group.button(2))
    if not di:
        assert not _button(panel, "Wet · USB").isEnabled()
        assert _button(panel, "Запись Wet").isChecked()
    if not di or len(wet_channels) != 2:
        _press(w.mode_buttons.group.button(0))
        return
    wait_preparation()
    eq = panel.findChild(GuitarEQ)
    _press(_button(panel, "Guitar Match"))
    _press(_button(panel, "DI"))
    _press(_button(panel, "Wet · USB"))
    assert eq.direct.isChecked()
    _press(eq.monitor)
    assert eq.monitor.isChecked() and not eq.direct.isChecked()
    _press(eq.direct)
    assert not eq.monitor.isChecked() and eq.direct.isChecked()
    _press(_button(panel, "Играть"))
    wait_preparation()
    assert panel.capturing() and len(streams) == 2
    live = streams[-1]
    for index, name in enumerate(("Wet · USB", "DI", "DI", "Wet · USB")):
        _press(_button(panel, name))
        assert live.active and len(streams) == 2
        block = live.feed(signal[:6000])
        if name == "DI":
            assert not block[:, 4].any() and np.max(np.abs(block[:, :2])) > .01
        else:
            assert not block[:, :2].any()
            expected = signal[index*6000:(index+1)*6000, 0]
            assert np.corrcoef(block[:, 4], expected)[0, 1] > .99
    assert eq.auto.isEnabled() and not eq.monitor.isChecked()
    from countin.core import eqmatch
    eq.levels = eqmatch.bands(signal[:, 2], rate).tolist()
    _press(eq.auto)
    assert not eq.auto.isEnabled() and not _button(panel, "Сохранить результат").isEnabled()
    for control in (eq.monitor, eq.direct):
        _press(control)
        assert eq.note.text() == gui._("Слушаю возврат Wet…")
    assert live.active and len(streams) == 2
    _press(_button(panel, "DI"))
    _press(_button(panel, "Wet · USB"))
    assert eq.auto.isEnabled() and not eq.monitor.isChecked()
    _press(_button(panel, "Сохранить результат"))
    sent = streams[-1].feed(signal)
    assert np.max(np.abs(sent[:, 4])) > .01
    assert not sent[:, [0, 1, 2, 3, 5, 6, 7]].any()
    _press(_button(panel, "Стоп"))
    assert not streams[-1].active and not panel.busy()
    wet, = (tmp_path / "takes").rglob("reamp-*.wav")
    assert np.array_equal(sf.read(wet)[0], signal[:, [0, 2, 3]])
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    _press(_button(panel, "Запись Wet"))
    assert _button(panel, "Запись Wet").isChecked()
    eq.gain = -3.
    eq.sync()
    assert eq.state()["normalize"]
    eq.match_level.click()
    assert not eq.state()["normalize"]
    eq.match_level.click()
    assert eq.state()["normalize"]
    _press(_button(panel, "DI"))
    _press(w.mode_buttons.group.button(1))
    _press(_button(panel, "Wet"))
    assert _button(panel, "Wet").isChecked()
    _press(w.mode_buttons.group.button(0))


def test_studio_controls(wave_window, reamp_deck, monkeypatch, tmp_path):
    from countin.take_eq import GuitarEQ
    from countin import audio_devices
    from countin.take_editor import TakeWave
    w = wave_window
    panel = w.take_panel
    wave = panel.findChild(TakeWave)
    eq = panel.findChild(GuitarEQ)
    _press(_button(panel, "В начало"))
    assert wave.cursor_frame == 0
    assert not eq.auto.isEnabled() and "Wet Return" in eq.hint.text()
    _press(_button(panel, "Guitar Match"))
    _modal(lambda: _press(eq.edit), lambda editor: _press(editor.numbers[0]))
    for row, channel in enumerate([reamp_deck.scene.backing, reamp_deck.scene.reference, reamp_deck.mine]):
        solo = reamp_deck.buttons[row][1]
        _press(solo)
        assert channel.solo and not channel.muted
        _press(solo)
        assert not channel.solo
    _press(w.mode_buttons.group.button(1))
    for name, zoom in [("+", 2), ("−", 1), ("+", 2), ("1×", 1)]:
        _press(_button(panel, name))
        assert wave.zoom == zoom
    trim = _button(panel, "Обрезка")
    options = _button(panel, "Настройки дубля")
    _press(trim)
    assert trim.isChecked() and wave.trimming
    _press(_button(panel, "Авто"))
    assert wave.span[1] > wave.span[0]
    _press(_button(panel, "Сбросить"))
    assert wave.span == (0, wave.frames)
    _press(_button(panel, "После обрезки"))
    _press(_button(panel, "Применить"))
    assert wave.span == (0, wave.frames)
    _press(options)
    assert not wave.trimming and options.isChecked()
    monkeypatch.setattr(audio_devices, "devices", lambda refresh: [])
    def routing(dialog):
        _press(_button(dialog, "Обновить"))
        _modal(lambda: _press(_button(dialog, "Диагностика")),
               lambda form: _press(_button(form, "Закрыть")))
        _press(_button(dialog, "Закрыть"))

    _modal(lambda: _press(_button(panel, "Звук")), routing)
    _modal(lambda: _press(_button(panel, "Свойства")), lambda d: _press(_button(d, "Применить")))
    assert gui.QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    each = next(b for b in panel.findChildren(gui.QCheckBox) if b.text() == gui._("Отсчёт перед каждым кругом"))
    each.click()
    assert w.loop_count_a.isChecked() == each.isChecked()
    export = tmp_path / "export.wav"
    monkeypatch.setattr(gui.QFileDialog, "getSaveFileName", lambda *a: (str(export), "WAV"))
    _press(_button(panel, "С миксом"))
    from countin import takes
    with monkeypatch.context() as patch:
        def wait_for_cancel(job, *args):
            assert job.cancelled.wait(3)
            job.check_cancel()

        patch.setattr(takes, "export_take", wait_for_cancel)
        _modal(lambda: _press(_button(panel, "Экспорт WAV")),
               lambda d: _press(_button(d, "Отмена")))
        assert not export.exists()
    _press(_button(panel, "Экспорт WAV"))
    # The modal export accepts only after publishing the complete file.
    assert export.exists()
    import soundfile as sf
    assert sf.info(export).frames == wave.frames
    _press(_button(panel, "Только дубль"))
    _press(options)
    _press(_button(panel, "С миксом"))
    assert not _button(panel, "Только дубль").isChecked()
    _press(_button(panel, "Только дубль"))
    assert _button(panel, "С миксом").isChecked()
    metro = _button(panel, "Только метроном")
    _press(metro)
    assert metro.isChecked()
    _press(_button(panel, "DI"))
    assert _button(panel, "DI").isChecked()
    assert not _button(panel, "Записать DI").isEnabled()
    _press(w.mode_buttons.group.button(0))


def test_studio_spread_and_restore(wave_window, reamp_deck):
    w, deck = wave_window, reamp_deck
    from countin.editor_controls import Fader
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    w.resize(1280, 720)
    QApplication.processEvents()
    assert deck.background.geometry().right() < deck.spread.x() < deck.swap.x()
    for i, (gain, db) in enumerate(deck.gains):
        assert isinstance(gain, Fader) and gain.geometry().right() < db.x()
        assert gain.parentWidget().rect().contains(db.geometry())
        assert deck.buttons[i][0].geometry().bottom() < gain.y()
        _press(db)
        QTest.keyClicks(db.editor, "-7")
        QTest.keyClick(db.editor, Qt.Key_Return)
        assert gain.value() == -7 and db.text() == "-7" + gui._(" дБ")
        gain.setValue(gain.minimum())
        assert deck.buttons[i][0].isChecked() and "−∞" in db.text()
        _press(deck.buttons[i][0])
        assert gain.value() == -7
        QTest.mouseDClick(gain, Qt.LeftButton)
        assert gain.value() == 0 and db.text() == "0" + gui._(" дБ")
    backing, original, mine = deck.pans
    backing.setValue(15)
    original.setValue(-12)
    mine.setValue(24)
    deck.compare["both"].click()
    assert deck.spread.isEnabled() and not deck.swap.isEnabled()
    deck.spread.click()
    assert (deck.scene.backing.pan, deck.scene.reference.pan, deck.mine.pan) == (15, -70, 70)
    mine.setValue(46)
    deck.swap.click()
    assert (original.value(), mine.value()) == (46, -70)
    deck.spread.click()
    assert (original.value(), mine.value()) == (-12, 24)
    deck.spread.click()
    deck.compare["original"].click()
    assert not deck.spread.isChecked() and not deck.swap.isEnabled()
    assert (original.value(), mine.value()) == (-12, 24)
    deck.compare["both"].click()
    deck.spread.click()
    deck.monitoring(True, True)
    assert not deck.spread.isEnabled() and "Count-In" in deck.spread.toolTip()
    assert (original.value(), mine.value()) == (-12, 24)
    deck.monitoring(False, False)
    assert not deck.spread.isEnabled()
    deck.monitoring(False, True)
    deck.spread.click()
    assert deck.spread.isChecked()
    w._set_mode("record")
    assert (original.value(), mine.value()) == (-12, 24)
    w._set_mode("play")


@pytest.mark.parametrize("has_take", [False, True])
def test_open_studio_and_switch_repeat(wave_window, tmp_path, monkeypatch, has_take):
    import soundfile as sf
    from PySide6.QtCore import QThreadPool
    from PySide6.QtWidgets import QApplication

    w = wave_window
    w.current.key = "empty-studio"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    if has_take:
        folder = tmp_path / "takes" / w.current.key / "1000-0-45000"
        folder.mkdir(parents=True)
        sf.write(folder / "take-1.wav", w.pcm[:2000, 0], w.sr)
    _press(w.mode_buttons.group.button(2))
    panel = w.take_panel
    assert panel is not None and not panel.busy()
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert panel.can_play() == has_take
    assert w.loop_b.isEnabled() == has_take
    assert w.loop_b.isChecked() == panel.repeat.isChecked()
    previous = panel.repeat.isChecked()
    w.loop_b.click()
    assert panel.repeat.isChecked() == (not previous if has_take else previous)
    assert w.loop_b.isChecked() == panel.repeat.isChecked()
    _press(w.mode_buttons.group.button(1))
    assert w.take_panel is panel and not panel.capturing()
    _press(w.mode_buttons.group.button(0))
    assert not w.loop_b.isChecked()


@pytest.mark.parametrize("size", [(1280, 720), (1440, 900), (1920, 1080)])
def test_studio_transport_stays_put(wave_window, tmp_path, monkeypatch, size):
    from countin.take_editor import TakeWave

    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.current.key = "studio-geometry"
    w.setStyleSheet(gui.style_sheet(QApplication.instance()))
    w.resize(*size)

    def geometry():
        QTest.qWait(30)
        controls = (w.wave, w.wave.overview, w.mode_buttons, w.mix_shortcut,
                    w.reset_tempo_map_b, w.play_b, w.lcd_time, w.speed_presets[90], w.speed_spin)
        return {i: (widget.mapTo(w, QPoint()).toTuple(), widget.size().toTuple())
                for i, widget in enumerate(controls)}

    QTest.qWait(100)  # Let font and splitter changes from the initial resize settle.
    initial = geometry()
    for button in [*w.mode_buttons.group.buttons(), w.mix_shortcut]:
        assert button.height() >= 36
    assert w.speed_presets[95].isVisible()
    for mode in ("record", "reamp", "record", "play"):
        w._set_mode(mode)
        assert w._take_mode == mode
        assert geometry() == initial
        if mode == "play":
            continue
        wave = w.take_panel.findChild(TakeWave)
        if mode == "record":
            wave.start_recording(48000, 48000)
            wave.monitor(np.linspace(-.1, .1, 24000, dtype=np.float32))
            assert wave.live_frames == 24000
        for state in ((("● REC", .5) if mode == "record" else ("Wet", 3.)), None):
            if not state and wave.live:
                wave.end_recording()
            w.session_status = state
            w._nav_changed()
            assert geometry() == initial
            if state:
                assert state[0] in w.lcd_bar.text()
                assert w.lcd_time.text().strip() == gui.fmt_time(state[1])[:-1]
        w.mix_shortcut.click()
        assert geometry() == initial
        w.mix_shortcut.click()
        assert geometry() == initial


def test_take_focus_tracks_and_undo(wave_window, qt_app, tmp_path, monkeypatch):
    import soundfile as sf
    from PySide6.QtCore import QThreadPool
    from PySide6.QtWidgets import QPushButton
    from countin import take_editor

    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.current.key = "studio-layout"
    root = tmp_path / "takes" / w.current.key / "1000-0-45000"
    root.mkdir(parents=True)
    for n in (2000, 4000):
        sf.write(root / f"{n}.wav", np.zeros(n, dtype="f"), 48000)
    w.resize(1280, 720)
    w._set_mode("record")
    panel = w.take_panel
    tracks = panel.findChild(take_editor.TrackList)
    wave = panel.findChild(take_editor.TakeWave)

    def check(count):
        qt_app.processEvents()
        assert QThreadPool.globalInstance().waitForDone(5000)
        qt_app.processEvents()
        assert tracks.count() == count
        assert tracks.isVisible() == (count > 1)
        assert wave.tracks is (tracks if count > 1 else None)
        if count:
            assert wave.frames == int(tracks.currentItem().data(Qt.UserRole).stem)
        else:
            assert not wave.frames

    tracks.setCurrentRow(1)
    tracks.setCurrentRow(0)
    check(2)
    w._set_mode("reamp")
    qt_app.processEvents()
    assert tracks.isVisible() and wave.tracks is None
    assert tracks.mapTo(panel, tracks.rect().topLeft()).x() < wave.mapTo(panel, wave.rect().topLeft()).x()
    assert all(tracks.itemWidget(tracks.item(i)).thumb.isVisible() for i in range(2))
    tracks.setCurrentRow(1)
    assert QThreadPool.globalInstance().waitForDone(5000)
    qt_app.processEvents()
    assert wave.frames == int(tracks.currentItem().data(Qt.UserRole).stem)
    w.mix_shortcut.click()
    w.mix_shortcut.click()
    assert tracks.currentRow() == 1 and tracks.isVisible()
    w._set_mode("record")
    check(2)
    assert not tracks.itemWidget(tracks.currentItem()).thumb.isVisible()
    card = tracks.itemWidget(tracks.currentItem())
    _press(card.fav)
    assert card.meta.get("star")
    trash = card.findChild(QPushButton, "trash")
    assert trash.isVisible() and tracks.viewport().rect().contains(trash.mapTo(tracks.viewport(), trash.rect().bottomRight()))
    trash.click()
    check(1)
    single, = [b for b in panel.findChildren(QPushButton, "trash") if b.isVisible()]
    single.click()
    check(0)
    undo = next(b for b in panel.findChildren(QPushButton) if b.text() == gui._("Отменить"))
    undo.click()
    check(1)
    undo.click()
    check(2)
    assert len(list(root.glob("*.wav"))) == 2
    _press(tracks.itemWidget(tracks.currentItem()).trash)
    check(1)
    monkeypatch.setattr(gui.QInputDialog, "getItem", lambda *a: (a[3][0], True))
    _press(_button(panel, "Настройки дубля"))
    _press(_button(panel, "Корзина"))
    check(2)


def test_take_preview_follows_song_time():
    from countin import take_editor, take_playback

    preview = SimpleNamespace(clock=take_playback.mapping(10., 50, {}), origin=2.,
                              duration=2., peaks=np.ones(100, dtype="f"))
    clock = take_playback.mapping(10., 100, {})
    assert take_editor.TrackPreview.aligned(preview, clock, 4., 6., 400, 0) is None
    for shift in (0, 100):
        values = take_editor.TrackPreview.aligned(preview, clock, 0., 4., 400, shift)
        first = 100 + shift // 20
        assert np.array_equal(np.flatnonzero(values), np.arange(first, first+100))


def test_reset_song_only_after_confirmation(wave_window, monkeypatch, tmp_path):
    import soundfile as sf
    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "editor")
    sf.write(w.current.path, w.pcm, 44100)
    key = w.current.key = songs.key(w.current.path)
    songs.save(key, {"speed": 75})
    songs.save("other", {"speed": 85})
    w._set_speed(75)
    w.pans["guitar"].setValue(40)
    w.current.edits = (timeline.Edit(1., 2.),)
    w.song_timer.start()
    w._enable()
    assert w.reset_song_a.isEnabled()
    monkeypatch.setattr(gui.QMessageBox, "question", lambda *_: gui.QMessageBox.Cancel)
    w.reset_song_a.trigger()
    assert songs.load(key) == {"speed": 75} and w.speed == 75
    w.models_warm = True
    monkeypatch.setattr(gui, "ensure_assets", lambda *_: True)
    monkeypatch.setattr(w.analysis_pool, "start", lambda job: None)
    dialog = gui.PrefsDialog(w)
    dialog.show()
    assert dialog.pool.waitForDone(5000)
    dialog.song_options.scope.group.button(1).click()
    QApplication.processEvents()
    assert dialog.song_options.reset_song.isVisible()
    monkeypatch.setattr(gui.QMessageBox, "question", lambda *_: gui.QMessageBox.Yes)
    QTest.mouseClick(dialog.song_options.reset_song, Qt.LeftButton)
    assert not dialog.isVisible()
    w._flush_song()
    assert songs.load(key) == {} and songs.load("other") == {"speed": 85}
    assert w.speed == 100 and not w.current.edits and w.pans["guitar"].value() == 0
    assert songs.key(w.current.path) == key


def test_save_name_and_folder(wave_window, mixer_theme, qt_app, tmp_path, monkeypatch):
    info = gui.io.AudioInfo(44100, 2, tags={"artist": "Artist", "album": "Live", "date": "2008"})
    root = tmp_path / "My exports"
    monkeypatch.setattr(gui.QFileDialog, "getExistingDirectory", lambda *_: str(root))

    def dialog():
        d = gui.ExportDialog(wave_window, lambda fmt, multi, split: tmp_path / (
            "Song_tracks" if multi else "Song_countin" + gui.io.FORMATS[fmt or info.format]), source=info)
        d.resize(640, 400)
        d.show()
        QTest.qWait(20)
        return d

    def enter(d, name):
        d.name_l.selectAll()
        QTest.keyClicks(d.name_l, name)

    d = dialog()
    d.pick_folder.click()
    assert d.destination.parent == root
    for bad in ("..", "../escape", "a/b", "NUL", "bad*"):
        enter(d, bad)
        assert not d.ok.isEnabled() and d.destination is None
    enter(d, "Practice 1")
    d.fmt.group.button(d.fmt.values.index("alac")).click()
    assert d.destination == root / "Practice 1.m4a"
    d.modes.button(2).click()
    enter(d, "Drums")
    assert d.destination == root / "Drums"
    d.modes.button(0).click()
    assert d.name_l.text() == "Practice 1"
    d.folder_settings.click()
    QTest.qWait(15)
    assert d.scroll.horizontalScrollBar().maximum() == 0
    d.group.click()
    d.open_after.click()
    d.remember.click()
    d.ok.click()
    assert d.isVisible() and d.destination == root / "Artist/2008 - Live/Practice 1.m4a"
    d.reject()
    assert gui.output_prefs() == (None, None) and gui.pref_bool(gui.OUT_REVEAL, True)
    for persist in (False, True):
        d = dialog()
        assert d.destination.parent == tmp_path
        d.folder_settings.click()
        d.to_dir.click()
        d.group.click()
        d.open_after.click()
        d.remember.setChecked(persist)
        d.ok.click()
        assert d.destination.parent == root / "Artist/2008 - Live"
        d.ok.click()
        assert d.result() == gui.QDialog.Accepted
        assert gui.pref_bool(gui.OUT_REVEAL, True) != persist
        assert gui.output_prefs()[0] == (root if persist else None)
    d = dialog()
    assert d.destination.parent == root / "Artist/2008 - Live"
    d.folder_settings.click()
    d.next_to.click()
    assert d.destination.parent == tmp_path
    d.reject()


def test_export_sizes_and_per_format_settings(qt_app, tmp_path):
    def dialog():
        return gui.ExportDialog(None, lambda *_: tmp_path / "out.wav",
                                source=gui.io.AudioInfo(96000, 2, "flac", 24))
    d = dialog()
    d.resize(640, 400)
    d.show()
    for mode in (2, 1, 0):
        d.modes.button(mode).click()
        QTest.qWait(10)
        assert d.scroll.horizontalScrollBar().maximum() == 0
        assert d.ok.isVisible() and d.rect().contains(d.ok.geometry())
        assert d.limit_click.isVisible() == (mode == 0)
    d.rate.setCurrentIndex(d.rate.findData(44100))
    d.quality.setCurrentIndex(d.quality.findData(16))
    d.limit_click.click()
    d.reject()
    d = dialog()
    d.show()
    assert d.rate.currentData() == 0 and d.limit_click.isChecked()
    d.rate.setCurrentIndex(d.rate.findData(88200))
    d.quality.setCurrentIndex(d.quality.findData(24))
    d.fmt.group.button(d.fmt.values.index("mp3")).click()
    assert d.rate.findData(96000) == -1
    d.rate.setCurrentIndex(d.rate.findData(48000))
    d.quality.setCurrentIndex(d.quality.findData(192))
    d.limit_click.click()
    d.ok.click()
    d = dialog()
    assert (d.rate.currentData(), d.quality.currentData()) == (48000, 192)
    assert not d.limit_click.isChecked()
    d.fmt.group.button(d.fmt.values.index("flac")).click()
    assert (d.rate.currentData(), d.quality.currentData()) == (88200, 24)
    d.reject()


@pytest.fixture(params=[True, False], ids=["dark", "light"])
def mixer_theme(request, wave_window, qt_app, monkeypatch):
    from countin import theme
    monkeypatch.setattr(gui, "is_dark", lambda app: request.param)
    monkeypatch.setattr(theme, "is_dark", lambda app: request.param)
    wave_window.setStyleSheet(gui.style_sheet(qt_app))
    qt_app.processEvents()


def _drag_from_mute(fader):
    from PySide6.QtWidgets import QStyle, QStyleOptionSlider

    assert fader.isEnabled() and _displayed_db(fader) == fader.minimum()
    opt = QStyleOptionSlider()
    fader.initStyleOption(opt)
    left = fader.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, fader).center()
    QTest.mousePress(fader, Qt.LeftButton, pos=left)
    assert fader.muted
    middle = QPoint(fader.width()//2, left.y())
    QTest.mouseMove(fader, middle)
    QTest.mouseRelease(fader, Qt.LeftButton, pos=middle)
    assert not fader.muted and abs(fader.value() - (fader.maximum()+fader.minimum())/2) <= 1
    assert _displayed_db(fader) == fader.value()


def test_muted_drag_instruments_and_click(wave_window, mixer_theme):
    w = wave_window
    w.stem_cache = (0, {k:w.pcm for k, *_ in gui.PARTS})
    for name, fader in w.parts.items():
        fader.setValue(-4)
        mute = w.mute_b[name]
        mute.click()
        _drag_from_mute(fader)
        assert not mute.isChecked()
        db = fader.value()
        assert w.player.gains[name] == pytest.approx(10**(db/20))
        mute.click()
        mute.click()
        assert _displayed_db(fader) == db
        mute.click()
        QTest.keyClick(fader, Qt.Key_Left)
        assert mute.isChecked() and fader.value() == db
        QTest.keyClick(fader, Qt.Key_Right)
        assert not mute.isChecked() and fader.value() == fader.minimum()+1
        mute.click()
        QTest.mouseClick(fader, Qt.LeftButton, pos=fader.rect().center())
        assert not mute.isChecked() and abs(fader.value() - db) <= 1


def test_muted_drag_guitar_strip(wave_window, mixer_theme, reamp_deck):
    from countin.editor_controls import Fader
    w = wave_window
    _press(w.mix_shortcut)
    strip = w.take_panel.mix_strip
    fader = strip.findChild(Fader)
    fader.setValue(-6)
    _press(strip.controls[0])
    _drag_from_mute(fader)
    assert not reamp_deck.mine.muted
    assert reamp_deck.mine.level == pytest.approx(10**(fader.value()/20))
    assert _displayed_db(reamp_deck.mine_controls[0]) == fader.value()
    reamp_deck.monitoring(True, True)
    assert not reamp_deck.mine_controls[0].isEnabled()


def test_eq_transport_song(transport_window, mixer_theme):
    from countin import smoke
    from countin.equalizer import Equalizer
    w = transport_window
    w.count_enabled.setChecked(False)
    w._set_speed(100)
    w._to_start()
    w._refresh()
    with smoke.test_output() as output:
        dlg = Equalizer(w)
        dlg.show()
        QTest.qWait(30)
        try:
            assert abs((dlg.home.x()+dlg.loop.geometry().right())/2 - dlg.width()/2) <= 3
            assert dlg.play.width() == dlg.play.height() > dlg.stop.width()
            assert all(not b.icon().isNull() for b in dlg.controls.values())
            _press(dlg.play)
            for _ in range(300):
                if w.play_start is not None:
                    break
                QTest.qWait(10)
            assert output.current and output.current.active
            for _ in range(36):
                assert np.any(output.current.read())
            for _ in range(100):
                if dlg.play.property("playState") == "pause" and (w.wave.cursor_t or 0) > 0:
                    break
                QTest.qWait(10)
            assert dlg.play.property("playState") == "pause"
            at = w.wave.cursor_t
            assert at > 0
            QTest.keyClick(dlg, Qt.Key_Space)
            assert output.current.closed and dlg.paused_at == at
            _press(dlg.play)
            assert output.current.active and w.player.pos >= round(at*w.sr)-1
            _press(dlg.stop)
            assert output.current.closed and dlg.paused_at is None
            w.wave.sel = (1., 3.)
            dlg.tick()
            _press(dlg.loop)
            assert w.loop_on and w.loop == (1., 3.) and dlg.loop.isChecked()
            _press(dlg.loop)
            assert not w.loop_on and not dlg.loop.isChecked()
            _press(dlg.home)
            assert w.wave.play_t == 0 and w.play_start is None
        finally:
            w._stop()
            dlg.reject()


def test_eq_transport_take(transport_window, mixer_theme, tmp_path, monkeypatch):
    import soundfile as sf
    from countin import smoke, equalizer

    w = transport_window
    w.current.key = "eq-transport"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    folder = tmp_path / "takes" / w.current.key / f"{w.sr}-0-{len(w.pcm)}"
    folder.mkdir(parents=True)
    sf.write(folder / "take.wav", np.full((3*w.sr, 2), .1, np.float32), w.sr)
    with smoke.test_output() as output:
        _press(w.mode_buttons.group.button(1))
        panel = w.take_panel
        assert gui.QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
        _press(_button(panel, "С миксом"))
        dlg = equalizer.Equalizer(w, take=(equalizer.initial(None), lambda *_: None))
        dlg.show()
        QTest.qWait(30)
        try:
            _press(dlg.loop)
            assert panel.repeat.isChecked()
            _press(dlg.play)
            for _ in range(300):
                if panel.busy() and dlg.home.isEnabled() and dlg.play.property("playState") == "pause":
                    break
                QTest.qWait(10)
            assert panel.busy() and w.player.stream is None
            assert any(np.any(output.current.read()) for _ in range(20))
            _press(dlg.home)
            QTest.keyClick(dlg, Qt.Key_Space)
            assert not panel.busy() and output.current.closed
            _press(dlg.play)
            for _ in range(300):
                if panel.busy() and dlg.stop.isEnabled():
                    break
                QTest.qWait(10)
            assert panel.busy()
            _press(dlg.stop)
            assert not panel.busy() and output.current.closed and w.player.stream is None
        finally:
            panel.finish()
            dlg.reject()


@pytest.mark.parametrize("reuse", [True, False])
def test_record_reuses_play_or_joins_warmup(wave_window, tmp_path, monkeypatch, reuse):
    """Press during conversion, before the worker can finish. No input opens on tab change."""
    import threading
    import time
    from countin import audio_devices as audio, takes, preview
    from countin.jobs import Job

    w = wave_window
    w.current.key = "record-ready"
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.count_enabled.setChecked(False)
    w.speed = 80
    w.pcm[:, :] = np.sin(np.arange(len(w.pcm))[:, None]*.5)*.15
    w.stem_cache = (0, {"guitar": w.pcm*.5})
    device = audio.Device(0, "Test", "Quad Cortex mini", 8, 8, 48000)
    route = audio.Route.cortex(device)
    route.save()
    monkeypatch.setattr(audio, "devices", lambda refresh: [device])
    memo = w.preview_audio
    if reuse:
        preview.preview_job(Job(None), w.current, w._playback_settings(), w.pcm, w.sr, w.stem_cache,
                            False, audio_memo=memo)
        assert "audio" in memo
    rendering, proceed = threading.Event(), threading.Event()
    conversions, stretches, opened = [], [], []
    convert, stretch = takes.resample, preview.stretch_preview

    def converting(x, sr, rate):
        if sr != rate:
            conversions.append((sr, rate))
            rendering.set()
            assert proceed.wait(5)
        return convert(x, sr, rate)

    def stretching(*args, **kwargs):
        stretches.append(True)
        return stretch(*args, **kwargs)

    def stream(sd, *, capture, **kwargs):
        opened.append(capture)
        return SimpleNamespace(active=True, start=lambda: None, close=lambda: None)

    monkeypatch.setattr(preview, "stretch_preview", stretching)
    monkeypatch.setattr(takes, "resample", converting)
    monkeypatch.setattr(audio, "device_stream", stream)

    def wait(condition):
        until = time.monotonic()+6
        while not condition() and time.monotonic() < until:
            QTest.qWait(5)
            time.sleep(.005)
        assert condition()

    _press(w.mode_buttons.group.button(1))
    panel = w.take_panel
    try:
        wait(rendering.is_set)
        assert not opened and not panel.preparing()
        _press(_button(panel, "Записать " + route.record_label))
        assert panel.preparing() and not opened
    finally:
        proceed.set()
    for i in range(2):
        if i:
            _press(_button(panel, "Записать " + route.record_label))
        wait(panel.capturing)
        assert len(opened) == i+1
        cap = opened[-1]
        assert cap.sr == 48000 and cap.lap == round(45/.8*48000)
        assert np.max(np.abs(cap.mix.base)) > .1
        assert len(cap.mix.stems["guitar"][0]) == cap.lap
        panel.finish()
    assert conversions == [(1000, 48000)]*2
    assert len(stretches) == int(not reuse)


@pytest.mark.parametrize("action", ["toggle", "mouse", "press"])
def test_mode_selection_opens_panel_on_first_action(wave_window, tmp_path, monkeypatch, action, mixer_theme):
    from PySide6.QtGui import QAccessible, QAccessibleActionInterface
    from PySide6.QtTest import QSignalSpy
    w = wave_window
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    w.current.key = "first-mode"
    buttons = w.mode_buttons.group.buttons()
    changes = []
    original = w._set_mode

    def track_selection(mode):
        changes.append(mode)
        original(mode)

    monkeypatch.setattr(w, "_set_mode", track_selection)

    def activate(button):
        assert button.isEnabled() and button.isVisible()
        if action == "mouse":
            _press(button)
        else:
            interface = QAccessible.queryAccessibleInterface(button).actionInterface()
            name = (QAccessibleActionInterface.toggleAction() if action == "toggle"
                    else QAccessibleActionInterface.pressAction())
            released = QSignalSpy(button.released)
            interface.doAction(name)
            if button.isDown():
                assert released.wait(2000)
        QApplication.processEvents()

    def check(mode, mixer=False):
        assert w.mode_buttons.value() == w._take_mode == mode
        assert w.mix_shortcut.isChecked() == mixer
        assert w.mix_shortcut.isEnabled() == (mode != "play")
        studio = mode != "play" and not mixer
        assert w.console.widget() is (w.studio_console if studio else w.play_console)
        assert w.play_console.isVisible() != studio
        if studio:
            assert w.take_panel.isVisible()
            assert w.take_panel.findChild(gui.QPushButton, "record").isVisible() == (mode == "record")

    check("play")
    # Space is the global transport shortcut even when a tab has focus.
    played = []
    monkeypatch.setattr(w, "_play", lambda: played.append(True))
    QTest.keyClick(buttons[1], Qt.Key_Space)
    assert played == [True]
    check("play")
    for index in (1, 2, 0, 2, 1, 0):
        mode = w.mode_buttons.values[index]
        changes.clear()
        activate(buttons[index])
        check(mode)
        assert changes == [mode]
        if index:
            activate(w.mix_shortcut)
            check(mode, True)
            activate(w.mix_shortcut)
            check(mode)
    activate(buttons[1])
    activate(w.mix_shortcut)
    activate(buttons[2])
    check("reamp")
    activate(w.mix_shortcut)
    _press(buttons[2])  # Clicking the selected mode also closes the mixer.
    check("reamp")
    activate(w.mix_shortcut)
    activate(buttons[0])
    check("play")


def test_record_wet_spread_stereo_and_restore(wave_window, tmp_path, monkeypatch, mixer_theme):
    import soundfile as sf
    from countin import audio_devices as audio, smoke

    if gui.tone.native is None:
        pytest.skip("Native output required")
    w = wave_window
    w.current.key = "record-pan"
    w.sr = 48000
    w.pcm = np.full((45*w.sr, 2), .2, "f")
    w.stem_cache = None
    w.count_enabled.setChecked(False)
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    folder = tmp_path / "takes" / w.current.key / f"{w.sr}-0-{len(w.pcm)}"
    folder.mkdir(parents=True)
    data = np.tile(np.array([[-.2, .06, .06]], dtype="f"), (5*w.sr, 1))
    sf.write(folder / "take.wav", data, w.sr, subtype="FLOAT")
    audio.Route(output="Test · Unplugged").save()
    with smoke.test_output() as output:
        _press(w.mode_buttons.group.button(1))
        panel = w.take_panel
        assert gui.QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
        mine = panel.mix_strip.controls[2]
        mine.setValue(-20)
        spread = _button(panel, "↔ " + gui._("Разнести"))
        swap = _button(panel, "Поменять гитары местами")
        assert not swap.isEnabled()
        _press(panel.findChild(gui.QPushButton, "go"))
        assert gui.QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
        assert output.current.active and not spread.isEnabled()
        # Separation finishes after this audition has already loaded the unseparated mix.
        w.stem_cache = (0, {"guitar": w.pcm})
        panel.sync_spread()
        assert not spread.isEnabled()
        _press(_button(panel, "Стоп"))
        assert spread.isEnabled()
        w.pans["guitar"].setValue(15)
        _press(panel.findChild(gui.QPushButton, "go"))
        assert gui.QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
        stream = output.current

        def read():
            assert stream is output.current and stream.active
            for _ in range(5):
                samples = stream.read()
            return samples[-1]

        initial = read()
        _press(spread)
        assert (w.pans["guitar"].preview_pan, mine.preview_pan) == (-70, 70)
        assert w.settings().pans["guitar"] == 15 and mine.value() == -20
        left, right = read()
        assert left > 1.6 * right > 0
        _press(swap)
        np.testing.assert_allclose(read(), [right, left], atol=1e-5)
        _press(spread)
        np.testing.assert_allclose(read(), initial, atol=1e-5)
        assert w.pans["guitar"].preview_pan is mine.preview_pan is None
        _press(spread)
        _press(_button(panel, "DI"))
        assert not spread.isChecked() and not spread.isEnabled()
        _press(_button(panel, "Wet"))
        _press(spread)
        _press(_button(panel, "С миксом"))
        assert not spread.isChecked() and not spread.isEnabled()
        _press(_button(panel, "Стоп"))
        _press(_button(panel, "Только дубль"))
        _press(spread)
        mine.setValue(32)
        assert not spread.isChecked() and mine.value() == 32
        _press(spread)
        w._set_mode("play")
        assert not spread.isChecked() and w.pans["guitar"].preview_pan is None
        assert w.pans["guitar"].value() == 15 and mine.value() == 32


def test_local_pro_panels(wave_window, mixer_theme, qt_app, tmp_path, monkeypatch):
    from countin import audio_setup, remote, projects, fx_rack, midi_out
    from PySide6.QtCore import QTimer
    w = wave_window
    monkeypatch.setattr(songs,"folder",lambda:tmp_path/"songs")
    w.current.key = "a"*32
    w.resize(1280,720)
    QTest.qWait(35)
    setup = audio_setup.AudioSetup(w)
    visited = []

    def close_active():
        dialog = qt_app.activeModalWidget()
        if dialog:
            visited.append(dialog.windowTitle())
            dialog.reject()
    for fn in [w.gap_b.click, setup.diagnostics, lambda: projects.versions(w),
               lambda: midi_out.edit(w), lambda: fx_rack.edit(w), w.live_button.click]:
        QTimer.singleShot(50, close_active)
        fn()
        qt_app.processEvents()
    assert len(visited)==6
    assert not w.gap_b.isChecked()
    remote.open_panel(w)
    w.remote_panel.close()
    QTest.qWait(5)
    remote.open_panel(w)
    assert w.remote_panel.isVisible()
    w.remote_panel.close()
