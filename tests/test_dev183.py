from types import SimpleNamespace as Obj

import numpy as np
import soundfile as sf

from countin import loop_audio, reliability, take_editor
from countin.session import Settings


def test_gaps():
    bars = [Obj(start=i*2., beats=[i*2+j*.5 for j in range(4)], accent=True) for i in range(8)]
    track = Obj(bpm=120, t0=0., duration=16, bars=bars, sections=[Obj(pickup_start=None)], zones=[], analysis=None)
    s = Settings("even", 1, "4/4", None, 0, click_all=True, gap=(2, 1, False, False, False, 1))
    assert [c.time for c in loop_audio.song_clicks_for(track, s)] == [
        beat for i, bar in enumerate(bars) if i%3 != 2 for beat in bar.beats]
    s.gap = (2, 1, False, True, True, 1)
    assert [c.time for c in loop_audio.song_clicks_for(track, s)] == [0, 2, 6, 8, 14]
    s.gap = (3, 2, True, True, False, 4)
    assert loop_audio.song_clicks_for(track, s) == loop_audio.song_clicks_for(track, s)
    s.gap = None
    assert len(loop_audio.song_clicks_for(track, s)) == 32


def test_crash(tmp_path):
    folder = tmp_path / "group"
    cap = Obj(input=np.random.default_rng(2).random((16003, 3), dtype=np.float32),
              starts=[0, 8000], lap=8000, delay=3, sr=48000, wet_only=False)
    j = reliability.Journal(folder, 90, {"foo": 1})
    j.append(cap, 4200)
    j.append(cap, 16000)
    reliability.recover(tmp_path)
    assert not list(folder.glob("*.wav"))
    j.pool.shutdown()
    j.lock.unlock()
    reliability.recover(tmp_path)
    paths = sorted(folder.glob("*.wav"))
    assert len(paths) == 2
    assert take_editor.notes(paths[0])["timeline"] == {"foo": 1}
    assert np.array_equal(np.concatenate([sf.read(p)[0] for p in paths]), cap.input[3:])
    j = reliability.Journal(folder, 90, {})
    j.append(cap, 4200)
    j.close()
    assert not list(folder.glob(".recovery-*"))


def test_practice_dialog():
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QWidget, QCheckBox, QPushButton
    from countin import rhythm_practice
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.gap = None
    owner.gap_b = QPushButton(checkable=True)
    owner.click_all = QCheckBox()

    def apply():
        d = app.activeModalWidget()
        d.findChildren(QCheckBox)[0].click()
        d.findChild(QPushButton, "go").click()

    QTimer.singleShot(10, apply)
    watchdog = QTimer(singleShot=True, interval=1500, timeout=lambda: app.activeModalWidget().reject())
    watchdog.start()
    rhythm_practice.edit(owner)
    watchdog.stop()
    assert owner.gap[:2] == (4, 2) and owner.click_all.isChecked()
