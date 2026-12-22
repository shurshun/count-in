"""Views of the same source clock used by the waveform and the transport."""
from bisect import bisect_right
from .core.zones import bounds

import numpy as np
from PySide6.QtCore import QLineF, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QDialog, QDial, QLabel, QPushButton, QToolTip, QVBoxLayout, QWidget, QSizePolicy

from .core.practice import chord_label
from .core.render import meter_shape
from .i18n import _
from .theme import accent_color, is_dark


def art_color(image):
    small = image.scaled(40, 40, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    pixels = (small.pixelColor(x, y) for x in range(small.width()) for y in range(small.height()))
    bins = [0.] * 24
    for c in pixels:
        if c.alpha() > 127 and 35 < c.value() and c.saturation() > 40:
            bins[c.hue() // 15] += c.saturationF() * c.valueF()
    # Keep the frame graphite even for highly saturated or monochrome covers.
    peak = max(bins)
    if peak < 4:
        pigment, ink = QColor("#ac9e87"), QColor("#dfd4c0")
    else:
        hue = bins.index(peak) * 15 + 7
        pigment = QColor.fromHsv(hue, 185, 198)
        ink = QColor.fromHsv(hue, 109, 245)

    def mix(base, tint, weight):
        channels = zip(QColor(base).getRgb()[:3], tint.getRgb()[:3])
        return QColor(*(round(a + (b - a) * weight) for a, b in channels)).name()

    background = mix("#1f2833", pigment, .09)
    stripe = mix("#1f2833", ink, .57)
    artist = mix("#bac4d1", ink, .64)
    return (f"QFrame#songCard {{background:{background};border-left:4px solid {stripe};}}"
            f"QFrame#songCard QLabel#artist {{color:{artist};}}"
            "QFrame#songCard QLabel#title {color:#f2f5fb;}"
            "QFrame#songCard QLabel#subtitle {color:#bac4d1;}")


class Pan(QDial):
    end_preview = Signal()

    def __init__(self, title):
        super().__init__()
        self.setRange(-100, 100)
        self.preview_pan = None
        self.setFixedSize(36, 36)
        self._last = None
        self.setSingleStep(1)
        self.setPageStep(25)
        self.setAccessibleName(_("Панорама") + " · " + title)
        self.setCursor(Qt.PointingHandCursor)
        self.valueChanged.connect(self.describe)
        self.describe(0)

    def preview(self, value):
        self.preview_pan = value
        self.describe(self.value() if value is None else value)
        self.update()

    def describe(self, value):
        if self.preview_pan is not None and value != self.preview_pan:
            self.end_preview.emit()
        side = "L" if value < 0 else "R" if value > 0 else "C"
        self.readout = f"{side} {abs(value)}%" if value else "C"
        self.setToolTip(self.accessibleName() + " · " + self.readout + "\n" +
                        _("Двойной щелчок или Option/Alt — центр. Shift — точная настройка."))

    # QDial also seeks to the cursor on release, undoing a double-click reset.
    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return event.ignore()
        if self.preview_pan is not None:
            self.end_preview.emit()
        if event.modifiers() & Qt.AltModifier:
            self.setValue(0)
            return
        self._last = event.globalPosition()
        self._raw = float(self.value())
        self.setSliderDown(True)

    def mouseMoveEvent(self, event):
        if self._last is None or not event.buttons() & Qt.LeftButton:
            return
        delta = event.globalPosition() - self._last
        self._last = event.globalPosition()
        fine = bool(event.modifiers() & Qt.ShiftModifier)
        step = delta.x() - delta.y()
        self._raw = max(-100., min(100., self._raw + step * (.15 if fine else .75)))
        value = round(self._raw)
        mark = round(value / 25) * 25
        if not fine and abs(mark - value) <= (5 if mark == 0 else 2):
            value = mark
        self.setValue(value)
        QToolTip.showText(self.mapToGlobal(self.rect().topRight()), self.readout, self)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._last = None
            self.setSliderDown(False)
            QToolTip.hideText()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._last = None
            self.setSliderDown(False)
            self.setValue(0)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(.4)
        p.setPen(QPen(QColor(140, 154, 173, 125), 2.4))
        p.scale(self.width()/36, self.height()/36)
        box = QRectF(7.5, 7.5, 21, 21)
        p.drawArc(box, -45 * 16, 270 * 16)
        angle = 1.35 * (self.value() if self.preview_pan is None else self.preview_pan)
        p.setPen(QPen(accent_color(QApplication.instance()), 2.5))
        p.drawArc(box, 90 * 16, round(-angle * 16))
        if self.hasFocus():
            p.drawEllipse(box.adjusted(-1, -1, 1, 1))
        p.translate(18., 18.)
        for mark in range(-4, 5):
            p.save()
            p.rotate(mark * 33.75)
            p.setPen(QPen(self.palette().text().color() if not mark else QColor(140, 154, 173), 1.4))
            p.drawLine(0, -13, 0, -17 if mark % 2 == 0 else -15)
            p.restore()
        p.setPen(QPen(self.palette().text().color(), 2, Qt.SolidLine, Qt.RoundCap))
        p.rotate(angle)
        p.drawLine(0, -2, 0, -7)
        p.end()


class StemWave(QWidget):
    seek = Signal(float)

    def __init__(self):
        super().__init__()
        self.setFixedHeight(18)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(_("Щёлкните, чтобы перейти к этому месту песни."))
        self.colour = QColor("#68acbd")
        self.set_data(None)
        self.hide()

    def set_data(self, data):
        self.data, self.image, self.x = data, None, -1
        self.update()

    def follow(self, fraction):
        x = round(self.width() * fraction)
        if x != self.x:
            old, self.x = self.x, x
            if self.isVisible():
                self.update(old, 0, 2, self.height())
                self.update(x, 0, 2, self.height())

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.seek.emit(event.position().x() / max(1, self.width()))

    def paintEvent(self, event):
        if self.data is None or not self.width():
            return
        if self.image is None or self.image.size() != self.size():
            self.image = QPixmap(self.size())
            self.image.fill(Qt.transparent)
            p = QPainter(self.image)
            p.setPen(self.colour)
            ix = np.linspace(0, len(self.data), self.width(), endpoint=False, dtype=int)
            heights = np.maximum.reduceat(self.data, ix) * 8
            p.drawLines([QLineF(i, 9 - h, i, 9 + h) for i, h in enumerate(heights.tolist())])
            p.end()
        p = QPainter(self)
        p.drawPixmap(0, 0, self.image)
        p.fillRect(self.x, 0, 2, self.height(), self.palette().text())
        p.end()


class Chords(QWidget):
    def __init__(self, wave):
        super().__init__()
        self.wave = wave
        self.setFixedHeight(24)
        self.setToolTip(_("Оценка аккордов по записи. Неуверенные участки пропущены."))
        self.reset()

    def reset(self):
        self.rows, self.semis, self.index = [], 0, -1
        self.update()

    def follow(self, at, semis):
        i = bisect_right(self.rows, at, key=lambda item: item[0]) - 1
        if (i, semis) != (self.index, self.semis):
            self.index, self.semis = i, semis
            self.update()
        return chord_label(self.rows[i][1], semis) if i >= 0 else ""

    def paintEvent(self, event):
        w = self.wave
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#263648"))
        if not self.rows:
            p.setPen(QColor("#b1cde3"))
            p.drawText(self.rect(), Qt.AlignCenter, _("Аккорды · анализ при остановке"))
        start = max(0, bisect_right(self.rows, w.v0, key=lambda item: item[0]) - 1)
        for i in range(start, len(self.rows)):
            at, key = self.rows[i]
            if at >= w.v1:
                break
            if key is None:
                continue
            end = self.rows[i + 1][0] if i + 1 < len(self.rows) else w.duration
            x = max(0., w.x_of(at))
            box = QRectF(x, 1, min(self.width(), w.x_of(end)) - x - 1, 22)
            if box.width() <= 0:
                continue
            p.fillRect(box, QColor("#337985" if i == self.index else "#35495d"))
            text = chord_label(key, self.semis)
            if box.width() > p.fontMetrics().horizontalAdvance(text) + 6:
                p.setPen(Qt.white)
                p.drawText(box.adjusted(4, 0, 0, 0), Qt.AlignVCenter, text)
        p.end()


def pulse_at(bar, t):
    pulses, sub = meter_shape(bar.meter) if bar.meter else (len(bar.beats), 1)
    i = bisect_right(bar.beats, t) - 1
    if i < 0:
        return pulses * sub, -1
    end = bar.beats[i+1] if i+1 < len(bar.beats) else bar.end
    fraction = (t - bar.beats[i]) / max(.001, end - bar.beats[i])
    return pulses * sub, min(pulses * sub - 1, i * sub + int(sub * fraction))


class Pulse(QWidget):
    DOWNBEAT = QColor("#efab4e")

    def __init__(self, large=False):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(48 if large else 20)
        self.setToolTip(_("Текущая доля в размере этого такта."))
        self.state = (4, -1)

    def follow(self, state):
        if state != self.state:
            self.state = state
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        count, beat = self.state
        step = min(self.height() * 1.2, self.width() / max(1, count))
        size = min(self.height() * .64, step * .74)
        for i in range(count):
            lit = self.DOWNBEAT if i == 0 else QColor("#52c8af")
            p.setBrush(lit if i == beat else QColor(126, 149, 171, 95))
            x = self.width()/2 + (i - (count - 1)/2) * step
            p.drawEllipse(QRectF(x - size/2, (self.height() - size)/2, size, size))
        p.end()


def _transport_ink(before):
    if is_dark(QApplication.instance()):
        return QColor("#80c6ff" if before else "#86dcc3")
    return QColor("#146abc" if before else "#08785e")


class TransportTime(QLabel):
    """Keep plain clock text for the rehearsal window and accessible readers."""

    def paintEvent(self, event):
        text = self.text()
        if not text:
            return
        whole, _, fraction = text[1:].rstrip().partition(".")
        size = self.fontInfo().pixelSize()
        if getattr(self, "_clock_size", None) != size:
            self._clock_size = size
            self._main = QApplication.font()
            self._main.setFeature(QFont.Tag("tnum"), 1)
            self._main.setPixelSize(round(size * 1.3))
            self._main.setWeight(QFont.DemiBold)
            self._small = QFont(self._main)
            self._small.setPixelSize(round(size * .94))
            self._small.setWeight(QFont.Medium)
            metrics = QFontMetricsF(self._main)
            self._baseline = metrics.capHeight() / 2
            self._seconds = metrics.horizontalAdvance("0:00")
            self._cell = metrics.horizontalAdvance("0")
            self._tail = QFontMetricsF(self._small).horizontalAdvance(".00")
        p = QPainter(self)
        y = (self.height() / 2) + self._baseline
        x = (self.width() + self._cell - self._seconds - self._tail) / 2
        p.setFont(self._main)
        if text.startswith("−"):
            p.setPen(_transport_ink(True))
            p.drawText(QPointF(x - self._cell * 1.12, y), "−")
        ink = self.palette().windowText().color()
        p.setPen(ink)
        p.drawText(QPointF(x - (len(whole) - 4) * self._cell, y), whole)
        p.setFont(self._small)
        ink.setAlpha(183)
        p.setPen(ink)
        p.drawText(QPointF(x + self._seconds, y), "." + fraction)
        p.end()


class TransportPulse(Pulse):
    """One segment per beat, independent of the audible metronome."""

    def __init__(self):
        super().__init__()
        self.state = (4, -1, False)
        self.setFixedHeight(4)

    def paintEvent(self, event):
        count, beat, before = self.state
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        step = self.width() / max(1, count)
        gap = min(self.height() * .8, step * .25) if count > 1 else 0
        width = step - gap + gap / max(1, count)
        radius = min(width, self.height()) / 2
        lit = self.DOWNBEAT if beat == 0 else _transport_ink(before)
        for i in range(count):
            p.setBrush(lit if i == beat else QColor(126, 149, 171, 85))
            p.drawRoundedRect(QRectF(i * (width + gap), 0, width, self.height()), radius, radius)
        p.end()


class Rehearsal(QDialog):
    def __init__(self, parent):
        super().__init__(parent, Qt.Window)
        self.setStyleSheet("QDialog {background:#17202a} QLabel, QPushButton#dialogClose {color:#edf3fa}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 26, 26, 26)
        layout.addStretch()
        def line(size, color):
            label = QLabel(alignment=Qt.AlignCenter, textFormat=Qt.PlainText)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setStyleSheet(f"font-size:{size}px;color:{color};font-weight:600")
            layout.addWidget(label)
            return label
        self.title = line(22, "#b4c4d2")
        self.section = line(52, "#7ddac9")
        self.time = line(92, "#eff6ff")
        self.details = line(36, "#cee4fd")
        self.pulse = Pulse(True)
        layout.addWidget(self.pulse)
        self.upcoming = line(24, "#eaba78")
        layout.addStretch()
        self.play = QPushButton(_("Старт / пауза") + "  ·  Space", clicked=parent._play)
        layout.addWidget(self.play, 0, Qt.AlignHCenter)
        from .studio import close_button
        layout.addWidget(close_button(self), 0, Qt.AlignLeft)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setFocusPolicy(Qt.NoFocus)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Space:
            if not event.isAutoRepeat() and self.play.isEnabled():
                self.play.click()
        else:
            super().keyPressEvent(event)

    def follow(self, window, t, beat, chord):
        self.play.setEnabled(window.play_b.isEnabled())
        self.pulse.follow(beat)
        markers = window.wave.markers
        index = bisect_right(markers, t, key=lambda item: item[0])
        section = markers[index-1][1] if index else ""
        upcoming = markers[index] if index < len(markers) else None
        for zone in window.wave.zones if window.wave.fill else ():
            end = bounds(window.wave.bars, zone)[1]
            if end > t and (upcoming is None or end < upcoming[0]):
                upcoming = end, _("Вступление")
        if t < window.current.t0 and (not upcoming or window.current.t0 < upcoming[0]):
            upcoming = window.current.t0, _("Вступление")
        self.title.setText(window.title.text())
        self.section.setText(section or window.lcd_bar.text())
        self.time.setText(window.lcd_time.text())
        self.details.setText("  ·  ".join(filter(None, (window.lcd_bar.text() if section else "", chord))))
        self.upcoming.setText(f"→  {upcoming[1]}   ·   {int(upcoming[0]//60)}:{upcoming[0]%60:04.1f}" if upcoming else "")
