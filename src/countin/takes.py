"""Record a passage with duplex device timing. No live input monitoring or remote storage."""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import soundfile as sf
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QComboBox, QFileDialog, QHBoxLayout, QLabel, QPushButton, QSpinBox)

from .core import songs
from .i18n import _
from .player import Player


def aligned(captured, delay, length):
    output = np.zeros(length, np.float32)
    start = max(0, -delay)
    n = min(len(captured)-max(0,delay), length-start)
    if n > 0:
        output[start:start+n] = captured[max(0,delay):max(0,delay)+n]
    return output


def combined(backing, take, db):
    return np.clip(backing[:len(take)] + take[:,None] * 10**(db/20), -1, 1)


def save_take(folder, capture, sr, length):
    folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=folder, suffix=".part", prefix="take-", delete=False) as f:
        tmp = Path(f.name)
    try:
        audio = aligned(capture.input[:capture.pos], capture.delay or 0, length)
        sf.write(tmp, audio, sr, format="WAV", subtype="FLOAT")
        if sf.info(tmp).frames != length:
            raise OSError(_("Не удалось сохранить дубль"))
        path = tmp.with_suffix(".wav")
        tmp.replace(path)
        return path
    finally:
        tmp.unlink(missing_ok=True)


class Capture:
    def __init__(self, backing, sr, trim, volume):
        self.backing, self.sr = backing, sr
        self.pos, self.trim, self.volume = 0, trim, volume
        self.delay, self.overrun = None, False
        self.input = np.zeros(len(backing)+sr*2, np.float32)

    def block(self, x, out, timing, status):
        if self.delay is None:
            seconds = timing.outputBufferDacTime - timing.inputBufferAdcTime
            self.delay = round(self.sr * (max(0, min(1., seconds)) + self.trim/1000))
        self.overrun |= bool(status.input_overflow or status.output_underflow)
        i = self.pos
        out.fill(0)
        n = min(len(out), len(self.backing)-i)
        if n > 0:
            out[:n] = np.clip(self.backing[i:i+n]*self.volume,-1,1)
        n = min(len(x),len(self.input)-i)
        self.input[i:i+n] = x[:n,0]
        self.pos += n
        return self.pos >= len(self.backing)+max(0,self.delay)


def record_dialog(w):
    import sounddevice as sd

    w._stop()
    track, sr = w.current, w.sr
    span = w.wave.sel or (w.loop if w.loop_on else None) or (0.,track.duration)
    a,b = [round(t*sr) for t in span]
    if b <= a or not track.key:
        return
    folder = songs.folder().parent/"takes"/track.key/f"{sr}-{a}-{b}"
    from .studio import panel, meter, row as add_row, clock, close_button
    from PySide6.QtWidgets import QListWidget, QListWidgetItem, QMessageBox
    from PySide6.QtCore import Qt
    dialog, layout = panel(w, _("Запись дублей"), 625)
    layout.addWidget(QLabel(_("Исходный темп и тон · {a:.1f}–{b:.1f} с. Используйте наушники. Дубли остаются на этом компьютере.",a=a/sr,b=b/sr),wordWrap=True))
    device, takes = QComboBox(), QListWidget(minimumHeight=96, maximumHeight=145)
    device.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    device.setMinimumContentsLength(18)
    try:
        for i, dev in enumerate(sd.query_devices()):
            if dev["max_input_channels"]:
                device.addItem(dev["name"],i)
    except sd.PortAudioError as exc:
        device.setToolTip(str(exc))
    trim = QSpinBox(minimum=-250,maximum=250,suffix=" ms")
    volume = QSpinBox(minimum=-40,maximum=12,suffix=" dB")
    rec = QPushButton("●  " + _("Запись"), objectName="record", autoDefault=False)
    stop = QPushButton(_("Стоп"), autoDefault=False)
    header = add_row(layout, QLabel(_("Вход")),device,rec,stop)
    header.setStretch(1,1)
    peak = meter(8)
    reading = QLabel("−∞ dB", objectName="secondary", minimumWidth=60)
    add_row(layout, peak, reading).setStretch(0,1)
    from .practice_view import StemWave
    wave = StemWave()
    wave.setAttribute(Qt.WA_TransparentForMouseEvents)
    wave.setToolTip("")
    wave.setCursor(Qt.ArrowCursor)
    if w.wave.env is not None:
        peaks = w.wave.env[round(span[0]*1000):round(span[1]*1000)]
        if len(peaks):
            wave.set_data(peaks)
            wave.show()
    layout.addWidget(wave)
    add_row(layout, QLabel(_("Поправка задержки")),trim,None,QLabel(_("Громкость дубля")),volume)
    layout.addWidget(takes)

    def append_take(path):
        from datetime import datetime
        stamp = datetime.fromtimestamp(path.stat().st_mtime)
        item = QListWidgetItem(f"♫   {_('Дубль')} {takes.count()+1:02d}     ·     {stamp:%d.%m.%Y   %H:%M:%S}",takes)
        item.setData(Qt.UserRole, path)
        item.setToolTip(path.name)
        takes.setCurrentItem(item)

    for f in sorted(folder.glob("*.wav"), key=lambda x:x.stat().st_mtime):
        append_take(f)
    status = QLabel(wordWrap=True)
    layout.addWidget(status)
    row = QHBoxLayout()
    row.addWidget(close_button(dialog))
    row.addStretch()
    layout.addLayout(row)
    stream = None
    capture = None
    timer = QTimer(dialog, interval=100)
    player = Player()
    backing = None

    def prepare():
        nonlocal backing
        if backing is None:
            st = w._full_stems() or {}
            if w._needs_parts(w.settings()) and not st:
                raise ValueError(_("Сначала подготовьте дорожки в микшере."))
            source = {k:(v,0) for k,v in st.items()}
            player.sr = sr
            player.eq, player.gains, player.pans = w.player.eq, w.player.gains, w.player.pans
            player.solo = w.player.solo.copy()
            if w.player.suppress_lead and w.lead_estimate and w.lead_estimate[0] is st.get("guitar"):
                player.suppress_lead = True
                player.lead = (w.lead_estimate[1], 0, st["guitar"])
            backing = player._mix_segment(w.pcm, source, a, b, [], False)
        return backing

    def idle():
        nonlocal stream
        timer.stop()
        if stream is not None:
            stream.close()
            stream = None
        player.stop()
        for x in (device, trim, takes, volume, rec, listen, export, solo):
            x.setEnabled(True)
        for x in (listen, export, solo):
            x.setEnabled(takes.count()>0)
        rec.setEnabled(device.count()>0)
        peak.setValue(0)
        reading.setText("−∞ dB")
        wave.follow(0)

    def finish():
        nonlocal capture
        idle()
        if capture is None:
            return
        n = min(len(capture.backing), capture.pos - max(0, capture.delay or 0))
        while n > 0:
            try:
                path = save_take(folder, capture, sr, n)
            except (OSError, RuntimeError) as exc:
                choice = QMessageBox.critical(
                    dialog if dialog.isVisible() else w, _("Не удалось сохранить дубль"), str(exc),
                    QMessageBox.Retry | QMessageBox.Discard, QMessageBox.Retry)
                if choice == QMessageBox.Discard:
                    break
                continue
            append_take(path)
            status.setText(_("Есть пропуски звука. Проверьте дубль.") if capture.overrun else str(path.name))
            break
        capture = None

    def tick():
        if stream is not None and not stream.active:
            finish()
        elif capture:
            end = capture.pos
            sample = capture.input[max(0,end-sr//8):end]
            level = float(np.max(np.abs(sample),initial=0))
            db = 20*np.log10(max(level,1e-6))
            peak.setValue(max(0,min(100,round(100+db*100/60))))
            reading.setText(f"{db:.1f} dB")
            wave.follow(min(1.,end/(b-a)))
            status.setText(f"●  {clock(end/sr)} / {clock((b-a)/sr)}")

    def record():
        nonlocal stream, capture
        idle()
        try:
            audio = prepare()
            capture = Capture(audio, sr, trim.value(), w.player.volume)
            def callback(x,out,n,timing,status):
                if capture.block(x,out,timing,status):
                    raise sd.CallbackStop
            stream = sd.Stream(device=(device.currentData(),None), samplerate=sr, dtype="float32",
                               channels=(1,audio.shape[1]),callback=callback)
            stream.start()
            for x in (device,trim,takes,volume,rec,listen,export,solo):
                x.setEnabled(False)
            timer.start()
        except (OSError, RuntimeError, ValueError, sd.PortAudioError) as exc:
            idle()
            capture = None
            status.setText(str(exc))

    def play(mix=True, save=False):
        idle()
        try:
            if not takes.currentItem():
                return
            take, rate = sf.read(takes.currentItem().data(Qt.UserRole), dtype="float32")
            if rate != sr or take.ndim != 1 or len(take)>b-a:
                raise ValueError(_("Проверьте файл дубля"))
            audio = combined(prepare(),take,volume.value()) if mix else np.clip(take[:,None] * 10**(volume.value()/20), -1, 1)
            if save:
                name, _filter = QFileDialog.getSaveFileName(dialog,"WAV",track.path.stem+"-take.wav","WAV (*.wav)")
                if name:
                    path = Path(name)
                    if path.resolve()==track.path.resolve() or (path.exists() and path.samefile(track.path)):
                        raise ValueError(_("Выберите имя, отличное от исходного файла."))
                    with NamedTemporaryFile(dir=path.parent,delete=False) as f:
                        tmp = Path(f.name)
                    try:
                        sf.write(tmp,audio,sr,format="WAV",subtype="PCM_24")
                        os.replace(tmp,path)
                    finally:
                        tmp.unlink(missing_ok=True)
            else:
                player.volume = w.player.volume
                player.play(audio,{},sr)
        except (OSError, RuntimeError, ValueError, sd.PortAudioError) as exc:
            status.setText(str(exc))

    timer.timeout.connect(tick)
    rec.clicked.connect(record)
    stop.clicked.connect(finish)
    listen = QPushButton(_("С миксом"),clicked=lambda: play())
    solo = QPushButton(_("Только дубль"),clicked=lambda: play(False))
    export = QPushButton(_("Экспорт WAV"),clicked=lambda: play(save=True))
    for control in (listen,solo,export):
        control.setAutoDefault(False)
        row.addWidget(control)
    idle()
    try:
        dialog.exec()
    finally:
        finish()
