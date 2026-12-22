"""Interactive stem EQ. Only Apply commits the auditioned mix."""
from collections import deque
from functools import lru_cache
from PySide6.QtCore import QThreadPool, Slot
from .jobs import Job
from copy import deepcopy
from math import log, cos, sin, radians

import numpy as np
from PySide6.QtCore import QEvent, QPointF, QRectF, QRegularExpression, QSettings, QTimer, Qt
from PySide6.QtGui import QImage, QPixmap, QRegularExpressionValidator
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QInputDialog,
                               QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QVBoxLayout, QWidget)

from . import studio
from .core import tone
from .i18n import _, language
from .separation import PARTS

COLORS = ("#61e3be", "#7ebaff", "#eaa0ff", "#ff9a70", "#ffdb78", "#9fe780", "#ff84a4", "#aca4ff",
          "#5cd7ee", "#e9b68c")
REFERENCES = (31.25, 62.5, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)
CENTRES = {
    tone.MIX: REFERENCES,
    "guitar": (80, 125, 250, 500, 1000, 2000, 4000, 8000),
    "vocals": (100, 200, 400, 1000, 2500, 4000, 6500, 12000),
    "bass": (31.25, 62.5, 125, 250, 500, 1000, 2000, 4000),
    "drums": (50, 100, 200, 500, 1000, 3000, 6000, 12000),
    "piano": (62.5, 125, 250, 500, 1000, 2000, 4000, 10000),
}
LIMITS = ((20, 20000), (-12, 12), (.2, 16))
GAIN_TYPES = tone.TYPES[:3]


def band(f=1000, g=0, q=1, kind="peaking"):
    return [kind, f, g, q, True]


def flat(key):
    return [band(f) for f in CENTRES.get(key, REFERENCES)]


def presets(key=tone.MIX):
    return {
        _("Ровно"): flat(key),
        _("Убрать гул"): [band(50, 0, 9, "notch"), band(76, 0, .75, "highpass")],
        _("Убрать грязь"): [band(260, -3.4, 1.25), band(520, -1.5, 1.3)],
        _("Смягчить песок"): [band(4250, -3, 2), band(7500, -3, .8, "highshelf")],
        _("Подчеркнуть атаку"): [band(290, -1.5), band(2450, 2.7, 1.2), band(5500, 1, .8, "highshelf")],
        _("Место для гитары"): [band(460, -1, 1.3), band(1550, -3.5, .86), band(3200, -1.4, 1.4)],
        _("Ритм-гитара"): [band(75, 0, .72, "highpass"), band(340, -2.7, 1.4), band(1850, 3, 1.15),
                          band(4800, -1.7, 2.2), band(9200, 0, .72, "lowpass")],
        _("Соло-гитара"): [band(100, 0, .75, "highpass"), band(820, 2.5), band(2200, 1.8), band(5000, -2, 1.6)],
        _("Ближе вокал"): [band(110, 0, .7, "highpass"), band(390, -2, 1.5), band(3100, 2.6),
                          band(9600, 1, .7, "highshelf")],
    }


def hint(hz):
    index = min(range(len(REFERENCES)), key=lambda i: abs(hz - REFERENCES[i]))
    ref = REFERENCES[index]
    label = (_("{k:g} кГц", k=ref/1000) if ref >= 1000 else
             _("{hz} Гц", hz=str(ref).replace(".", ",") if language() == "ru" else str(ref)))
    text = (
        _("Гул · Попробуй освободить самый низ для баса."),
        _("Резонанс · Проверь, не перекрывает ли гитара бас."),
        _("Полнота · Сильный срез сделает звук тонким."),
        _("Муть · Проверь гул при глушении ладонью."),
        _("Коробочный звук · Небольшой срез убирает гнусавость."),
        _("Атака · Подъём выделяет гитару в миксе."),
        _("Зерно · Лёгкий подъём добавляет разборчивости соло."),
        _("Присутствие · Следи за резкостью атаки."),
        _("Яркость · Прислушайся к шипению на перегрузе."),
        _("Воздух · Сравни со срезом верхних частот."),
    )[index]
    return f"{label}  ·  {text}"


def initial(curve, key=tone.MIX):
    view = dict(on=True, bands=flat(key))
    if curve and isinstance(curve[0], int):
        # Keep the original FIR until the first band edit.
        lo, mid, hi = curve
        view.update(legacy=list(curve), bands=[band(240, lo, .71, "lowshelf"), band(880, mid, .4),
                                                band(3200, hi, .71, "highshelf")])
    elif curve:
        view["bands"] = [[*b, True] for b in curve]
    return dict(side="A", A=view, B=dict(on=True, bands=flat(key)))


def clamp(x, lo=0, hi=1):
    return max(lo, min(hi, x))


def caption(p, rect, text, color, size=12, bold=False):
    font = p.font()
    font.setPixelSize(size)
    font.setBold(bold)
    p.setFont(font)
    p.setPen(QColor(color))
    p.drawText(rect, Qt.AlignCenter, text)


class BandEdit(QLineEdit):
    """Edit a readout in place without sending partial numbers to the audio engine."""

    def __init__(self, parent, rect, dial):
        super().__init__(parent, alignment=Qt.AlignCenter)
        self.dial = dial
        self.setGeometry(rect.toRect())
        self.setAccessibleName(dial.label)
        self.setAttribute(Qt.WA_MacShowFocusRect, False)
        self.setStyleSheet("QLineEdit { min-height:0; padding:0; border:1px solid #75c6ff;"
                           "border-radius:5px; background:#111c2a; color:#f3f6fa; font-size:14px; }")
        self.setValidator(QRegularExpressionValidator(QRegularExpression(r"[+-]?\d{0,5}([.,]\d{0,2})?"), self))
        self.setText(f"{dial.editor.point[dial.index]:.2f}")
        self.show()
        self.setFocus()
        self.selectAll()
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        # TabFocus buttons can change the band without taking focus on macOS.
        if event.type() == QEvent.MouseButtonPress and obj is not self:
            self.finish(True)
        return False

    def finish(self, apply, *, require_valid=False):
        if self.isHidden():
            return
        try:
            value = float(self.text().replace(",", "."))
        except ValueError:
            value = None
        valid = value is not None and self.dial.lo <= value <= self.dial.hi
        if require_valid and not valid:
            self.selectAll()
            return
        QApplication.instance().removeEventFilter(self)
        self.hide()
        self.deleteLater()
        if apply and valid and self.isModified():
            self.dial.editor.set_value(self.dial.index, value)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.finish(True)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Escape):
            commit = event.key() != Qt.Key_Escape
            self.finish(commit, require_valid=commit)
        else:
            super().keyPressEvent(event)


class Dial(QWidget):
    readout = QRectF(0, 89, 118, 22)

    def __init__(self, editor, index, label):
        super().__init__()
        self.editor, self.index, self.label = editor, index, label
        self.lo, self.hi = LIMITS[index-1]
        self.setFixedSize(118, 112)
        self.setCursor(Qt.SizeVerCursor)
        self.setAccessibleName(label)
        self.setMouseTracking(True)
        self.setToolTip(_("Тяни вверх или вниз. Shift для точности. Нажми на значение для ввода числа."))
        self.drag = None

    def fraction(self):
        val = self.editor.point[self.index]
        if self.index == 2:
            return (val+12)/24
        return log(val/self.lo)/log(self.hi/self.lo)

    def set_fraction(self, v):
        t = clamp(v)
        self.editor.set_value(self.index, 24*t-12 if self.index == 2 else self.lo*(self.hi/self.lo)**t)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            if self.readout.contains(e.position()):
                BandEdit(self, self.readout, self)
            elif e.modifiers() & Qt.ControlModifier:
                self.editor.set_value(self.index, band()[self.index])
            else:
                self.drag = e.globalPosition().y(), self.fraction()

    def mouseMoveEvent(self, e):
        if self.drag:
            y, t = self.drag
            self.set_fraction(t+(y-e.globalPosition().y())/(1500 if e.modifiers() & Qt.ShiftModifier else 180))
        else:
            self.setCursor(Qt.IBeamCursor if self.readout.contains(e.position()) else Qt.SizeVerCursor)

    def mouseReleaseEvent(self, e):
        self.drag = None

    def wheelEvent(self, e):
        self.set_fraction(self.fraction()+e.angleDelta().y()/(120000 if e.modifiers() & Qt.ShiftModifier else 12000))

    def mouseDoubleClickEvent(self, e):
        self.drag = None
        if e.button() == Qt.LeftButton:
            BandEdit(self, self.readout, self)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        e = self.editor
        c = e.color if self.isEnabled() else "#667589"
        t = self.fraction()
        r = 33 if self.index == 2 else 27
        rect = QRectF(59-r, 53-r, 2*r, 2*r)
        p.setPen(QPen(QColor("#405064"), 3))
        p.drawArc(rect, 225*16, -270*16)
        start = .5 if self.index == 2 else 0.
        p.setPen(QPen(QColor(c), 3.5, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(rect, round((225-270*start)*16), round(-270*(t-start)*16))
        fill = QRadialGradient(57, 37, 48)
        fill.setColorAt(0, QColor("#485363"))
        fill.setColorAt(1, QColor("#161d27"))
        p.setBrush(fill)
        p.setPen(QPen(QColor("#101722"), 1.4))
        p.drawEllipse(rect.adjusted(4, 4, -4, -4))
        a = radians(270*t-225)
        p.setPen(QPen(QColor(c), 3, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(*(QPointF(59+d*cos(a), 53+d*sin(a)) for d in (r-14, r-8)))
        caption(p, QRectF(0, 0, 118, 16), self.label, "#aebed3", 12)
        value = e.point[self.index]
        text = (f"{value:.2f} Hz", f"{value:+.2f} dB", f"{value:.2f}")[self.index-1]
        caption(p, self.readout, text, c, 14, True)


class Graph(QWidget):
    def __init__(self, editor):
        super().__init__()
        self.e = editor
        self.setMinimumSize(480, 235)
        self.setMouseTracking(True)
        self.drag = None
        self.spectrum = None
        self.grid_key = self.curve_key = None
        self.setToolTip(_("Тяни точку за частоту и усиление. Колесо меняет Q. Удерживай наушники для Solo."))

    def x(self, f):
        return 28 + np.log10(f/20)*(self.width()-72)/3

    def y(self, g):
        return 20+(12-g)*(self.height()-54)/24

    def pos(self, b):
        return QPointF(self.x(b[1]), self.y(b[2] if b[0] in GAIN_TYPES else 0))

    def popup(self):
        pt = self.pos(self.e.point)
        return QRectF(clamp(pt.x()-91, 5, self.width()-188),
                      pt.y()+20 if pt.y()+86 < self.height()-18 else pt.y()-78, 182, 58)

    def phones(self):
        r = self.popup()
        return QRectF(r.right()-48, r.top()+9, 39, 39)

    def frequency_rect(self):
        r = self.popup()
        return QRectF(r.x()+4, r.y()+6, 127, 23)

    def hit(self, pt):
        return min((i for i, b in enumerate(self.e.bands) if (self.pos(b)-pt).manhattanLength() < 17),
                   key=lambda i: (self.pos(self.e.bands[i])-pt).manhattanLength(), default=None)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        pt = event.position()
        if self.frequency_rect().contains(pt):
            BandEdit(self, self.frequency_rect(), self.e.dials[0])
            return
        phones = self.phones().contains(pt)
        i = self.hit(pt)
        if not phones:
            if i is None:
                return
            self.e.select(i)
        if phones or self.e.s_down:
            self.e.audition(True)
        self.drag = pt, self.pos(self.e.point), self.e.point[3], phones or self.e.s_down, False

    def mouseDoubleClickEvent(self, event):
        pt = event.position()
        if self.hit(pt) is None and not self.popup().contains(pt):
            self.e.add(*self.coords(pt))

    def coords(self, pt):
        return (20*1000**clamp((pt.x()-28)/(self.width()-72)),
                clamp(12-24*(pt.y()-20)/(self.height()-54), -12, 12))

    def mouseMoveEvent(self, event):
        pt = event.position()
        if not self.drag:
            if self.frequency_rect().contains(pt):
                self.setCursor(Qt.IBeamCursor)
                return
            over = self.hit(pt) is not None or self.phones().contains(pt)
            self.setCursor(Qt.PointingHandCursor if over else Qt.CrossCursor)
            return
        origin, node, q, solo, moved = self.drag
        delta = pt-origin
        if not moved and delta.manhattanLength() < 4:
            return
        self.drag = origin, node, q, solo, True
        f, gain = self.coords(node+delta)
        b = self.e.point
        b[1] = f
        if event.modifiers() & Qt.ControlModifier or b[0] not in GAIN_TYPES:
            b[3] = clamp(q*2**(-delta.y()/50), .2, 16)
        else:
            b[2] = gain
        self.e.edited()

    def mouseReleaseEvent(self, event):
        if self.drag:
            _, _, _, solo, moved = self.drag
            self.drag = None
            if solo:
                self.e.audition(False)
            elif not moved:
                self.e.toggle(self.e.index)

    def wheelEvent(self, event):
        self.e.set_value(3, self.e.point[3]*2**(event.angleDelta().y()/720))

    def path(self, xs, ys):
        path = QPainterPath()
        path.moveTo(float(xs[0]), float(ys[0]))
        for x, y in zip(xs[1:], ys[1:]):
            path.lineTo(float(x), float(y))
        return path

    def layer(self, draw):
        scale = self.devicePixelRatioF()
        pix = QPixmap(self.size() * scale)
        pix.setDevicePixelRatio(scale)
        pix.fill(Qt.transparent)
        with QPainter(pix) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            draw(painter)
        return pix

    def draw_grid(self, p):
        w, h = self.width(), self.height()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#11151d"))
        p.drawRoundedRect(QRectF(self.rect()), 14, 14)
        for f in (20, 30, 40, 50, 60, 70, 80, 90, 100, 150, 200, 300, 400, 500, 600, 800,
                  1000, 1500, 2000, 3000, 4000, 5000, 6000, 8000, 10000, 15000, 20000):
            x = self.x(f)
            marked = f in (20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000)
            p.setPen(QColor("#303641" if marked else "#202632"))
            p.drawLine(QPointF(x, 13), QPointF(x, h-27))
            if marked:
                caption(p, QRectF(x-20, h-24, 40, 18), str(f) if f < 1000 else f"{f//1000}k", "#a4b0c2")
        for db in range(-12, 13, 3):
            y = self.y(db)
            p.setPen(QColor("#505b70" if db == 0 else "#292f39"))
            p.drawLine(QPointF(12, y), QPointF(w-40, y))
            caption(p, QRectF(w-38, y-9, 34, 18), f"{db:+d}" if db else "0", "#a2b0c4")

    def paintEvent(self, event):
        # Only the spectrum changes on each audio tick. Keep the handles and EQ
        # curve above it, including when the window moves between displays.
        e = self.e
        h = self.height()
        grid_key = self.size(), self.devicePixelRatioF(), self.font().key()
        if grid_key != self.grid_key:
            self.grid = self.layer(self.draw_grid)
            self.grid_key = grid_key
        curve_key = (grid_key, e.index, e.listening, e.view["on"], tuple(map(tuple, e.bands)),
                     tuple(e.view.get("legacy", ())), e.w.sr)
        if curve_key != self.curve_key:
            self.overlay = self.layer(self.draw_curve)
            self.curve_key = curve_key
        p = QPainter(self)
        p.drawPixmap(0, 0, self.grid)
        if self.spectrum is not None:
            freq, ys = self.spectrum
            xs = self.x(freq)
            # Rasterize the two translucent areas together at logical resolution.
            # Filling jagged, antialiased paths on Retina can stall the audio callback.
            traces = 14+(h-43)*np.clip(-ys/90, 0, 1)
            cols = np.arange(28, int(xs[-1])+1)
            top, bottom = int(traces.min()), int(traces.max()) + 1
            rows = np.arange(top, bottom, dtype=np.float32)[:, None]
            mask = np.zeros((len(rows), len(cols)), dtype=np.uint8)
            for trace in traces:
                mask += rows >= np.interp(cols, xs, trace).astype(np.float32)
            fill = QColor(115, 155, 194, 56)
            shade = QImage(mask.data, len(cols), len(rows), mask.strides[0], QImage.Format_Indexed8)
            shade.setColorTable([0, QColor(115, 155, 194, 30).rgba(), fill.rgba()])
            p.drawImage(28, top, shade.convertToFormat(QImage.Format_ARGB32_Premultiplied))
            p.fillRect(28, bottom, len(cols), h-28-bottom, fill)
            for trace, color in zip(traces, ("#8594a6", "#749fc5")):
                p.setPen(QPen(QColor(color), 0))
                p.setBrush(Qt.NoBrush)
                p.drawPath(self.path(xs, trace))
        p.drawPixmap(0, 0, self.overlay)

    def draw_curve(self, p):
        e = self.e
        w, h = self.width(), self.height()
        xs = np.linspace(28, w-44, min(w-71, 512))
        freq = 20*1000**((xs-28)/(w-72))
        for i, b in enumerate(e.bands):
            if not b[4] or not e.view["on"] or (b[0] in GAIN_TYPES and not b[2]):
                continue
            color = QColor(COLORS[i])
            color.setAlpha(50 if i == e.index else 24)
            gain = 20*np.log10(tone.response(freq, [b[:4]]).clip(.25, 4))
            path = self.path(xs, self.y(gain))
            path.lineTo(xs[-1], self.y(0))
            path.lineTo(xs[0], self.y(0))
            p.fillPath(path, color)
        curve = tone.active(e.view)
        if curve and isinstance(curve[0], int):
            fir = tone.kernel(e.w.sr, curve)
            amp = np.interp(freq, np.fft.rfftfreq(8192, 1/e.w.sr), abs(np.fft.rfft(fir, 8192)))
        else:
            amp = tone.response(freq, curve)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor("#ffca60" if e.view["on"] else "#8291a3"), 2.6))
        p.drawPath(self.path(xs, self.y(np.clip(20*np.log10(amp.clip(1e-6)), -12.4, 12.4))))
        if e.listening:
            watch = tone.response(freq, e.monitor())
            p.fillRect(QRectF(self.x(e.point[1])-1, 13, 2, h-40), QColor("#ff8294"))
            p.setPen(QPen(QColor("#ff8294"), 1.6, Qt.DashLine))
            p.drawPath(self.path(xs, self.y(np.clip(20*np.log10(watch.clip(1e-6)), -12, 12))))
        for i, b in enumerate(e.bands):
            pt = self.pos(b)
            if i == e.index:
                p.setPen(QPen(QColor("#f5f8ff"), 2))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(pt, 12, 12)
            on = b[4] and e.view["on"]
            p.setPen(QPen(QColor(COLORS[i]), 2, Qt.SolidLine if on else Qt.DashLine))
            p.setBrush(QColor(COLORS[i] if on else "#171d26"))
            p.drawEllipse(pt, 7, 7)
        rect = self.popup()
        p.setPen(QPen(QColor(e.color), 1))
        p.setBrush(QColor("#f5222934"))
        p.drawRoundedRect(rect, 11, 11)
        _, hz, gain, q, _on = e.point
        caption(p, self.frequency_rect(), f"{hz:.2f} Hz", e.color, 14, True)
        caption(p, QRectF(rect.x()+4, rect.y()+29, 127, 20), f"{gain:+.1f} dB   Q {q:.2f}", "#dee7f4")
        box = self.phones()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#ca4055" if e.listening else "#394454"))
        p.drawRoundedRect(box, 9, 9)
        p.setPen(QPen(QColor("white"), 2.2))
        p.drawArc(box.adjusted(9, 9, -9, -9), 0, 180*16)
        for x in (box.left()+9, box.right()-13):
            p.drawRoundedRect(QRectF(x, box.top()+19, 4, 10), 1.5, 1.5)


class BandButton(QPushButton):
    """Draw a circular control independently of native push button margins."""

    def __init__(self, label, **kwargs):
        super().__init__(label, **kwargs)
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.setAttribute(Qt.WA_MacShowFocusRect, False)
        self.setFixedSize(32, 32)
        self.color = None
        self.selected = False

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        plus = self.text() == "+"
        focus = self.selected or self.hasFocus()
        edge = "#f5f8ff" if focus else "#91a2b8" if self.isEnabled() else "#455064"
        p.setPen(QPen(QColor(edge), 2 if focus else 1,
                      Qt.SolidLine if self.color or plus or focus else Qt.DashLine))
        fill = QColor(self.color or ("#2b3543" if plus else "#18202d"))
        p.setBrush(fill.darker(120) if self.isDown() else fill)
        p.drawEllipse(QPointF(16, 16), 15, 15)
        ink = "#101c2a" if self.color else "#bbc9da" if self.isEnabled() else "#738095"
        caption(p, QRectF(self.rect()), self.text(), ink, 18 if plus else 14, True)


class PresetMenu(QPushButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#e0e9f5" if self.isEnabled() else "#8090a4"))
        for dx in (-6, 0, 6):
            p.drawEllipse(QPointF(self.width()/2+dx, self.height()/2), 1.65, 1.65)


class Compare(QPushButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        for i, label in enumerate(("A", "/", "B")):
            rect = QRectF(self.width()/2-24+i*16, 0, 16, self.height())
            active = label == self.parent().bank["side"]
            caption(p, rect, label, "#5bafff" if active else "#8a99ad", 15, active)


@lru_cache(maxsize=4)
def spectrum_axes(sr):
    return np.hanning(8192), np.fft.rfftfreq(8192, 1/sr), np.geomspace(20, min(20000, sr*.5), 440)


def analyse(job, key, chunks, sr, curve):
    window, freq, f = spectrum_axes(sr)
    data = chunks[-1][-8192:] if len(chunks[-1]) >= 8192 else np.concatenate(chunks)[-8192:]
    if hasattr(tone.native, "eq_amplitude") and data.dtype == np.float32:
        amp = tone.native.eq_amplitude(data, window)
    else:
        power = np.abs(np.fft.rfft(data * window[-len(data):, None], n=8192, axis=0))**2
        amp = np.sqrt(power.mean(axis=1))/2048
    if curve and isinstance(curve[0], int):
        gain = abs(np.fft.rfft(tone.kernel(sr, curve), 8192))
    else:
        gain = tone.response(np.maximum(freq, 1.), curve)
    post = amp*gain
    scale = 1.
    before, after = np.linalg.norm(amp), np.linalg.norm(post)
    if min(before, after) > 1e-4:
        scale = float(np.clip(before/after, .5, 2.))
    levels = np.array([np.interp(f, freq, y) for y in (amp, post)])
    return key, curve, f, 20*np.log10(np.maximum(levels, 1e-6)), scale


class Equalizer(QDialog):
    def __init__(self, w, *, take=None):
        super().__init__(w, windowTitle="Guitar EQ" if take else _("Эквалайзер дорожек"))
        self.take = take
        self.w = w
        self.banks = {"guitar": take[0]} if take else deepcopy(w.player.eq_banks)
        self.selections = {}
        self.index = 0
        self.s_down = self.listening = self.temporary = self.requested = False
        self.started_original = w.ab.isChecked()
        self.song = w.current
        studio.decorate(self, 930)
        self.setStyleSheet(self.styleSheet()+"""
            QDialog#practicePanel {background:#202733}
            QLabel {color:#c0cddd}
            QPushButton {background:#2b3543; color:#e0e9f5; border-color:#435064}
            QPushButton:checked, QPushButton#go {background:#75c6ff; color:#0c1b2a}
            QPushButton#presetMenu {padding:0; border-radius:16px;}
            QPushButton#presetMenu:disabled {border:1px solid #394654; background:#232c39;}
            QPushButton#presetMenu::menu-indicator {image:none; width:0; height:0;}
            QComboBox {background:#303a49; color:#f3f6fa; border:1px solid #455065;
                       border-radius:8px; padding:4px 30px 4px 9px; min-height:23px}
        """)
        self.resize(min(960, w.screen().availableGeometry().width()-48),
                    min(635, w.screen().availableGeometry().height()-76))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 13, 14, 13)
        layout.setSpacing(9)
        self.track = QComboBox()
        self.track.addItem(_("Весь микс"), tone.MIX)
        for key, name, *_rest in PARTS:
            if key in w.parts and (key in w.player.eq or w.mix_visibility[key].isChecked()):
                self.track.addItem(_(name), key)
        if self.track.count() == 1:
            for key, name, *_rest in PARTS:
                self.track.addItem(_(name), key)
        if take:
            self.track.clear()
            self.track.addItem(_("Моя гитара"), "guitar")
            self.track.setEnabled(False)
        self.power = QPushButton("EQ", checkable=True, toolTip=_("Включить или обойти эквалайзер дорожки"))
        self.power.clicked.connect(self.bypass)
        self.presets = QComboBox()
        self.presets.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.presets.setMinimumContentsLength(18)
        self.presets.setMaximumWidth(260)
        self.library = presets()
        self.custom = {}
        for name, value in studio.stored("equalizer", {}).items():
            # Dev 202 stored just a list of bands. A legacy FIR also needs its exact gains.
            view = dict(on=True, bands=value) if isinstance(value, list) else value
            if name.strip() and tone.valid_view(view):
                self.custom[name] = view
        self.refresh_presets()
        self.presets.activated.connect(self.load_preset)
        save = QPushButton(_("Сохранить пресет"), clicked=self.save_preset)
        manage = PresetMenu(objectName="presetMenu", toolTip=_("Управление пресетами"))
        manage.setFixedSize(32, 32)
        manage.setAccessibleName(_("Управление пресетами"))
        self.actions = QMenu(manage)
        manage.setMenu(self.actions)
        self.overwrite = self.actions.addAction(_("Перезаписать…"), self.overwrite_preset)
        self.rename = self.actions.addAction(_("Переименовать…"), self.rename_preset)
        self.remove_preset = self.actions.addAction(_("Удалить пресет…"), self.delete_preset)
        self.manage = manage
        self.compare = Compare(self, toolTip=_("Переключить A/B. Shift + клик копирует в другой вариант."))
        self.compare.setFixedWidth(68)
        self.compare.setAccessibleName("A/B")
        self.compare.clicked.connect(self.flip)
        studio.row(layout, self.power, self.track, None, self.presets, save, manage, None, self.compare)
        self.graph = Graph(self)
        layout.addWidget(self.graph, 1)
        self.numbers = []
        line = QHBoxLayout()
        layout.addLayout(line)
        line.setSpacing(6)
        for i in range(tone.MAX_BANDS):
            btn = BandButton(str(i+1), clicked=lambda _, i=i: self.toggle(i))
            btn.setToolTip(_("Клик включает или выключает полосу. Shift + клик выбирает её."))
            self.numbers.append(btn)
            line.addWidget(btn)
        self.plus = BandButton("+", clicked=lambda: self.add(), toolTip=_("Добавить полосу"))
        line.addWidget(self.plus)
        line.addStretch()
        self.info = QLabel()
        self.info.setMinimumWidth(0)
        line.addWidget(self.info)
        line.addStretch()
        self.remove = QPushButton(_("Удалить"), clicked=self.delete)
        line.addWidget(self.remove)
        line.addWidget(QPushButton(_("Сбросить"), clicked=lambda: self.load_preset(1)))
        self.dials = [Dial(self, i, label) for i, label in enumerate((_("Частота"), _("Усиление"), "Q"), 1)]
        studio.row(layout, None, *self.dials, None)
        self.hints = QPushButton(_("Подсказки"), checkable=True, checked=studio.stored("eqHints", True))
        self.spec = QPushButton(_("Спектр"), checkable=True, checked=studio.stored("eqSpec", True))
        self.freeze = QPushButton(_("Стоп-кадр"), checkable=True)
        self.match = QPushButton("Auto Gain", checkable=True, toolTip=_("Выровнять громкость при прослушивании EQ"))
        self.match.toggled.connect(self.reset_level)
        self.pending_fft = False
        self.blocks = deque(maxlen=128)
        self.spec.toggled.connect(self.freeze.setEnabled)
        self.freeze.setEnabled(self.spec.isChecked())
        self.spec.toggled.connect(lambda on: studio.save("eqSpec", on))
        self.hints.toggled.connect(lambda on: studio.save("eqHints", on))
        self.note = QLabel()
        self.note.setAlignment(Qt.AlignCenter)
        self.note.setStyleSheet("color:#9fb2ce; font-size:13px")
        self.hints.toggled.connect(self.note.setVisible)
        self.note.setVisible(self.hints.isChecked())
        layout.addWidget(self.note)
        self._transport(layout)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setFocusPolicy(Qt.TabFocus)
        self.track.currentIndexChanged.connect(self.change_track)
        self.track.setFocusPolicy(Qt.TabFocus)
        self.presets.setFocusPolicy(Qt.TabFocus)
        self.graph.setFocusPolicy(Qt.StrongFocus)
        self.graph.setFocus()
        self.change_track()
        self.timer = QTimer(self, interval=60, timeout=self.tick)
        self.finished.connect(self.finish)
        if take:
            for button in (self.spec, self.freeze, self.match):
                button.hide()
            return
        w.ab.setChecked(False)
        # Keep the first FFT out of the initial layout and font loading pass.
    def _transport(self, layout):
        from .gui import glyph_button

        self.paused_at = None
        footer = QHBoxLayout()
        layout.addLayout(footer)
        left, keys, right = QHBoxLayout(), QHBoxLayout(), QHBoxLayout()
        for group, stretch in ((left, 1), (keys, 0), (right, 1)):
            footer.addLayout(group, stretch)
            group.setSpacing(7)
        apply = QPushButton(_("Применить"), objectName="go", clicked=self.accept)
        right.addStretch()
        for group, buttons in ((left, (studio.close_button(self), self.spec, self.freeze)),
                               (right, (self.match, self.hints, apply))):
            for button in buttons:
                button.setStyleSheet("padding:6px 8px")
                group.addWidget(button)
        left.addStretch()

        def control(kind, title):
            primary = kind == "play"
            size = 48 if primary else 36
            button = glyph_button(kind, title, lambda: self._command(kind), "eqTransport",
                                  QColor("#071b2d" if primary else "#e0e9f5"), 24 if primary else 20)
            button.setStyleSheet(f"""
                QPushButton#eqTransport {{ padding:0; border:none; border-radius:{size//2}px;
                    min-width:{size}px; max-width:{size}px; min-height:{size}px; max-height:{size}px;
                    background:{'#24b5ff' if primary else '#303c4c'}; }}
                QPushButton#eqTransport:hover {{ background:{'#55c6ff' if primary else '#42536a'}; }}
                QPushButton#eqTransport:checked {{ background:#0967ac; }}
                QPushButton#eqTransport:disabled {{ background:#29323f; }}
            """)
            keys.addWidget(button, 0, Qt.AlignCenter)
            return button

        self.home = control("start", _("В начало") if self.take else _("К отсчёту (Home)"))
        self.stop = control("stop", _("Стоп"))
        self.play = control("play", _("Играть"))
        self.loop = control("loop", _("Цикл"))
        self.loop.setCheckable(True)
        self.controls = dict(start=self.home, stop=self.stop, play=self.play, loop=self.loop)
        self._sync_transport()

    def _command(self, kind):
        w = self.w
        if self.take:
            if w.take_panel:
                if kind == "stop" and w.take_panel.preparing():
                    w.take_panel.cancel_prepare()
                else:
                    w.take_panel.transport_buttons[kind].click()
        elif kind == "start":
            self.paused_at = None
            w._to_start()
        elif kind == "stop":
            self.paused_at = None
            w._stop()
        elif kind == "loop":
            self.paused_at = None
            w._song_loop()
        elif w.play_start is not None or w.want_play:
            self.paused_at = w.player.source_position(w.ready_preview) if w.play_start is not None else None
            w._stop()
        elif self.paused_at is not None:
            at, self.paused_at = self.paused_at, None
            w._play_at(at)
        else:
            w._play_song()
        self._sync_transport()

    def _sync_transport(self):
        from .gui import glyph

        w = self.w
        if self.take:
            panel = w.take_panel
            if not panel:
                for button in self.controls.values():
                    button.setEnabled(False)
                return
            for kind, button in self.controls.items():
                button.setEnabled(panel.transport_buttons[kind].isEnabled() or (kind == "stop" and panel.preparing()))
            self.loop.setChecked(panel.repeat.isChecked())
            playing = panel.busy()
        else:
            playing = w.play_start is not None or w.want_play
            ready = bool(w.current and w.current.analysis and not w.job and
                         not (w.take_panel and w.take_panel.capturing()))
            self.play.setEnabled(ready and not self.listening)
            self.home.setEnabled(ready and not self.listening)
            self.stop.setEnabled(playing or self.paused_at is not None)
            self.loop.setChecked(w.loop_on)
            self.loop.setEnabled(ready and not self.listening and bool(w.wave.sel or w.loop))
            tip = _("Петля") if w.wave.sel or w.loop else _("Выделить фрагмент для повтора (L)")
            if self.loop.toolTip() != tip:
                self.loop.setToolTip(tip)
        icon = "pause" if playing else "play"
        if self.play.property("playState") != icon:
            self.play.setProperty("playState", icon)
            self.play.setIcon(glyph(icon, QColor("#071b2d"), 24))
            text = _("Пауза") if playing else _("Играть")
            self.play.setToolTip(text)
            self.play.setAccessibleName(text)

    @property
    def bank(self):
        return self.banks[self.track.currentData()]

    @property
    def view(self):
        return self.bank[self.bank["side"]]

    @property
    def bands(self):
        return self.view["bands"]

    @property
    def point(self):
        return self.bands[self.index]

    @property
    def color(self):
        return COLORS[self.index] if self.point[4] and self.view["on"] else "#93a1b4"

    def change_track(self):
        self.audition(False)
        key = self.track.currentData()
        self.library[_("Ровно")] = flat(key)
        if key not in self.banks:
            self.banks[key] = initial(self.w.player.eq.get(key), key)
        else:
            for side in ("A", "B"):
                view = self.bank[side]
                if view == dict(on=True, bands=[band()]):
                    view["bands"] = flat(key)
        self.graph.spectrum = None
        self.select_default()

    def select_default(self, *, reset=False):
        key = self.track.currentData(), self.bank["side"]
        if not reset and key in self.selections:
            self.select(min(self.selections[key], len(self.bands)-1))
        elif self.bands == self.library[_("Ровно")]:
            self.select(self.bands.index(band()))
        else:
            self.select(next((i for i, b in enumerate(self.bands) if b[2]), 0))

    def refresh_presets(self):
        self.presets.clear()
        self.presets.addItems([_("Вручную"), *self.library])
        if self.custom:
            self.presets.insertSeparator(self.presets.count())
            self.presets.addItem(_("Мои пресеты"))
            self.presets.model().item(self.presets.count()-1).setEnabled(False)
            for name in sorted(self.custom, key=str.casefold):
                self.presets.addItem(name, name)

    def load_preset(self, index):
        if index <= 0:
            self.sync()
            return
        self.audition(False)
        name = self.presets.itemData(index)
        if name is not None:
            view = dict(deepcopy(self.custom[name]), preset=name)
        else:
            view = dict(on=True, bands=deepcopy(self.library[self.presets.itemText(index)]))
        self.bank[self.bank["side"]] = view
        self.select_default(reset=True)
        self.preview()

    def preset_name(self, old=""):
        title = _("Переименовать…") if old else _("Сохранить пресет")
        text, ok = QInputDialog.getText(self, title, _("Название"), text=old)
        name = text.strip()
        if not ok or name == old:
            return None
        reserved = {*self.library, _("Вручную"), _("Мои пресеты")}
        if not name or name.casefold() in {key.casefold() for key in reserved}:
            QMessageBox.warning(self, title, _("Выберите другое название пресета."))
            return None
        for key in self.custom:
            if key != old and key.casefold() == name.casefold():
                if old:
                    QMessageBox.warning(self, title, _("Пресет с таким названием уже есть."))
                    return None
                return key
        return name

    def store_presets(self, custom):
        studio.save("equalizer", custom)
        settings = QSettings()
        settings.sync()
        if settings.status() != QSettings.NoError:
            QMessageBox.warning(self, "EQ", _("Не удалось сохранить пресеты."))
            return False
        self.custom = custom
        self.refresh_presets()
        return True

    def save_preset(self):
        if name := self.preset_name():
            self.write_preset(name)

    def overwrite_preset(self):
        self.write_preset(self.view["preset"])

    def write_preset(self, name):
        if name in self.custom and QMessageBox.question(
                self, "EQ", _("Перезаписать пресет «{name}»?", name=name),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        saved = dict(on=True, bands=deepcopy(self.bands))
        if "legacy" in self.view:
            saved["legacy"] = list(self.view["legacy"])
        if self.store_presets({**self.custom, name: saved}):
            self.view["preset"] = name
            self.sync()

    def rename_preset(self):
        old = self.view["preset"]
        if name := self.preset_name(old):
            self.change_name(old, name)

    def delete_preset(self):
        name = self.view["preset"]
        if QMessageBox.question(self, "EQ", _("Удалить пресет «{name}»? Настройки песен сохранятся.", name=name),
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.change_name(name, None)

    def change_name(self, old, new):
        custom = self.custom.copy()
        value = custom.pop(old)
        if new:
            custom[new] = value
        if self.store_presets(custom):
            # Songs contain independent curves, never live links to shared presets.
            for bank in self.banks.values():
                for side in ("A", "B"):
                    view = bank[side]
                    if view.get("preset") == old:
                        if new:
                            view["preset"] = new
                        else:
                            view.pop("preset")
            self.sync()

    def flip(self):
        self.audition(False)
        other = "B" if self.bank["side"] == "A" else "A"
        if QApplication.keyboardModifiers() & Qt.ShiftModifier:
            self.bank[other] = deepcopy(self.view)
            self.selections[self.track.currentData(), other] = self.index
        else:
            self.bank["side"] = other
        self.select_default()
        self.preview()

    def bypass(self, on):
        self.view["on"] = on
        self.sync()
        self.preview()

    def select(self, i):
        self.index = i
        self.sync()

    def toggle(self, i):
        self.select(i)
        if not QApplication.keyboardModifiers() & Qt.ShiftModifier:
            self.point[4] = not self.point[4]
            self.edited()

    def add(self, hz=None, gain=0):
        if len(self.bands) >= tone.MAX_BANDS:
            return
        if hz is None:
            hz = max(CENTRES.get(self.track.currentData(), REFERENCES) + REFERENCES,
                     key=lambda f: min(abs(log(f/b[1])) for b in self.bands))
        self.index = len(self.bands)
        self.bands.append(band(hz, gain))
        self.edited()

    def delete(self):
        self.audition(False)
        self.bands.pop(self.index)
        if not self.bands:
            self.bands.append(band())
        self.index = min(self.index, len(self.bands)-1)
        self.edited()

    def set_value(self, key, value):
        self.point[key] = clamp(value, *LIMITS[key-1])
        self.edited()

    def edited(self):
        self.view.pop("legacy", None)
        self.sync()
        self.preview()

    def sync(self):
        self.selections[self.track.currentData(), self.bank["side"]] = self.index
        self.compare.setAccessibleDescription(self.bank["side"])
        self.compare.update()
        self.power.setChecked(self.view["on"])
        name = self.view.get("preset")
        custom = self.custom.get(name) if isinstance(name, str) else None
        self.manage.setEnabled(custom is not None)
        if custom:
            changed = custom["bands"] != self.bands or custom.get("legacy") != self.view.get("legacy")
            self.overwrite.setEnabled(changed)
            index = self.presets.findData(name)
            self.presets.setItemText(index, name + (" *" if changed else ""))
        else:
            index = next((i for i, b in enumerate(self.library.values(), 1) if b == self.bands), 0)
        previous = self.presets.currentIndex()
        if previous != index and self.presets.itemData(previous) is not None:
            self.presets.setItemText(previous, self.presets.itemData(previous))
        self.presets.setCurrentIndex(index)
        self.presets.setToolTip(self.presets.currentText())
        for i, btn in enumerate(self.numbers):
            btn.setVisible(i < len(self.bands))
            if i >= len(self.bands):
                continue
            active = self.bands[i][4] and self.view["on"]
            btn.color = COLORS[i] if active else None
            btn.selected = i == self.index
            btn.update()
            btn.setAccessibleName(f"{i+1} · " + (_("Вкл.") if active else _("Выкл.")))
        self.plus.setEnabled(len(self.bands) < tone.MAX_BANDS)
        self.note.setText(hint(self.point[1]))
        self.dials[1].setEnabled(self.point[0] in GAIN_TYPES)
        for d in self.dials:
            d.update()
        self.graph.update()

    def curves(self):
        result = self.w.player.eq.copy()
        for key, bank in self.banks.items():
            curve = tone.active(bank[bank["side"]])
            if curve:
                result[key] = curve
            else:
                result.pop(key, None)
        return result

    def monitor(self):
        return (("bandpass", self.point[1], 0, self.point[3]),)

    def preview(self):
        if self.take:
            self.take[1](self.bank, self.monitor() if self.listening else None)
            return
        w = self.w
        listen = self.track.currentData() if self.listening else None
        curves = {} if listen and listen != tone.MIX else self.curves()
        if listen:
            curves[listen] = self.monitor()
        for curve in curves.values():
            if isinstance(curve[0], tuple):
                r = tone.radius(w.sr, curve)
                if r >= 2048:
                    tone.transfer(w.sr, curve, tone.window_size(r))
        if listen or not curves.get(self.track.currentData()):
            self.reset_level()
        w.player.preview_eq(curves, listen)
        if tone.needs_stems(curves) and not self.requested:
            self.requested = True
            if w._full_stems() is None:
                w._request_parts()
            else:
                w._activate_mix()

    def audition(self, on):
        if on == self.listening:
            return
        self.listening = on
        if self.take:
            self.preview()
            return
        w = self.w
        if w.current is not self.song:
            return
        self.preview()
        ready = self.track.currentData() == tone.MIX or w._full_stems() is not None
        if on and w.play_start is None and not w.want_play and ready:
            self.temporary = True
            self.position = w.wave.play_t
            start = w.loop[0] if w.loop_on and w.loop else self.position or 0.
            w._play_at(start)
        if not on and self.temporary:
            w._stop()
            w.wave.play_t = self.position
            w.wave.update()
            self.temporary = False
        self.graph.update()
        self.tick()

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def tick(self):
        w = self.w
        self._sync_transport()
        if self.take:
            return
        if w.current is not self.song:
            self.reject()
            return
        playing = w.play_start is not None
        info = "◉  SOLO" if self.listening else ""
        if w.sep_job and self.requested:
            info = _("Готовлю дорожки…")
        elif self.requested and w._full_stems() is None:
            self.requested = False
            info = _("Нет дорожек")
        elif "legacy" in self.view:
            info = _("Старый EQ") if not self.listening else info
        if info != self.info.text():
            self.info.setText(info)
            self.info.setStyleSheet("color:#ff8797" if self.listening else "color:#a9bad0")
        key = self.track.currentData()
        base, stems = w.player.src
        draw = self.spec.isChecked() and not self.freeze.isChecked()
        match = self.match.isChecked() and not self.listening
        if not self.spec.isChecked() and self.graph.spectrum is not None:
            self.graph.spectrum = None
            self.graph.update()
        if not playing or not (draw or match) or (key != tone.MIX and key not in stems):
            w.player.eq_tap = None
            self.blocks.clear()
            if not playing or not match:
                self.reset_level()
            return
        w.player.eq_tap = self.blocks if key == tone.MIX else None
        if self.pending_fft:
            return
        sr = w.sr
        if key == tone.MIX:
            # The native analyser tap is sampled at the actual output rate.
            if w.player._control and w.player.stream:
                sr = round(w.player.stream.samplerate)
            chunks = list(self.blocks)
            if not chunks:
                return
        else:
            self.blocks.clear()
            data, offset = stems[key]
            end = clamp(w.player.pos-offset, 0, len(data))
            if not end:
                return
            chunks = [data[max(0, end-8192):end]]
        curve = self.monitor() if self.listening else tone.active(self.view)
        self.pending_fft = True
        task = Job(analyse, key, chunks, sr, curve)
        task.signals.done.connect(self.spectrum_ready)
        task.signals.failed.connect(self.spectrum_failed)
        QThreadPool.globalInstance().start(task)

    def reset_level(self):
        self.w.player.preview_gain = 1.

    @Slot(str)
    def spectrum_failed(self, error):
        self.pending_fft = False
        self.reset_level()
        self.spec.setToolTip(error)

    @Slot(object)
    def spectrum_ready(self, result):
        self.pending_fft = False
        key, curve, f, levels, scale = result
        if not self.timer.isActive() or key != self.track.currentData():
            return
        if self.match.isChecked() and not self.listening and curve == tone.active(self.view):
            player = self.w.player
            player.preview_gain += .2*(scale-player.preview_gain)
        if not self.spec.isChecked() or self.freeze.isChecked():
            return
        graph = self.graph
        previous = graph.spectrum
        graph.spectrum = (f, levels)
        if previous is None or previous[0][-1] != f[-1]:
            graph.update()
        else:
            # The fill below both the old and the new traces is unchanged.
            old = previous[1]
            height = graph.height()-43
            top = int(14+height*clamp(-max(old.max(), levels.max())/90))
            bottom = int(14+height*clamp(-min(old.min(), levels.min())/90))
            graph.update(26, top-2, graph.width()-68, bottom-top+5)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_S, Qt.Key_Space):
            if not event.isAutoRepeat():
                if event.key() == Qt.Key_S:
                    self.s_down = True
                    self.audition(True)
                elif not self.listening:
                    self.play.click()
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_S and not event.isAutoRepeat():
            self.s_down = False
            self.audition(False)
        else:
            super().keyReleaseEvent(event)

    def event(self, event):
        if event.type() == QEvent.WindowDeactivate and getattr(self, "listening", False):
            self.s_down = False
            self.graph.drag = None
            self.audition(False)
        return super().event(event)

    def finish(self, result):
        self.timer.stop()
        self.audition(False)
        if self.take:
            return
        w = self.w
        if w.current is self.song:
            if result == QDialog.Accepted:
                w.player.eq = self.curves()
                w.player.eq_banks = self.banks
                w._sync_channels()
                w._song_changed()
            else:
                w.ab.setChecked(self.started_original)
        w.player.eq_tap = None
        self.blocks.clear()
        self.reset_level()
        w.player.eq_preview = None
        w.eq_b.setChecked(bool(w.player.eq))
