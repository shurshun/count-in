"""Compact, optional editor controls. All edit actions use the main window's commands."""
import math

from PySide6.QtCore import Qt, QRect, QRectF, QPoint, Signal
from PySide6.QtGui import QColor, QIntValidator, QPainter
from PySide6.QtWidgets import QWidget, QComboBox, QSlider, QLabel, QLineEdit, QVBoxLayout, QHBoxLayout, QSizePolicy, QFrame

from .i18n import _


class EditLane(QWidget):
    menuRequested = Signal(float, QPoint)

    def __init__(self, wave):
        super().__init__()
        self.wave = wave
        self.setToolTip(_("Щёлкните по участку, чтобы изменить скорость или отменить вырезание."))
        self.setFixedHeight(23)
        self.setCursor(Qt.PointingHandCursor)
        self.hide()

    def sync(self):
        self.setVisible(bool(self.wave.edits))
        self.update()

    def paintEvent(self, event):
        w = self.wave
        p = QPainter(self)
        p.fillRect(self.rect(), self.palette().alternateBase())
        blocks = [(e.start, e.end, f"{e.speed:.0%}" if e.speed else _("Вырезано"),
                   "#206e82" if e.speed else "#9a523c") for e in w.edits]
        for a, b, text, color in blocks:
            left, right = max(0., w.x_of(a)), min(float(self.width()), w.x_of(b))
            if right <= left:
                continue
            r = QRectF(left, 0, right - left, self.height())
            p.fillRect(r, QColor(color))
            p.setPen(Qt.white)
            p.drawText(r, Qt.AlignCenter, text)
        p.end()

    def mousePressEvent(self, event):
        t = self.wave.t_of(event.position().x())
        if event.button() in (Qt.LeftButton, Qt.RightButton):
            self.menuRequested.emit(t, event.globalPosition().toPoint())


class GainSlider(QSlider):
    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.setValue(0)
            return
        super().mouseDoubleClickEvent(e)


class GainEdit(QLineEdit):
    """Keep intermediate input out of the live mix until the edit is committed."""

    def __init__(self, label):
        super().__init__(label, objectName="gainEdit", alignment=Qt.AlignCenter)
        self.slider = label.slider
        self.slider.valueChanged.connect(self.hide)
        self.setValidator(QIntValidator(self.slider.minimum(), self.slider.maximum(), self))
        self.setAttribute(Qt.WA_MacShowFocusRect, False)
        self.setToolTip(label.toolTip())
        self.setAccessibleName(self.slider.accessibleName())

    def _finish(self, apply):
        if self.isHidden():
            return
        value, valid = self.validator().locale().toInt(self.text())
        self.hide()
        if apply and valid and self.hasAcceptableInput():
            self.slider.setValue(value)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._finish(True)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Space:
            return
        if key in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            if key == Qt.Key_Escape or self.hasAcceptableInput():
                self._finish(key != Qt.Key_Escape)
                self.parentWidget().setFocus()
            else:
                self.selectAll()
        elif key in (Qt.Key_Up, Qt.Key_Down):
            value, valid = self.validator().locale().toInt(self.text())
            value = (value if valid else self.slider.value()) + (1 if key == Qt.Key_Up else -1)
            self.setText(str(max(self.slider.minimum(), min(value, self.slider.maximum()))))
            self.selectAll()
        else:
            super().keyPressEvent(event)


class GainLabel(QLabel):
    def __init__(self, slider, width):
        super().__init__(minimumWidth=width)
        self.slider = slider
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.editor = None
        self.setToolTip(_("Введите уровень от {lo} до {hi} {unit}. ↑ и ↓ меняют его на 1. Enter применяет, Esc отменяет.",
                          lo=slider.minimum(), hi=slider.maximum(), unit=_("дБ")))

    def _edit(self):
        if self.editor is None:
            self.editor = GainEdit(self)
        self.editor.setGeometry(self.rect())
        self.editor.setText(str(self.slider.value()))
        self.editor.show()
        self.editor.setFocus()
        self.editor.selectAll()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._edit()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._edit()


class Choice(QComboBox):
    """A compact alternative to segmented options. Restore silently, emit on user choice."""
    changed = Signal(object)

    def __init__(self, options, value):
        super().__init__()
        self.values = [v for _, v in options]
        for label, v in options:
            self.addItem(label, v)
        self.set_value(value)
        self.activated.connect(lambda i: self.changed.emit(self.values[i]))

    def value(self):
        return self.currentData()

    def set_value(self, v):
        self.setCurrentIndex(self.values.index(v))


class MuteSlider(QSlider):
    """Display silence without overwriting the gain used by saved mixes."""
    muted = False

    def show_mute(self, muted, editable=True):
        if self.muted != muted:
            self.muted = muted
            self.update()
        # A fader manually dragged to the bottom must still be draggable up.
        self.setEnabled(editable and (not muted or self.value() == self.minimum()))

    def initStyleOption(self, option):
        super().initStyleOption(option)
        if self.muted:
            option.sliderPosition = option.sliderValue = self.minimum()


class Fader(MuteSlider):
    def __init__(self, name, minimum, maximum):
        super().__init__(Qt.Horizontal, minimum=minimum, maximum=maximum, accessibleName=name)
        self.setMinimumWidth(95)
        self.setFixedHeight(19)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setPageStep(3)
        self.setToolTip(_("{part}. Двойной щелчок возвращает 0 дБ. Крайнее левое положение выключает дорожку.", part=name))

    def show_level(self, muted, label, meter):
        self.show_mute(muted)
        if muted and not meter.muted:
            meter.clear()
            if label.editor is not None:
                label.editor.hide()
        meter.muted = muted
        label.setEnabled(self.isEnabledTo(self.parentWidget()))
        v = self.value()
        db = f"{v:+d}" if v else "0"
        if muted or v == self.minimum():
            db = "−∞"
        label.setText(db + _(" дБ"))

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setValue(0)

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class Meter(QWidget):
    """Two post-fader meters, 2 dB per segment. The existing playback tick drives both."""
    SEGMENTS = 24
    GREEN = QColor("#20bd81")
    AMBER = QColor("#f1ad32")
    RED = QColor("#ed5157")
    IDLE = QColor(128, 136, 150, 65)

    def __init__(self):
        super().__init__()
        self.green = self.GREEN
        self.setFixedHeight(7)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setToolTip(_("Уровень после регулировки громкости. Сверху левый канал, снизу правый. Красный означает пик выше 0 дБ."))
        self.level = self.held = (0, 0)
        self.muted = False
        self.clear()

    def clear(self):
        self._db = [-42., -42.]
        self._peak = [-42., -42.]
        self._hold_until = [0., 0.]
        self._last = 0.
        self._display((0, 0), (0, 0))

    def _display(self, level, held):
        if (level, held) != (self.level, self.held):
            self.level, self.held = level, held
            self.update()

    def show_level(self, peaks, now):
        if self.muted:
            return
        for i, peak in enumerate(peaks):
            db = 20 * math.log10(peak) if peak > 0 and math.isfinite(peak) else -42.
            db = min(6., max(-42., db))
            self._db[i] = max(db, self._db[i] - 54 * (now - self._last))
            if db >= self._peak[i]:
                self._peak[i], self._hold_until[i] = db, now + .55
            elif now > self._hold_until[i]:
                dt = now - max(self._last, self._hold_until[i])
                self._peak[i] = max(db, self._peak[i] - 32 * dt)
        self._last = now
        self._display(tuple(math.ceil((db + 42) / 2) for db in self._db),
                      tuple(math.ceil((db + 42) / 2) for db in self._peak))

    def resizeEvent(self, event):
        step = self.width() / self.SEGMENTS
        gap = min(2, int(step / 4))
        self._bars = [[QRect(round(i * step), y, max(1, round((i + 1) * step) - round(i * step) - gap), 3)
                       for i in range(self.SEGMENTS)] for y in (0, 4)]

    def paintEvent(self, event):
        p = QPainter(self)
        p.setPen(Qt.NoPen)
        for bars, level, held in zip(self._bars, self.level, self.held):
            p.setBrush(self.IDLE)
            p.drawRects(bars)
            for start, end, color in ((0, 16, self.green), (16, 21, self.AMBER), (21, 24, self.RED)):
                if level > start:
                    p.setBrush(color)
                    p.drawRects(bars[start:min(level, end)])
                if held > level and start < held <= end:
                    p.fillRect(bars[held - 1], color.lighter(128) if held <= 21 else color)
        p.end()


def channel_strip(name, fader, meter, gain, mute, solo, tile, pan, mini):
    strip = QFrame(objectName="channel")
    strip.setToolTip(fader.toolTip())
    layout = QHBoxLayout(strip)
    layout.setContentsMargins(6, 2, 6, 2)
    layout.setSpacing(7)
    tile.setFixedSize(25, 25)
    layout.addWidget(tile)
    title = QLabel(name, objectName="channelTitle")
    title.setFixedWidth(72)
    layout.addWidget(title)
    mute.setFixedSize(28, 28)
    layout.addWidget(mute)
    solo.setFixedSize(28, 28)
    layout.addWidget(solo)
    layout.addWidget(pan)
    pair = QVBoxLayout()
    pair.setSpacing(0)
    pair.addWidget(fader)
    pair.addWidget(meter)
    pair.addWidget(mini)
    layout.addLayout(pair, 1)
    gain.setObjectName("mixGain")
    gain.setAlignment(Qt.AlignCenter)
    gain.setFixedSize(59, 24)
    layout.addWidget(gain)
    return strip
