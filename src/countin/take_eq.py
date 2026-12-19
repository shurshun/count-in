"""Local Wet processing. The send, take file and the song mixer stay independent."""
from copy import deepcopy

import numpy as np
from PySide6.QtCore import Qt, QThreadPool, Slot, QPointF
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QApplication, QFrame, QVBoxLayout, QLabel, QPushButton, QCheckBox, QSlider, QWidget, QSizePolicy, QComboBox

from . import equalizer, studio, take_editor
from .core import tone, eqmatch
from .i18n import _
from .jobs import Job
from .theme import is_dark


def match_passage(job, wet, rate, guitar, sr, clock, passage, semis, offset, start, lap, detail=False):
    """Match only the source spans heard during the probe, including a loop wrap."""
    from .takes import resample
    if len(wet) < rate*.2 or not np.isfinite(wet).all() or np.mean(wet**2) < 1e-9:
        raise ValueError(_("Слишком тихий Wet. Проверьте вход пресета и возврат."))
    origin = clock.output_at(passage[0]/sr)+offset
    chunks = []
    remaining = len(wet)
    while remaining:
        job.check_cancel()
        n = min(remaining, lap-start)
        a = clock.source_at(origin+start/rate)
        b = min(passage[1]/sr, clock.source_at(origin+(start+n)/rate))
        if b > a:
            part = guitar[round(a*sr):round(b*sr)]
            chunks.append(clock.audio([part], sr, a, b, semis, check_cancel=job.check_cancel)[0])
        remaining -= n
        start = 0
    if not chunks or not any(len(x) for x in chunks):
        raise ValueError(_("В этом фрагменте нет гитары."))
    target = np.concatenate(chunks)
    if not np.isfinite(target).all() or np.mean(target**2) < 1e-9:
        raise ValueError(_("В этом фрагменте нет гитары."))
    src = resample(wet, rate, sr)
    n = min(len(target), len(src))
    result = eqmatch.match(src[:n], target[:n], sr, max_moves=6, cap_db=6.)
    if result.used.sum() < 3:
        raise ValueError(_("Недостаточно сигнала для сравнения."))
    kinds = {"peak": "peaking", "low": "lowshelf", "high": "highshelf"}
    bands = [[kinds[m.kind], m.freq, m.gain_db, m.q, True] for m in result.moves]
    if detail:
        return bands, result.source_db.tolist(), result.target_db.tolist(), float(np.clip(result.level_db, -9., 6.))
    return bands, result.source_db.tolist()


class WetFilter:
    """Minimum-phase overlap-save. Build the kernel off the audio thread."""
    size = 4096

    def __init__(self, rate, channels, bands, amount, levels=None, previous=None):
        self.signature = (rate, channels, bands, amount, levels)
        self.fade_from = None
        if isinstance(previous, WetFilter) and previous.signature[:2] == (rate, channels):
            # A single stream owns the history. Only its audio thread advances it.
            self._buffer = previous._buffer
            self.fade_from = previous.transfer
        elif tone.native is not None:
            self._buffer = tone.native.WetBuffer(self.size, channels)
        else:
            self._buffer = np.zeros((self.size, channels), np.float32)
        self.transfer = self.kernel(rate, bands, amount, levels)

    @property
    def history(self):
        return self._buffer if isinstance(self._buffer, np.ndarray) else self._buffer.snapshot()

    @classmethod
    def kernel(cls, rate, bands, amount, levels):
        freq = np.fft.rfftfreq(cls.size, 1/rate)
        gain = tone.response(freq, bands)
        mag = np.maximum(gain, 1e-5)**amount
        if levels is not None:
            power = 10**((np.asarray(levels)-max(levels))/10)
            after = np.interp(eqmatch.CENTERS, freq, mag)**2
            mag *= np.clip(np.sqrt(power.sum()/(power@after)), .5, 2.)
        # Fold the real cepstrum so no future samples are needed during monitoring.
        cep = np.fft.irfft(np.log(mag))
        half = cls.size//2
        cep[1:half] *= 2
        cep[half+1:] = 0
        h = np.fft.irfft(np.exp(np.fft.rfft(cep)))
        h[half:] = 0
        return np.fft.rfft(h)[:, None]

    def __call__(self, x):
        if not isinstance(self._buffer, np.ndarray):
            y = self._buffer.process(np.asarray(x, dtype=np.float32), self.transfer,
                                     max(2, round(self.signature[0]*.003)), self.fade_from)
            if len(x):
                self.fade_from = None
            return y.astype(x.dtype, copy=False)
        result = np.empty_like(x)
        half = self.size//2
        for i in range(0, len(x), half):
            part = x[i:i+half]
            n = len(part)
            self._buffer[half:half+n] = part
            spec = np.fft.rfft(self._buffer, axis=0)
            result[i:i+n] = np.fft.irfft(spec*self.transfer, axis=0)[half:half+n]
            if self.fade_from is not None:
                old = np.fft.irfft(spec*self.fade_from, axis=0)[half:half+n]
                fade = min(n, max(2, round(self.signature[0]*.003)))
                result[i:i+fade] += (old[:fade]-result[i:i+fade])*np.linspace(1., 0., fade)[:, None]
                self.fade_from = None
            self._buffer[:half] = self._buffer[n:half+n]
        return result


class Spectrum(QWidget):
    """The two measured spectra share a log-frequency axis with the EQ response."""
    def __init__(self, eq):
        super().__init__(eq)
        self.eq = eq
        self.setMinimumHeight(50)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAccessibleName(_("Спектр гитар и кривая EQ"))

    def paintEvent(self, event):
        w, h = self.width()-18, self.height()-24
        if min(w,h) < 12:
            return
        eq = self.eq
        with QPainter(self) as p:
            p.fillRect(self.rect(), QColor("#101a26"))
            p.setRenderHint(QPainter.Antialiasing)
            p.translate(9, 4)
            def line(values, color, width):
                points = QPolygonF([QPointF(i*w/(len(values)-1), float(y))
                                    for i,y in enumerate(np.clip(values, 0, h))])
                p.setPen(QPen(QColor(color), width))
                p.drawPolyline(points)

            for step, label in enumerate(("80", "250", "800", "2.5k", "8k")):
                x = step*w//4
                p.setPen(QColor("#2b3847"))
                p.drawLine(x, 0, x, h)
                p.setPen(QColor("#a5b6cb"))
                p.drawText(max(0, min(w-36, x-18)), h, 36, 19, Qt.AlignCenter, label)
            p.setPen(QColor("#3e4e61"))
            p.drawLine(0, h//2, w, h//2)
            def response(freqs, key):
                curves = eq.curve(key)
                if not curves:
                    return np.zeros_like(freqs)
                return 20*np.log10(np.maximum(tone.response(freqs, curves), 1e-5))
            if eq.target is not None:
                levels = np.array(eq.target)
                line((.1+(levels.max()-levels)/52)*h, "#c299ff", 1.6)
            wet = eq.levels if eq.levels is not None else eq.preview
            if wet is not None:
                values = np.array(wet)+response(eqmatch.CENTERS, "wet")*eq.amount.value()/100
                line((.1+(values.max()-values)/52)*h, "#48dfbd", 1.6)
            freqs = np.geomspace(eqmatch.CENTERS[0], eqmatch.CENTERS[-1], 220)
            strength = eq.amount.value()/100 if eq.key == "wet" else 1.
            line(h*(.5-strength*response(freqs, eq.key)/24), "#ffc768", 2)


class GuitarEQ(QFrame):
    def __init__(self, w, update_audio, request):
        super().__init__()
        self.w, self.update_audio = w, update_audio
        self.path = self.job = self.solo = None
        self.setObjectName("well")
        self.setMinimumWidth(346)
        self.setMinimumHeight(166)
        col = QVBoxLayout(self)
        col.setContentsMargins(9, 4, 9, 4)
        col.setSpacing(2)
        self.edit = QPushButton("EQ", accessibleName=_("Настроить EQ"), clicked=self.open_editor)
        self.edit.setToolTip(_("Открыть полосы и пресеты выбранного канала"))
        self.match_ready = False
        self.auto = QPushButton(_("Подобрать"), objectName="go", clicked=request)
        self.auto.setToolTip(_("Сравнить Wet с гитарой песни на том же фрагменте"))
        self.amount = QSlider(Qt.Horizontal, maximum=100, value=100)
        self.level = QLabel()
        self.amount.setAccessibleName(_("Сила EQ"))
        self.match_level = QCheckBox(_("Выровнять громкость"))
        self.monitor = QPushButton("Count-In", checkable=True)
        self.monitor.setToolTip(_("Сначала отключите прямой мониторинг на интерфейсе, чтобы не слышать гитару дважды."))
        self.direct = QPushButton(_("Устройство"), checkable=True, checked=True)
        self.direct.setToolTip(_("Слушать на интерфейсе без второго возврата через программу"))
        self.note = QLabel(objectName="secondary")
        self.hint = QLabel(objectName="secondary")
        for msg in (self.hint, self.note):
            msg.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            msg.setWordWrap(True)
        self.channel = QComboBox(accessibleName=_("Настроить EQ"))
        for key, title in (("wet", "Wet"), ("di", "DI"), ("vocals", _("Вокал"))):
            self.channel.addItem(title, key)
        self.channel.activated.connect(lambda index: self.choose(self.channel.itemData(index)))
        self.direct_wet = False
        for control in (self.edit, self.channel, self.auto):
            control.setFixedHeight(27)
        studio.row(col, self.channel, self.edit, None, self.auto)
        self.graph = Spectrum(self)
        ref = QLabel(_("● Оригинал"))
        dark = is_dark(QApplication.instance())
        ref.setStyleSheet("color:#c39bff" if dark else "color:#7740bd")
        signal = QLabel("● Wet")
        signal.setStyleSheet("color:#4fdcc2" if dark else "color:#007662")
        legend = QLabel("— EQ")
        legend.setStyleSheet("color:#ffc768" if dark else "color:#9c5a03")
        studio.row(col, ref, signal, legend, None, self.match_level)
        col.addWidget(self.graph, 1)
        self.before = QPushButton(_("До EQ"), checkable=True)
        self.after = QPushButton(_("После EQ"), checkable=True)
        self.before.clicked.connect(lambda: self.bypass(True))
        self.after.clicked.connect(lambda: self.bypass(False))
        studio.row(col, self.before, self.after, self.amount, self.level).setStretch(2, 1)
        col.addWidget(self.note)
        col.addWidget(self.hint)
        self.listen_eq = QPushButton(_("Слушать EQ через Count-In"))
        self.listen_eq.setToolTip(self.monitor.toolTip())
        self.listen_eq.clicked.connect(self.monitor.click)
        self.listen_eq.hide()
        col.addWidget(self.listen_eq)
        self.amount.valueChanged.connect(self.changed)
        self.amount.sliderReleased.connect(self.persist)
        self.match_level.toggled.connect(self.changed)
        self.direct.clicked.connect(lambda: self.monitor.setChecked(False))
        self.direct.clicked.connect(lambda: self.direct.setChecked(True))
        self.monitor.toggled.connect(self.monitor_changed)
        self.load(None)

    def set_note(self, text=""):
        self.note.setText(text)
        self.note.setVisible(bool(text))
        self.hint.setVisible(not text)

    def cancel(self):
        if self.job:
            self.job.cancelled.set()
            self.job = None
            self.sync()

    def load(self, path):
        self.cancel()
        self.path = path
        self.solo = None
        state = take_editor.notes(path).get("guitar_eq") if path else None
        state = state if isinstance(state, dict) else {}
        self.key = "wet"
        self.bypassed = set()
        self.banks = {}
        for key, field in (("wet", "bank"), ("di", "di"), ("vocals", "vocals")):
            restored = tone.restore_banks({key: state.get(field)}, {key})
            self.banks[key] = restored.get(key) or equalizer.initial(None, "vocals" if key=="vocals" else "guitar")
        self.preview = None
        self.target = state.get("target")
        if not isinstance(self.target, list) or len(self.target)!=len(eqmatch.CENTERS) or not all(
                type(x) in (int, float) and -300 <= x <= 300 for x in self.target):
            self.target = None
        gain = state.get("gain")
        self.gain = gain if type(gain) in (int,float) and -9 <= gain <= 6 else 0.
        self.match_level.blockSignals(True)
        self.match_level.setChecked(state.get("normalize", True) is True)
        self.match_level.blockSignals(False)
        self.levels = state.get("levels")
        if not (isinstance(self.levels, list) and len(self.levels)==len(eqmatch.CENTERS)
                and all(type(v) in (float, int) and -300 <= v <= 300 for v in self.levels)):
            self.levels = None
        amount = state.get("amount")
        self.amount.blockSignals(True)
        self.amount.setValue(amount if type(amount) is int and 0 <= amount <= 100 else 100)
        self.amount.blockSignals(False)
        self.set_note()
        self.sync()

    def state(self):
        return dict(bank=self.banks["wet"], di=self.banks["di"], vocals=self.banks["vocals"],
                    amount=self.amount.value(), levels=self.levels, target=self.target,
                    normalize=self.match_level.isChecked(), gain=self.gain)

    @property
    def bank(self):
        return self.banks[self.key]

    @bank.setter
    def bank(self, value):
        self.banks[self.key] = value

    def choose(self, key):
        self.key = key
        self.sync()

    def bypass(self, before):
        if before:
            self.bypassed.add(self.key)
        else:
            self.bypassed.discard(self.key)
        self.sync()
        self.update_audio()

    def sync(self):
        self.auto.setEnabled(self.match_ready and self.job is None)
        self.channel.setCurrentIndex(self.channel.findData(self.key))
        audible = self.key != "wet" or not self.direct_wet
        for control in (self.before, self.after, self.edit):
            control.setEnabled(audible and (control is not self.edit or self.job is None))
        self.before.setChecked(audible and self.key in self.bypassed)
        self.after.setChecked(audible and not self.before.isChecked())
        self.amount.setEnabled(audible and self.key=="wet" and not self.before.isChecked())
        self.level.setText(f"{self.amount.value()}%" if self.key=="wet" else "100%")
        self.match_level.setEnabled(not self.direct_wet and self.levels is not None)
        self.match_level.setToolTip(_("Поправка уровня Wet после подбора") + f" · {self.gain:+.1f} dB")
        self.graph.update()

    def changed(self):
        self.sync()
        self.update_audio()
        if not self.amount.isSliderDown():
            self.persist()

    def persist(self):
        if self.path:
            try:
                take_editor.save_notes(self.path, guitar_eq=self.state())
            except OSError as exc:
                self.set_note(str(exc))

    def monitor_changed(self, on):
        self.direct.setChecked(not on)
        if self.match_ready and self.levels is not None and self.job is None:
            self.set_note(_("Сравните «До EQ» и «После EQ».") if on else "")
        self.update_audio()

    def curve(self, key):
        if key in self.bypassed:
            return ()
        bank = self.banks[key]
        view = bank[bank["side"]]
        bands = (self.solo if self.key == key else None) or tone.active(view)
        if bands and isinstance(bands[0], int):
            return tuple(tuple(b[:4]) for b in view["bands"] if b[4])
        return bands

    def processor(self, rate, channels, key="wet", previous=None):
        bands = self.curve(key)
        match = key == "wet" and not self.solo
        amount = self.amount.value()/100 if match else 1.
        if not amount or not bands:
            return None
        levels = tuple(self.levels) if match and self.levels is not None else None
        if isinstance(previous, WetFilter) and previous.signature == (rate, channels, bands, amount, levels):
            return previous
        return WetFilter(rate, channels, bands, amount, levels, previous)

    def open_editor(self):
        bypassed = self.key in self.bypassed
        key = self.key
        self.bypassed.discard(self.key)
        previous, path = self.bank, self.path

        def preview(bank, solo):
            if path != self.path or self.key != key:
                return
            self.bank, self.solo = bank, solo
            self.sync()
            self.update_audio()

        editor = equalizer.Equalizer(self.w, take=(deepcopy(previous), preview))
        title = self.channel.currentText() + " EQ"
        editor.setWindowTitle(title)
        editor.track.setItemText(0, title)
        accepted = editor.exec()
        self.solo = None
        editor.deleteLater()
        if path != self.path or self.key != key:
            return
        if accepted:
            self.bank = editor.bank
            self.changed()
        else:
            self.bank = previous
            if bypassed:
                self.bypassed.add(key)
            self.sync()
            self.update_audio()

    def analyse(self, *args):
        self.cancel()
        self.set_note(_("Сравниваю с гитарой песни…"))
        self.job = Job(match_passage, *args, True)
        self.sync()
        self.job.signals.done.connect(self.matched)
        self.job.signals.failed.connect(self.failed)
        QThreadPool.globalInstance().start(self.job)

    @Slot(object)
    def matched(self, result):
        if self.job is None or self.sender() != self.job.signals:
            return
        self.job = None
        self.key = "wet"
        self.bypassed.discard("wet")
        bands, self.levels, self.target, self.gain = result
        self.bank = dict(side="B", A=deepcopy(self.bank[self.bank["side"]]),
                         B=dict(on=True, bands=bands or equalizer.flat("guitar")))
        self.set_note(_("Сравните «До EQ» и «После EQ».") if bands else _("Звук уже близок к оригиналу."))
        if self.direct_wet:
            self.set_note(_("EQ готов. Сначала отключите прямой мониторинг на устройстве, чтобы не слышать гитару дважды."))
            self.listen_eq.show()
        self.changed()

    @Slot(str)
    def failed(self, message):
        if self.job and self.sender() == self.job.signals:
            self.job = None
            self.sync()
            self.set_note(message)
