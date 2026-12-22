"""Level-matched monitoring of reamps made from a single DI."""
import numpy as np
import soundfile as sf
from PySide6.QtCore import QThreadPool, Qt, QPointF
from PySide6.QtGui import QPainter, QPen, QColor, QPolygonF
from PySide6.QtWidgets import QLabel, QPushButton, QWidget

from . import audio_devices, take_editor as editor
from .core import eqmatch
from .i18n import _
from .jobs import Job
from .player import Player
from .studio import close_button, panel, row


def variants(path):
    origin = editor.notes(path).get("source", path.name)
    files = []
    for other in path.parent.glob("reamp-*.wav"):
        if other == path or editor.notes(other).get("source") == origin:
            files.append(other)
    return sorted(files, key=lambda f: (f != path, -f.stat().st_mtime))[:3]


def level_match(clips):
    levels = [float(np.sqrt(np.mean(x*x, dtype=np.float64))) for x in clips]
    if min(levels) < 1e-6 or not np.isfinite(levels).all():
        raise ValueError(_("Проверьте файл дубля"))
    target = min(.12, min(.95*r/np.max(np.abs(x)) for x, r in zip(clips, levels)))
    return [x*(target/r) for x, r in zip(clips, levels)]


def prepare(job, files, guitar, sr):
    from .takes import resample, aligned
    from . import take_playback as cue
    if not files:
        raise ValueError(_("Сохраните Wet для этого DI."))
    pct, _offset = editor.timing(files[0])
    a, b = editor.passage(files[0], sr, len(guitar))
    clips = []
    state = editor.notes(files[0]).get("timeline", {})
    clock = cue.mapping(len(guitar)/sr, pct, state)
    first, last = 0., clock.output_at(b/sr)-clock.output_at(a/sr)
    for path in files:
        job.check_cancel()
        speed, start = editor.timing(path)
        data, rate = sf.read(path, always_2d=True, dtype="float32")
        if speed != pct or data.shape[1] not in (2, 3):
            raise ValueError(_("Проверьте файл дубля"))
        lo, hi = editor.bounds(path, len(data))
        shift = round(int(editor.notes(path).get("shift", 0))*rate/1000)
        wet = aligned(data[:, 1:], -shift, len(data)) if shift else data[:, 1:]
        first, last = max(first, start+lo/rate), min(last, start+hi/rate)
        clips.append((wet, rate, start))
    if last-first < .1:
        raise ValueError(_("У дублей нет общего фрагмента."))
    ref = clock.audio([guitar[a:b]], sr, a/sr, b/sr, state.get("semis", 0), check_cancel=job.check_cancel)[0]
    ref = ref[round(first*sr):round(last*sr)]
    if ref.ndim == 1:
        ref = ref[:, None]
    parts = [ref]
    for wet, rate, start in clips:
        job.check_cancel()
        parts.append(resample(wet[round((first-start)*rate):round((last-start)*rate)], rate, sr))
    n = min(map(len, parts))
    audio = level_match([np.repeat(x[:n], 2, axis=1) if x.shape[1] == 1 else x[:n] for x in parts])
    matches = [eqmatch.match(x, audio[0], sr, max_moves=3, cap_db=4.) for x in audio[1:]]
    return audio, matches


class Spectra(QWidget):
    match = None

    def paintEvent(self, event):
        if self.match is None:
            return
        with QPainter(self) as p:
            p.fillRect(self.rect(), QColor("#101b28"))
            p.setRenderHint(QPainter.Antialiasing)
            w, h = self.width()-60, self.height()-40
            p.setPen(QColor("#7592ab"))
            for i in range(0, len(eqmatch.CENTERS), 3):
                x = round(28+w*i/(len(eqmatch.CENTERS)-1))
                p.drawLine(x, 10, x, h+10)
                p.drawText(x-21, h+14, 42, 20, Qt.AlignCenter, str(round(eqmatch.CENTERS[i])))
            ref = max(self.match.source_db.max(), self.match.target_db.max())
            for curve, color in ((self.match.target_db, "#b4c6d9"), (self.match.source_db, "#51d9bc")):
                p.setPen(QPen(QColor(color), 2))
                p.drawPolyline(QPolygonF([QPointF(28+w*i/(len(curve)-1), 12+h*min(1., (ref-v)/54))
                                          for i, v in enumerate(curve)]))


def show(parent, path, guitar, sr, volume):
    dialog, layout = panel(parent, _("Сравнить"), 760)
    graph = Spectra()
    graph.setMinimumHeight(200)
    layout.addWidget(graph)
    label = QLabel(_("Загрузка…"), wordWrap=True)
    layout.addWidget(label)
    files = variants(path)
    import secrets
    secrets.SystemRandom().shuffle(files)
    blind = QPushButton(_("Скрыть названия и спектр"), checkable=True, checked=True)
    layout.addWidget(blind)
    keys = [QPushButton(name, checkable=True) for name in [_("Оригинал"), *"ABC"[:len(files)]]]
    play = QPushButton(_("Играть"), checkable=True, objectName="go")
    row(layout, close_button(dialog), None, *keys, None, play)
    player = Player()
    player.volume = volume
    audio, matches = [], []
    current = 0
    for button in [*keys, play]:
        button.setEnabled(False)

    def choose(index):
        nonlocal current
        if play.isChecked() and current != index:
            player.replace_buffer(audio[index], {}, lambda frame: frame)
        current = index
        for i, button in enumerate(keys):
            button.setChecked(i == index)
        graph.setVisible(not blind.isChecked())
        if blind.isChecked() or not index:
            label.setText(keys[index].text())
        elif index:
            graph.match = matches[index-1]
            graph.update()
            moves = "   ·   ".join(f"{m.kind} {m.freq:.0f} Hz {m.gain_db:+.1f} dB Q {m.q:.1f}"
                                   for m in graph.match.moves)
            file = files[index-1]
            label.setText(_("Серый — оригинал, зелёный — Wet") + "  ·  " +
                          (editor.notes(file).get("name") or file.stem) + "\n" +
                          (moves or _("Коррекция не требуется")))

    def toggle(on):
        if on:
            try:
                player.set_loop((0, len(audio[0])))
                player.play(audio[current], {}, sr)
            except (RuntimeError, ValueError, OSError, audio_devices.driver().PortAudioError) as exc:
                label.setText(str(exc))
                play.setChecked(False)
        else:
            player.stop()
        play.setText(_("Стоп") if play.isChecked() else _("Играть"))

    def ready(result):
        if not dialog.isVisible():
            return
        audio.extend(result[0])
        matches.extend(result[1])
        for i, button in enumerate(keys):
            button.setEnabled(True)
            button.clicked.connect(lambda checked, k=i: choose(k))
        choose(1)
        blind.setEnabled(True)
        play.setEnabled(True)

    blind.setEnabled(False)
    blind.clicked.connect(lambda: choose(current))
    play.clicked.connect(toggle)
    task = Job(prepare, files, guitar, sr)
    task.signals.done.connect(ready, Qt.QueuedConnection)
    task.signals.failed.connect(label.setText)
    QThreadPool.globalInstance().start(task)
    try:
        dialog.exec()
    finally:
        task.cancelled.set()
        player.stop()
        dialog.deleteLater()
