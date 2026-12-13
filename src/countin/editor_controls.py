"""Compact, optional editor controls. All edit actions use the main window's commands."""
from PySide6.QtCore import Qt, QRectF, QSettings, QPoint, Signal
from PySide6.QtGui import QColor, QPainter, QPalette
from PySide6.QtWidgets import QWidget, QPushButton, QGridLayout, QSlider, QLabel, QInputDialog

from .i18n import _


class EditLane(QWidget):
    menuRequested = Signal(bool, float, QPoint)

    def __init__(self, wave, loops):
        super().__init__()
        self.wave, self.loops = wave, loops
        self.setFixedHeight(23)
        self.setCursor(Qt.PointingHandCursor)
        self.hide()

    def sync(self):
        self.setVisible(bool(self.wave.loop if self.loops else self.wave.edits))
        self.update()

    def paintEvent(self, event):
        w = self.wave
        p = QPainter(self)
        p.fillRect(self.rect(), self.palette().alternateBase())
        if self.loops:
            if not w.loop:
                return
            a, b, active = w.loop
            blocks = [(a, b, _("Петля") if active else _("Петля выключена"), "#3977ce" if active else "#687586")]
        else:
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
            self.menuRequested.emit(self.loops, t, event.globalPosition().toPoint())


class GainSlider(QSlider):
    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.setValue(0)
            return
        super().mouseDoubleClickEvent(e)


class GainLabel(QLabel):
    def __init__(self, slider, width):
        super().__init__(minimumWidth=width)
        self.slider = slider
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(_("Ввести уровень. Двойной щелчок по ползунку — 0 дБ."))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            s = self.slider
            value, ok = QInputDialog.getInt(self, _("Громкость"), "dB", s.value(), s.minimum(), s.maximum())
            if ok:
                s.setValue(value)


class Meter(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(7, 26)
        self.level = 0
        self.clip = False

    def show_level(self, peak):
        level = min(26, round(26 * peak ** .5)) if 0 <= peak < 1 else 26
        if (level, peak > 1.) != (self.level, self.clip):
            self.level, self.clip = level, peak > 1.
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), self.palette().color(QPalette.Mid))
        p.fillRect(0, 26 - self.level, 7, self.level, QColor("#e44940" if self.clip else "#27ae71"))


def fold(parent_grid, title, key, header=None):
    panel = QWidget()
    grid = QGridLayout(panel)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setColumnStretch(1, 1)
    grid.setSpacing(8)
    button = QPushButton(objectName="tool", checkable=True)
    button.setStyleSheet("text-align:left; font-weight:600")
    key = "editor/show-" + key
    def display(on):
        panel.setVisible(on)
        button.setText(("▾  " if on else "▸  ") + title)
    button.setChecked(QSettings().value(key, True, type=bool))
    display(button.isChecked())
    button.toggled.connect(display)
    button.toggled.connect(lambda on: QSettings().setValue(key, on))
    if header is None:
        parent_grid.addWidget(button, parent_grid.rowCount(), 0, 1, 2)
    else:
        header.takeAt(0).widget().deleteLater()
        header.insertWidget(0, button, 1)
    parent_grid.addWidget(panel, parent_grid.rowCount(), 0, 1, 2)
    return grid
