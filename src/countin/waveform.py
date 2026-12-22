import math
import re
from functools import lru_cache
import numpy as np
from PySide6.QtCore import QEvent, QLineF, QPoint, QPointF, QRect, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QLabel, QToolTip, QWidget
from bisect import bisect_left, bisect_right
from dataclasses import replace
from html import escape
from itertools import groupby
from .core import timeline, tone, zones as zn
from .i18n import _
from .theme import AMBER, GRAPHITE_LANE, GREEN, ICE, MINT, ORANGE, accent_color, is_dark, on_accent


def peaks_per_ms(pcm: np.ndarray, sr: int) -> np.ndarray:
    """Peak of every millisecond. Bins start at exact millisecond boundaries: whole-sample bins of sr // 1000
    run short at 44.1 kHz and draw a hit 0.4 s late by the third minute."""
    if sr >= 1000 and zn._native_pcm(pcm):
        return tone.native.peaks_ms(pcm, sr)
    if pcm.shape[1] <= 2:
        m = np.abs(pcm[:, 0])
        if pcm.shape[1] == 2:
            np.maximum(m, np.abs(pcm[:, 1]), out=m)
    else:
        m = np.maximum(pcm.max(axis=1), -pcm.min(axis=1))
    starts = (np.arange(int(len(m) * 1000 // sr)) * sr // 1000).astype(np.int64)
    return np.maximum.reduceat(m, starts) if len(starts) else m[:0]


@lru_cache(maxsize=256)
def section_color(name):
    core = re.sub(r"[\s#._\-]*(?:\d+|[ivx]+)$", "", name.casefold().strip()).strip()
    for keys, colour in [(("intro", "вступ"), "#70c1eb"), (("verse", "куплет"), "#70d1ad"),
                         (("pre-chorus", "prechorus", "предприпев"), "#91a8ff"),
                         (("chorus", "припев"), "#ebb35f"), (("solo", "соло"), "#c39bff"),
                         (("bridge", "бридж"), "#fc8f86"), (("outro", "кода"), "#ec94c4")]:
        if core.startswith(keys):
            return QColor(colour)
    return QColor.fromHsv(sum(map(ord, core)) % 360, 90, 218)


class Overview(QWidget):
    """The whole song with section labels above the draggable waveform overview."""

    markerClicked = Signal(int)
    markerMoved = Signal(int, float)
    MARKER_HEIGHT = 20

    def __init__(self, wave: "Wave", height: int):
        super().__init__()
        self.wave = wave
        wave.overview = self
        self.start = 0.
        self.setFixedHeight(height)
        self.setCursor(Qt.PointingHandCursor)
        self.grab_dt = None
        self._cache = (None, None)
        self.marker_boxes: list[tuple[QRectF, int, str]] = []
        self.pressed_marker = None

    def _span(self) -> tuple[float, float]:
        return self.start, max(self.wave.duration, self.start + 1.0)

    def follow_cursor(self, t):
        scale = self.devicePixelRatioF()
        pixel = round(self.x_of(t) * scale)
        old = getattr(self, "last_pixel", None)
        if old == pixel:
            return
        self.last_pixel = pixel
        if old is None:
            self.update()
            return
        for x in (old, pixel):
            self.update(math.floor(x / scale) - 2, 0, 5, self.height())

    def x_of(self, t: float) -> float:
        lo, hi = self._span()
        return (t - lo) / (hi - lo) * self.width()

    def t_of(self, x):
        lo, hi = self._span()
        return lo + x / max(self.width(), 1) * (hi - lo)

    def _pixmap(self, h: int) -> QPixmap:
        w, env = self.width(), self.wave.env
        color = QColor(ICE) if is_dark(QApplication.instance()) else QColor("#a7bed8")
        dpr = self.devicePixelRatioF()
        key = (w, h, dpr, id(env), self._span(), color.rgb())
        if self._cache[0] == key:
            return self._cache[1]
        pix = QPixmap(int(w * dpr), int(h * dpr))
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.transparent)
        if env is not None and w > 1:
            p = QPainter(pix)
            color.setAlpha(205)
            p.setPen(QPen(color, 1))
            ts = self.t_of(np.arange(w + 1))
            idx = np.maximum.accumulate(np.clip((ts * 1000).astype(int), 0, len(env) - 1))
            peaks = np.maximum.reduceat(env, idx)[:-1]
            peaks[ts[:-1] < 0] = 0
            mid = h / 2
            halves = np.maximum(peaks * (mid - 3), 0.5).tolist()
            p.drawLines([QLineF(x + 0.5, mid - half, x + 0.5, mid + half)
                         for x, half in enumerate(halves)])
            p.end()
        self._cache = (key, pix)
        return pix

    def paintEvent(self, _e):
        wv = self.wave
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        self.marker_boxes.clear()
        top = self.MARKER_HEIGHT if wv.markers else 0
        w, h = self.width(), self.height() - top
        if top:
            self._paint_markers(p)
        p.translate(0, top)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, w, h), min(8, h / 2), min(8, h / 2))
        p.setClipPath(clip)
        dark = is_dark(QApplication.instance())
        p.fillRect(0, 0, w, h, GRAPHITE_LANE if dark else QColor("#172334"))
        for i, z in enumerate(wv.zones):
            a, b = zn.bounds(wv.bars, z)
            xa, xb = self.x_of(a), self.x_of(b)
            c = QColor(GREEN)
            c.setAlpha(230 if i == wv.current_zone else 130)
            p.fillRect(QRectF(xa, 0, max(xb - xa, 2), h), c)
        p.drawPixmap(0, 0, self._pixmap(h))
        if wv.t0 is not None:
            p.fillRect(QRectF(self.x_of(wv.t0) - 1, 0, 2, h), AMBER if dark else ORANGE)
        t = wv.cursor_t if wv.cursor_t is not None else wv.play_t
        if t is not None:
            p.fillRect(QRectF(self.x_of(t) - 0.75, 0, 1.5, h), wv.playhead_color())
        xa, xb = max(self.x_of(wv.v0), 0), min(self.x_of(wv.v1), w)
        veil = QColor("#142133")
        veil.setAlpha(104)
        p.fillRect(QRectF(0, 0, xa, h), veil)
        p.fillRect(QRectF(xb, 0, w - xb, h), veil)
        p.setClipping(False)
        accent = accent_color(QApplication.instance())
        p.setPen(QPen(accent, 2))
        p.setBrush(Qt.NoBrush)
        box = QRectF(xa + 1, 1, max(xb - xa - 2, 6), h - 2)
        p.drawRoundedRect(box, min(6, h / 2), min(6, h / 2))
        for _, at in wv.boundaries():
            p.fillRect(QRectF(min(w-2, max(0., self.x_of(at)-1)), 0, 2, h), AMBER)
        for cut in wv.cuts:
            x = self.x_of(cut.start)
            p.fillRect(QRectF(x, 0, max(1, self.x_of(cut.end)-x), h), QColor(3, 9, 18, 155))
        if h >= 24:  # grips on the window edges
            p.setPen(Qt.NoPen)
            p.setBrush(accent)
            for x in (box.left(), box.right()):
                p.drawRoundedRect(QRectF(x - 2.5, h / 2 - 8, 5, 16), 2.5, 2.5)

    def _paint_markers(self, p: QPainter):
        lo, hi = self._span()
        w = self.width()
        groups = []
        for at, items in groupby(enumerate(self.wave.markers), key=lambda entry: entry[1][0]):
            if lo <= at < hi:
                rows = list(items)
                groups.append(((at - lo) * w / (hi - lo), rows[0][0], " · ".join(name for _, (_, name) in rows)))
        p.fillRect(0, 0, w, self.MARKER_HEIGHT - 2, QColor("#203345" if is_dark(QApplication.instance()) else "#27384f"))
        metrics = p.fontMetrics()
        for j, (left, i, name) in enumerate(groups):
            right = groups[j + 1][0] if j + 1 < len(groups) else w
            box = QRectF(left, 0, right - left, self.MARKER_HEIGHT - 1)
            self.marker_boxes.append((box, i, name))
            colour = section_color(name)
            wash = QColor(colour)
            wash.setAlpha(44)
            p.fillRect(box, wash)
            p.fillRect(QRectF(left, 2, min(2, box.width()), box.height() - 5), colour)
            available = int(box.width()) - 9
            if available >= metrics.horizontalAdvance("…"):
                p.setPen(QColor("#e2eaf5"))
                p.drawText(box.adjusted(5, 0, -4, 0), Qt.AlignVCenter, metrics.elidedText(name, Qt.ElideRight, available))

    def _marker_at(self, point):
        return next(((box, i, name) for box, i, name in self.marker_boxes if box.contains(point)), None)

    def event(self, e):
        if e.type() == QEvent.ToolTip:
            hit = self._marker_at(QPointF(e.pos()))
            if hit is not None:
                box, _, name = hit
                QToolTip.showText(e.globalPos(), f"<p>{escape(name)}</p>", self, box.toAlignedRect())
                return True
        return super().event(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and (hit := self._marker_at(e.position())) is not None:
            self.marker_press_x = e.position().x()
            self.pressed_marker = hit[1]
            return
        t, wv = self.t_of(e.position().x()), self.wave
        if not wv.v0 <= t <= wv.v1:
            half = (wv.v1 - wv.v0) / 2
            wv.show_range(t - half, t + half)
        self.grab_dt = t - wv.v0
        self.press_x = e.position().x()

    def mouseMoveEvent(self, e):
        if self.grab_dt is not None:
            wv = self.wave
            a = self.t_of(e.position().x()) - self.grab_dt
            wv.show_range(a, a + wv.v1 - wv.v0)

    def mouseReleaseEvent(self, e):
        if self.pressed_marker is not None:
            marker, self.pressed_marker = self.pressed_marker, None
            hit = self._marker_at(e.position())
            if abs(e.position().x() - self.marker_press_x) >= 5:
                self.markerMoved.emit(marker, self.t_of(e.position().x()))
            elif hit is not None and hit[1] == marker:
                self.markerClicked.emit(marker)
            return
        self.grab_dt = None
        if abs(e.position().x() - getattr(self, "press_x", -1e9)) < 4:  # a click, not a drag: the playhead goes there
            self.wave.set_playhead(self.t_of(e.position().x()), snap=False)
            self.wave.playheadClicked.emit()


class PlayheadLayer(QWidget):
    """Draw just the moving line and its handle, with the waveform composited underneath."""

    def __init__(self, wave):
        super().__init__(wave)
        self.wave = wave
        self.x = None
        self.bar_rect = QRect()
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)

    def sync(self):
        wave = self.wave
        t = wave.cursor_t if wave.cursor_t is not None else wave.play_t
        x = wave.x_of(t) if t is not None else None
        bar = wave._bar_at(t) if wave.cursor_t is not None else None
        rect = QRect()
        if bar is not None:
            b = wave.bars[bar]
            rect = QRectF(wave.x_of(b.start), 0, wave.x_of(b.end) - wave.x_of(b.start),
                          self.height() - wave.RULER).toAlignedRect()
        if self.bar_rect != rect:
            self.update(self.bar_rect)
            self.bar_rect = rect
            self.update(rect)
        if x == self.x:
            return
        bounds = [QRect(math.floor(at) - 9, 0, 20, self.height()) for at in (self.x, x) if at is not None]
        self.x = x
        for rect in bounds:
            self.update(rect)

    def paintEvent(self, _event):
        x = self.x
        if x is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 12, 12)
        p.setClipPath(clip)
        wh = self.height() - self.wave.RULER
        if not self.bar_rect.isEmpty():
            p.fillRect(self.bar_rect, QColor(150, 204, 255, 22))
        color = self.wave.playhead_color()
        p.setPen(QPen(color, 1.8))
        p.drawLine(QPointF(x, 0), QPointF(x, wh))
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPolygon(QPolygonF([QPointF(x, wh - 1), QPointF(x + 7, wh + 6), QPointF(x + 7, wh + 17),
                                 QPointF(x - 7, wh + 17), QPointF(x - 7, wh + 6)]))


class Wave(QWidget):
    """Waveform with beat lines, count-in clicks, pauses, a time ruler, a draggable first-downbeat marker and
    the play position.

    Each pause carries a header with its number, meter and tempo; clicking it edits the pause and its cross
    removes it. Right-click opens actions for the selection, pause or bar under the pointer.
    """

    t0Changed = Signal(float)
    zonesEdited = Signal(object)
    zoneClicked = Signal(int)
    spanSelected = Signal(bool)  # whether to open the actions menu after selection
    fadeChanged = Signal(object)
    seamRequested = Signal(float, QPoint)
    loopResized = Signal(object)
    waveMenu = Signal(float, QPoint)
    phaseDragged = Signal(float, float)
    markerMenu = Signal(int)  # a right-click on section marker i
    playFrom = Signal(float)
    playheadClicked = Signal()  # the user put the playhead somewhere by a click  # double-click: play from here
    navChanged = Signal()  # the play position or the current pause changed
    RULER = 20
    RANGE_EDGE = 11
    LOOP_LANE = 18

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(135)
        self.setMouseTracking(True)
        self.setToolTip(_("Option / Alt: потяните сетку, край или середину паузы для свободного сдвига."))
        self.env = None  # peak per millisecond
        self.duration = 0.0
        self.v0, self.v1 = 0.0, 10.0
        self.beats, self.downs, self.clicks = [], [], []
        self.t0 = None
        self.bars, self.zones, self.fill = [], [], True
        self.fill_bars = None
        self.sel: tuple[float, float] | None = None
        self.selection_mode = False
        self.edits: tuple[timeline.Edit, ...] = ()
        self.cuts = self.fades = ()
        self.fold = self.pending = self.fade_preview = None
        self.loop: tuple[float, float, bool] | None = None  # loop start, end and whether it plays round
        self.loop_preview: tuple[float, float] | None = None
        self.markers: list[tuple[float, str]] = []  # (song time, name) of the sections
        self.marker_boxes: list[tuple[QRectF, int]] = []  # hit boxes of the marker labels on the ruler
        self.peak, self.ref_db, self.threshold_db = 1.0, None, None  # for the pause threshold band
        self.threshold_full = False  # band over the whole track while the slider moves
        self.labels: list[tuple[QRectF, int]] = []
        self.overlay: QWidget | None = None  # progress card shown over the dimmed waveform during a job
        self.cursor_t = None
        self.drag = None
        self.selection_pointer = None
        self.selection_scroll = QTimer(self, interval=16, timeout=self._scroll_selection)
        self._cache = (None, None)
        self._grid: tuple = (None, None)  # beat lines and clicks layer, see _grid_pixmap
        self._ordered_clicks_source = None
        self._ordered_clicks = []
        self._click_times = []

        self.overview: QWidget | None = None  # mini-map of the whole song, repainted with the waveform
        self.busy: QWidget | None = None  # centred progress card
        self.pill: QWidget | None = None  # the same progress folded into a capsule at the bottom
        self.tips: QWidget | None = None  # tips card at the bottom left while the app is busy
        self.tips_on = False
        self.tip_lines: list[QLabel] = []  # the centred cards' own tip lines, used when the card has no room
        self.play_t: float | None = None  # where playback starts; None means from the count-in
        self.current_zone: int | None = None
        self.hover_edge = None  # (pause index, side) under the pointer
        self.hover_close: int | None = None
        self.closes: list[tuple[QRectF, int]] = []  # remove buttons in pause headers
        self.press_x = 0.0
        self.lane = None
        self._scene = None
        self.spectrum = None
        self.playhead_layer = PlayheadLayer(self)

    def update(self, *args):
        # QWidget can also repaint when the transparent child moves. Only explicit scene
        # changes invalidate newly composed geometry, labels and their hit boxes.
        self._scene = None
        if hasattr(self, "edit_lane"):
            self.edit_lane.sync()
        self._place_loop_badge()
        self.playhead_layer.sync()
        self.place_selection_bar()
        if self.overview is not None:
            self.overview.update()
        super().update(*args)

    def changeEvent(self, event):
        if event.type() in (QEvent.PaletteChange, QEvent.FontChange, QEvent.StyleChange):
            self._scene = None
        super().changeEvent(event)

    def playhead_color(self) -> QColor:
        return QColor("#f0f5ff" if is_dark(QApplication.instance()) else "#ffbe62")

    def set_audio(self, pcm: np.ndarray, sr: int):
        self.set_env(peaks_per_ms(pcm, sr), len(pcm) / sr)

    def set_env(self, env: np.ndarray, duration: float):
        """The waveform from peaks made off the UI thread (peaks_per_ms)."""
        self.peak = max(float(env.max()), 1e-9) if len(env) else 1e-9
        self.env = np.empty(len(env) + 1, dtype=np.float32)
        np.divide(env, self.peak, out=self.env[:-1])
        self.env[-1] = 0  # a sentinel provides a right edge for reduceat
        self.duration = duration
        self._cache = (None, None)
        self.update()

    def show_range(self, a: float, b: float):
        """Shows song time a..b, kept within the song: 5 s before it, or as far as the count-in reaches, and 5 s
        after the end."""
        lo = min(-5.0, self.first_click() - 1.0)
        hi = max(self.duration, 0.0) + 5.0
        span = min(b - a, hi - lo)
        a = min(max(a, lo), hi - span)
        if self.fold and self._display(a + span) <= self._display(a):
            center = self._display(a)
            a, b = self._source(center - span / 2), self._source(center + span / 2)
            span = b - a
        if (a, a + span) == (self.v0, self.v1):
            return
        self.v0, self.v1 = a, a + span
        if self.lane is not None:
            self.lane.update()
        if hasattr(self, 'chords'):
            self.chords.update()
        self.update()

    def first_click(self) -> float:
        if self.clicks is not self._ordered_clicks_source:
            self._ordered_clicks_source = self.clicks
            self._ordered_clicks = sorted(self.clicks, key=lambda click: click.time)
            self._click_times = [click.time for click in self._ordered_clicks]
        return self._click_times[0] if self._click_times else 0.0

    def _place_overlay(self):
        """The job progress fills the waveform; the busy card sits in its centre, the capsule at the bottom and
        the tips card at the bottom left, or under the pause headers when the capsule leaves it no room."""
        if self.overlay is not None:
            self.overlay.setGeometry(self.rect())
            for label in self.overlay.findChildren(QLabel, "progWhy"):
                label.setVisible(self.height() >= 340)  # a low waveform has no room for the explanation
        wh = self.height() - self.RULER
        if self.busy is not None:
            self.busy.adjustSize()
            self.busy.move((self.width() - self.busy.width()) // 2, max((wh - self.busy.height()) // 2, 4))
            self.busy.raise_()
        if self.pill is not None:
            self.pill.adjustSize()
            self.pill.move((self.width() - self.pill.width()) // 2, max(0, wh - self.pill.height() - 10))
            self.pill.raise_()
        if self.tips is not None:
            # The tips card takes the room left of the centred card or of the capsule. Next to the capsule a
            # narrow waveform moves it under the pause headers; next to a centred card it gives way to that
            # card's own tip line.
            centred = self.busy.isVisible() or self.overlay.isVisible()
            room = ((self.width() - self.busy.width()) // 2 if centred else self.pill.x()) - 30
            beside = room >= 240
            width = min(room if beside else self.width() - 28, 380)
            # Measure the current wrapped text at the actual width. adjustSize()
            # can reuse the height of a shorter tip or assume a wider card.
            card = self.tips
            height = card.fit_height(max(width, 1), wh)
            y = max(2, wh - height - 10) if beside else 30
            bottom = wh if beside else self.pill.y() - 6
            fits = width >= 240 and (beside or not centred) and y + height <= bottom
            if fits:
                card.setGeometry(14, y, width, height)
            card.setVisible(self.tips_on and fits)
            if self.pill.isVisible():
                hint = _("Показать ход обработки")
                if self.tips_on and not fits:
                    hint += "\n" + card.text.text()
                self.pill.setToolTip(hint)
            card.raise_()
            for label in self.tip_lines:
                label.setVisible(not fits)

    def place_selection_bar(self):
        bar = getattr(self, "selection_bar", None)
        if bar is None:
            return
        if (not self.sel or self.v1 <= self.v0 or self.sel[1] < self.v0 or self.sel[0] > self.v1
                or self.fade_preview or (self.fold and self.x_of(self.sel[1]) == self.x_of(self.sel[0]))):
            bar.hide()
            return
        if bar.isHidden():
            bar.adjustSize()
        # Compact layouts can fit the actions even when there is no spare ruler margin.
        if self.width() < bar.width()+12 or self.height() < bar.height()+4:
            bar.hide()
            return
        middle = (max(0., self.x_of(self.sel[0])) + min(self.width(), self.x_of(self.sel[1]))) / 2
        top = min(31, max(2, (self.height()-bar.height()-self.RULER)//3))
        left = max(6, min(self.width()-bar.width()-6, int(middle-bar.width()/2)))
        # Keep the selected corners and the splice reachable at low panel heights.
        top = min(max(24, top), max(2, self.height() - bar.height() - 2))
        if self.fold and any(left - 14 < self.x_of(c.start) < left + bar.width() + 14 for c in self.cuts):
            top = min(top, int((self.height()-self.RULER)*.68) - 12 - bar.height())
            if top < 22:
                # On a very short wave, put actions beside the join instead.
                x = int(self.x_of(min(self.cuts, key=lambda c: abs(self.x_of(c.start) - middle)).start))
                top = min(22, max(2, self.height() - bar.height() - 2))
                if x + 16 + bar.width() <= self.width():
                    left = x + 16
                elif x - 16 >= bar.width():
                    left = x - 16
                else:
                    bar.hide()
                    return
        bar.move(left, top)
        if bar.isHidden():
            bar.show()
            bar.raise_()

    def _place_loop_badge(self):
        badge = getattr(self, "loop_badge", None)
        if badge is None:
            return
        if not self.loop or (self.overlay is not None and not self.overlay.isHidden()):
            badge.hide()
            return
        start, end = self.loop_preview or self.loop[:2]
        left, right = max(0, self.x_of(start)), min(self.width(), self.x_of(end))
        if right <= left:
            badge.hide()
            return
        # Leave the lower handles draggable even for a loop narrower than the badge.
        x = round((left + right - badge.width()) / 2)
        bottom = self.height() - self.RULER - self.LOOP_LANE
        badge.move(max(0, min(self.width() - badge.width(), x)), max(0, bottom - badge.height()))
        badge.setChecked(self.loop[2])
        badge.show()

    def resizeEvent(self, e):
        self.playhead_layer.setGeometry(self.rect())
        self._place_loop_badge()
        self.place_selection_bar()
        self.playhead_layer.sync()
        self._place_overlay()
        super().resizeEvent(e)

    def set_edits(self, edits, fades, hidden):
        self.fades = fades
        cuts = timeline.cuts(edits)
        changed = cuts != self.cuts or bool(hidden and cuts) != bool(self.fold)
        self.edits, self.cuts = edits, cuts
        if changed or (self.fold and self.fold.duration != self.duration):
            self.fold = timeline.Timeline(self.duration, 1., cuts) if hidden and cuts else None
            self.show_range(self.v0, self.v1)
            for lane in (self.lane, getattr(self, "chords", None)):
                if lane is not None:
                    lane.update()

    def _hidden(self, t):
        return self.fold and any(c.start <= t < c.end for c in self.cuts)

    def _display(self, t):
        return self.fold.output_at(t) if self.fold else t

    def _source(self, t):
        return self.fold.source_at(t) if self.fold else t

    def _display_span(self):
        return max(1e-9, self._display(self.v1) - self._display(self.v0))

    def x_of(self, t: float) -> float:
        return (self._display(t) - self._display(self.v0)) / self._display_span() * self.width()

    def t_of(self, x: float) -> float:
        return self._source(self._display(self.v0) + x / max(self.width(), 1) * self._display_span())

    def _wave_pixmap(self) -> QPixmap:
        """Waveform layer, redrawn only when the view or size changes; playback repaints stay cheap."""
        dpr = self.devicePixelRatioF()
        w, h = self.width(), self.height() - self.RULER
        color = ICE if is_dark(QApplication.instance()) else QColor("#91c4d5")
        key = (w, h, dpr, self.v0, self.v1, self.fold, id(self.env), color.rgb(), id(self.spectrum))
        if self._cache[0] == key:
            return self._cache[1]
        W, H = max(int(w * dpr), 1), max(int(h * dpr), 1)
        if self.env is not None and w > 1:
            # One peak per device pixel column, painted straight into the image: building a polygon point by
            # point in Python took 70 ms per zoom step on a six-minute song, this takes a few.
            ts = self._display(self.v0) + np.arange(W + 1) / W * self._display_span()
            if self.fold:
                for cut in self.cuts:
                    ts[np.searchsorted(ts, cut.start):] += cut.end - cut.start
            env = self.env
            idx = np.clip((ts * 1000).astype(int), 0, len(env) - 1)
            idx = np.maximum.accumulate(idx)
            peaks = np.maximum.reduceat(env, idx)[:-1]
            peaks[(ts[:-1] < 0) | (ts[:-1] > self.duration)] = 0
            if self.fold:
                for cut in self.cuts:
                    col = np.searchsorted(ts, cut.start) - 1
                    if 0 <= col < W:
                        peaks[col] = env[idx[col]]
            mid = H / 2
            half = np.maximum(peaks * mid * 0.92, 0.5)
            half[peaks == 0] = 0
            rgba = np.array([color.red(), color.green(), color.blue(), 236], np.uint8).view(np.uint32)
            if self.spectrum is not None and len(self.spectrum):
                bins = np.clip((ts[:-1] * 25).astype(int), 0, len(self.spectrum) - 1)
                colors = np.empty((W, 4), np.uint8)
                colors[:, :3], colors[:, 3] = self.spectrum[bins], 236
                rgba = colors.view(np.uint32).reshape(W)
            if tone.native is not None:
                pixels = tone.native.wave_pixels(np.ascontiguousarray(half, dtype=np.float32), rgba, H)
            else:
                pixels = np.zeros((H, W), np.uint32)
                rows = np.abs(np.arange(H) + 0.5 - mid)[:, None]
                np.copyto(pixels, rgba, where=rows <= half[None, :])
        else:
            pixels = np.zeros((H, W), np.uint32)
        q = QImage(pixels.data, W, H, 4 * W, QImage.Format_RGBA8888)
        pix = QPixmap.fromImage(q)
        pix.setDevicePixelRatio(dpr)
        self._cache = (key, pix)
        return pix

    def _grid_pixmap(self, accent: QColor) -> QPixmap:
        """Beat lines and clicks, cached like the waveform: playback repaints only draw this pixmap and the
        playhead, which keeps the interpreter free for the audio callback."""
        dpr = self.devicePixelRatioF()
        w, wh = self.width(), self.height() - self.RULER
        key = (w, wh, dpr, self.v0, self.v1, self.fold, id(self.beats), id(self.downs), id(self.clicks), len(self.clicks),
               self.t0, accent.rgb(), is_dark(QApplication.instance()))
        if self._grid[0] == key:
            return self._grid[1]
        pix = QPixmap(max(int(w * dpr), 1), max(int(wh * dpr), 1))
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.transparent)
        p = QPainter(pix)

        # Only what is on screen, and no beat lines closer than 4 px: a whole song would be a grey wall
        px_per_s = w / max(self.v1 - self.v0, 1e-6)
        dense = len(self.beats) > 1 and (self.duration / len(self.beats)) * px_per_s < 4
        p.setPen(QPen(QColor(127, 127, 127, 70), 1))
        p.drawLines([QLineF(self.x_of(t), 0, self.x_of(t), wh) for t in ([] if dense else self._visible(self.beats))])
        p.setPen(QPen(QColor(127, 127, 127, 160), 1, Qt.DashLine if not dense else Qt.SolidLine))
        p.drawLines([QLineF(self.x_of(t), 0, self.x_of(t), wh) for t in self._visible(self.downs)])

        self.first_click()
        start = bisect_left(self._click_times, self.v0 - 1)
        end = bisect_right(self._click_times, self.v1 + 1)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        song_colour = MINT if is_dark(QApplication.instance()) else GREEN
        p.setBrush(accent)
        in_song = False
        last_x = None
        for c in self._ordered_clicks[start:end]:
            if self._hidden(c.time):
                continue
            x = self.x_of(c.time)
            if last_x is not None and x - last_x < 5 and not c.accent:  # zoomed out: bar starts only
                continue
            last_x = x
            inside = self.t0 is not None and c.time >= self.t0 - 0.05
            hgt = wh * (0.42 if c.accent else 0.28) * min(c.gain, 1.6)
            if inside and not in_song:
                p.setBrush(song_colour)
                in_song = True
            p.drawRoundedRect(QRectF(x - 2, 28, 4, hgt), 2, 2)
        p.end()
        self._grid = (key, pix)
        return pix

    def _visible(self, times) -> list[float]:
        visible = times[bisect_left(times, self.v0):bisect_right(times, self.v1)]
        return [t for t in visible if not self._hidden(t)] if self.fold else visible

    def _ruler_step(self) -> float:
        per_px = (self.v1 - self.v0) / max(self.width(), 1)
        return next((s for s in (0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60) if s / per_px >= 70), 120)

    def paintEvent(self, _event):
        w, h, dpr = self.width(), self.height(), self.devicePixelRatioF()
        key = w, h, dpr
        if self._scene is None or self._scene[0] != key:
            scene = QPixmap(math.ceil(w * dpr), math.ceil(h * dpr))
            scene.setDevicePixelRatio(dpr)
            scene.fill(Qt.transparent)
            painter = QPainter(scene)
            painter.setFont(self.font())
            self._paint_scene(painter, w, h)
            painter.end()
            self._scene = key, scene
        p = QPainter(self)
        p.drawPixmap(0, 0, self._scene[1])

    def _paint_scene(self, p, w, h):
        p.setRenderHint(QPainter.Antialiasing)
        wh = h - self.RULER
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, w, h), 12, 12)
        p.setClipPath(clip)
        dark = is_dark(QApplication.instance())
        p.fillRect(0, 0, w, h, GRAPHITE_LANE if dark else QColor("#172334"))

        accent = accent_color(QApplication.instance())
        if self.clicks and self.t0 is not None:
            zone = QColor(accent)
            zone.setAlpha(28)
            x0 = self.x_of(self.first_click())
            p.fillRect(QRectF(x0, 0, self.x_of(self.t0) - x0, wh), zone)
        if self.v0 < 0:
            p.fillRect(QRectF(0, 0, self.x_of(0), wh), QColor(127, 127, 127, 30))
        fill = QColor(GREEN)
        fill.setAlpha(46 if self.fill else 18)
        edge = QColor(GREEN)
        edge.setAlpha(200 if self.fill else 80)
        for i, z in enumerate(self.zones):
            a, b = zn.bounds(self.bars, z)
            if b < self.v0 or a > self.v1:
                continue
            xa, xb = self.x_of(a), self.x_of(b)
            fill.setAlpha((78 if i == self.current_zone else 34) if self.fill else 18)
            p.fillRect(QRectF(xa, 0, xb - xa, wh), fill)
            p.setPen(QPen(edge, 3 if i == self.current_zone else 2))
            p.drawLine(QPointF(xa, 0), QPointF(xa, wh))
            p.drawLine(QPointF(xb, 0), QPointF(xb, wh))

        p.drawPixmap(0, 0, self._wave_pixmap())
        p.drawPixmap(0, 0, self._grid_pixmap(accent))

        if self.t0 is not None:
            x = self.x_of(self.t0)
            marker = AMBER if dark else ORANGE
            p.setPen(QPen(marker, 2))
            p.drawLine(QPointF(x, 0), QPointF(x, wh))
            p.setPen(Qt.NoPen)
            p.setBrush(marker)
            p.drawEllipse(QPointF(x, 12), 9, 9)
            p.setPen(QColor("#18181b") if dark else Qt.white)
            f = p.font()
            f.setBold(True)
            p.setFont(f)
            p.drawText(QRectF(x - 9, 3, 18, 18), Qt.AlignCenter, "1")
        if self.loop:
            la, lb, on = self.loop
            if self.loop_preview is not None:
                la, lb = self.loop_preview
            xa, xb = self.x_of(la), self.x_of(lb)
            band = QColor(accent)
            band.setAlpha(40 if on else 16)
            p.fillRect(QRectF(xa, 0, xb - xa, wh), band)
            band.setAlpha(230 if on else 110)
            p.setPen(Qt.NoPen)
            p.setBrush(band)
            p.drawRect(QRectF(xa, wh - 4, xb - xa, 4))
        for edit in self.edits:
            if self.fold and edit.speed is None:
                continue
            xa, xb = self.x_of(edit.start), self.x_of(edit.end)
            if edit.speed is None:
                p.fillRect(QRectF(xa, 0, xb - xa, wh), QColor(80, 80, 80, 155))
                p.setPen(QPen(QColor(210, 110, 95, 220), 2, Qt.DashLine))
                p.drawLine(QPointF(xa, wh / 2), QPointF(xb, wh / 2))
            else:
                p.fillRect(QRectF(xa, 0, xb - xa, wh), QColor(80, 145, 195, 55))
                p.setPen(QColor("#eaf3ff"))
                p.drawText(QRectF(xa + 4, wh - 26, max(xb - xa - 8, 0), 20), Qt.AlignLeft,
                           f"{round(edit.speed * 100)}%")
        if self.sel:
            a, b = self.sel
            xa, xb = self.x_of(a), self.x_of(b)
            sel = QColor(accent)
            sel.setAlpha(72)
            p.fillRect(QRectF(xa, 0, xb - xa, wh), sel)
            p.setPen(QPen(accent, 2))
            for x in (xa, xb):
                p.drawLine(QPointF(x, 0), QPointF(x, wh))

        # Pause threshold as an orange band from the top and bottom: bars whose level stays inside the gap
        # between them become pauses (RMS shown as a sine peak). While the slider moves, the band covers the
        # whole track; otherwise only a strip at the right edge shows it.
        if self.fill and self.ref_db is not None and self.threshold_db is not None and self.env is not None:
            a = min(10 ** ((self.ref_db + self.threshold_db) / 20) * 1.414 / self.peak, 1.0)
            mid = wh / 2
            gap = a * mid * 0.92
            band = QColor(ORANGE)
            band.setAlpha(38 if self.threshold_full else 150)
            x0, bw = (0, w) if self.threshold_full else (w - 12, 8)
            p.setPen(Qt.NoPen)
            p.setBrush(band)
            p.drawRoundedRect(QRectF(x0, 4, bw, max(mid - gap - 4, 0)), 3, 3)
            p.drawRoundedRect(QRectF(x0, mid + gap, bw, max(mid - gap - 4, 0)), 3, 3)

        self._paint_pauses(p, w, wh)
        self._paint_edits(p, wh)
        if self.sel and self.x_of(self.sel[0]) != self.x_of(self.sel[1]):
            self._paint_range_grips(p, self.sel, wh / 2, 28, accent)
        if self.loop:
            self._paint_range_grips(p, (la, lb), wh - self.LOOP_LANE / 2, 14, band)
        if self.overlay is not None and self.overlay.isVisible():
            veil = QColor(self.palette().window().color())
            veil.setAlpha(225)
            p.fillRect(QRectF(0, 0, w, h), veil)

        # Ruler.
        p.setPen(QPen(QColor(127, 127, 127, 60), 1))
        p.drawLine(QPointF(0, wh), QPointF(w, wh))
        f = QFont(self.font())
        f.setBold(False)
        f.setPointSizeF(f.pointSizeF() * 0.85)
        p.setFont(f)
        p.setPen(QPen(QColor("#b5c5d9"), 1))
        if self.bars:
            # Bar numbers, as tabs and scores count them; every k-th bar when they would crowd
            px = (self.bars[min(1, len(self.bars) - 1)].end - self.bars[0].start) * w / max(self.v1 - self.v0, 1e-6)
            k = next((k for k in (1, 2, 4, 8, 16, 32, 64) if px * k >= 36), 128)
            # Short bars at tempo changes can still collide at the current zoom.
            next_label_x = 0
            for i, b in enumerate(self.bars):
                if i % k or not self.v0 <= b.start <= self.v1 or self._hidden(b.start):
                    continue
                x = self.x_of(b.start)
                p.drawLine(QPointF(x, wh), QPointF(x, wh + 4))
                if x >= next_label_x:
                    label = str(i + 1)
                    p.drawText(QRectF(x + 3, wh + 2, 60, self.RULER - 2), Qt.AlignLeft | Qt.AlignVCenter, label)
                    next_label_x = x + p.fontMetrics().horizontalAdvance(label) + 8
        else:
            step = self._ruler_step()
            t = np.ceil(self.v0 / step) * step
            while t <= self.v1:
                if self._hidden(t):
                    t += step
                    continue
                x = self.x_of(t)
                p.drawLine(QPointF(x, wh), QPointF(x, wh + 4))
                p.drawText(QRectF(x + 3, wh + 2, 80, self.RULER - 2), Qt.AlignLeft | Qt.AlignVCenter,
                           f"{t:.2f}".rstrip("0").rstrip(".") + _(" с"))
                t += step
        self._paint_markers(p, w, wh)

    def _paint_markers(self, p: QPainter, w: float, wh: float):
        """Section markers: a faint line over the waveform and the name on the ruler; right-click edits."""
        self.marker_boxes = []
        accent = accent_color(QApplication.instance())
        fm = p.fontMetrics()
        for i, (t, name) in enumerate(self.markers):
            if self._hidden(t):
                continue
            x = self.x_of(t)
            if not -200 <= x <= w:
                continue
            line = QColor(accent)
            line.setAlpha(110)
            p.setPen(QPen(line, 1, Qt.DashLine))
            p.drawLine(QPointF(x, 22), QPointF(x, wh))
            text = f"{i + 1} {name}" if i < 9 else name
            box = QRectF(x, wh + 2, fm.horizontalAdvance(text) + 12, self.RULER - 4)
            p.setPen(Qt.NoPen)
            p.setBrush(accent)
            p.drawRoundedRect(box, 6, 6)
            p.setPen(on_accent(QApplication.instance()))
            p.drawText(box, Qt.AlignCenter, text)
            self.marker_boxes.append((box, i))

    def _paint_pauses(self, p: QPainter, w: float, wh: float):
        """Pause headers (number, meter, tempo; a click opens the editor) and the handles on pause edges."""
        self.labels, self.closes = [], []
        f = QFont(self.font())
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() * 0.85)
        p.setFont(f)
        white = QColor(255, 255, 255)
        for i, z in enumerate(self.zones):
            a, b = zn.bounds(self.bars, z)
            xa, xb = self.x_of(a), self.x_of(b)
            left, right = max(xa, 0.0), min(xb, w)
            if left >= right:
                continue
            bpm, n = zn.describe(self.bars, z)[2:]
            cur = i == self.current_zone
            head = QRectF(xa, 0, xb - xa, 22)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(36, 138, 61, 245 if cur else 150))
            p.drawRect(head)
            meter = f"{n}/4" if z.beats else self.bars[z.first].meter or f"{n}/4"
            text = _("Пауза {n}", n=i + 1) + f" · {meter} · {bpm:.0f} BPM" + (" ✎" if z.kept else "")
            if (z.count_in if self.fill_bars is None else self.fill and self.fill_bars):
                text += " · " + _("Отсчёт")
            close_width = min(22.0, right - left)
            close = QRectF(right - close_width, 0, close_width, head.height())
            room = QRectF(left + 9, 0, max(0.0, close.left() - left - 12), head.height())
            p.setPen(white)
            p.drawText(room, Qt.AlignVCenter | Qt.AlignLeft,
                       p.fontMetrics().elidedText(text, Qt.ElideRight, int(room.width())))
            self.labels.append((QRectF(left, 0, close.left() - left, head.height()), i))
            self.closes.append((close, i))
            center, arm = close.center(), min(3.5, close_width / 4)
            p.setPen(QPen(QColor(255, 255, 255, 255 if i == self.hover_close else 190),
                          1.5, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(center + QPointF(-arm, -arm), center + QPointF(arm, arm))
            p.drawLine(center + QPointF(arm, -arm), center + QPointF(-arm, arm))
            for side, x in (("start", xa), ("end", xb)):
                self._paint_handle(p, x, wh, side, self.hover_edge == (i, side))

    def _paint_handle(self, p: QPainter, x: float, wh: float, side: str, hot: bool):
        """Grip in the middle of a pause edge; under the pointer it grows and says what dragging does."""
        white = QColor(255, 255, 255)
        hw, hh = (7, 27) if hot else (5, 18)
        p.setPen(QPen(white, 1.5))
        p.setBrush(GREEN if hot else QColor(36, 138, 61))
        p.drawRoundedRect(QRectF(x - hw, wh / 2 - hh, 2 * hw, 2 * hh), hw, hw)
        p.setPen(QPen(white, 1.2, Qt.SolidLine, Qt.RoundCap))
        for dx in (-1.6, 1.6):
            p.drawLine(QPointF(x + dx, wh / 2 - hh * 0.4), QPointF(x + dx, wh / 2 + hh * 0.4))
        if hot:
            text = "⇤ ⇥  " + _("тяните по тактам")
            tw = p.fontMetrics().horizontalAdvance(text) + 16
            box = QRectF(x + 14 if side == "start" else x - 14 - tw, wh / 2 - 11, tw, 22)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(30, 30, 32, 225))
            p.drawRoundedRect(box, 6, 6)
            p.setPen(white)
            p.drawText(box, Qt.AlignCenter, text)

    def _paint_range_grips(self, p: QPainter, span, center: float, height: int, color: QColor):
        ink = QColor(on_accent(QApplication.instance()))
        fill = QColor(color)
        fill.setAlpha(255)
        for at in span:
            x = self.x_of(at)
            if not -6 < x < self.width() + 6:
                continue
            p.setBrush(fill)
            p.setPen(QPen(ink, 1))
            p.drawRoundedRect(QRectF(x - 6, center - height / 2, 12, height), 4, 4)
            for dx in (-1.6, 1.6):
                p.drawLine(QPointF(x + dx, center - height / 5), QPointF(x + dx, center + height / 5))

    def boundaries(self):
        if self.sel:
            return enumerate(self.sel)
        return (self.pending,) if self.pending else ()

    def mark_boundary(self, side, at):
        at = min(self.duration, max(0., at))
        points = dict(self.boundaries())
        other = points.get(1 - side)
        if other is not None and abs(at - other) >= .001:
            self.sel = tuple(sorted((at, other)))
            self.pending = None
        else:
            self.sel = None
            self.pending = side, at
        self.spanSelected.emit(False)
        self.update()

    def _handles(self):
        handles = {}
        if self.sel:
            a, b = self.sel
            for edge, incoming in ((a, True), (b, False)):
                if not any(c.start <= edge < c.end if incoming else c.start < edge <= c.end for c in self.cuts):
                    handles[edge, incoming] = timeline.Fade(edge, 0., incoming)
        for cut in self.cuts:
            if cut.start > 0:
                handles[cut.start, False] = timeline.Fade(cut.start, 0., False, True)
            if cut.end < self.duration:
                handles[cut.end, True] = timeline.Fade(cut.end, 0., True, True)
        for f in self.fades:
            handles[f.edge, f.incoming] = f
        if f := self.fade_preview:
            handles[f.edge, f.incoming] = f
        for f in handles.values():
            if self.fold and any(c.start < f.tip < c.end or c.start < f.edge < c.end for c in self.cuts):
                continue
            x, tip = self.x_of(f.edge), self.x_of(f.tip)
            yield f, x, tip, (max(tip, x + 9) if f.incoming else min(tip, x - 9))

    def _fade_hit(self, pos):
        if pos.y() <= 22:
            return min((f for f, _, _, x in self._handles() if abs(pos.x() - x) <= 8),
                       key=lambda f: abs(self.x_of(f.tip) - pos.x()), default=None)
        return None

    def _seam_hit(self, pos):
        if self.fold and abs(pos.y() - max(32, (self.height() - self.RULER) * .68)) <= 11:
            return next((c for c in self.cuts if abs(self.x_of(c.start) - pos.x()) <= 12), None)
        return None

    def _drag_fade(self, f, x):
        distance = (x - self.x_of(f.edge)) * (1 if f.incoming else -1)
        bound = self.duration if f.incoming else 0.
        if self.sel and not f.seam and f.edge == self.sel[int(not f.incoming)]:
            bound = self.sel[int(f.incoming)]
        if f.incoming:
            bound = min((c.start for c in self.cuts if f.edge < c.start < bound), default=bound)
        else:
            bound = max((c.end for c in self.cuts if bound < c.end < f.edge), default=bound)
        length = min(abs(bound - f.edge), distance * self._display_span() / max(1, self.width()))
        return replace(f, length=length if distance > 3 else 0.)

    def _paint_edits(self, p, h):
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        font = p.font()
        font.setBold(True)
        font.setPixelSize(12)
        p.setFont(font)
        ink = QColor("#102133")

        def badge(x, y, label, width):
            box = QRectF(min(max(x - width/2, 0), self.width() - width), y-9, width, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(AMBER)
            p.drawRoundedRect(box, 5, 5)
            p.setPen(ink)
            p.drawText(box, Qt.AlignCenter, label)

        for side, at in self.boundaries():
            if self.sel and self.fold and self.x_of(self.sel[0]) == self.x_of(self.sel[1]):
                continue
            x = self.x_of(at)
            if 0 <= x <= self.width():
                p.fillRect(QRectF(x - 1, 0, 2, h), AMBER)
                badge(x, max(29., h * .24), "IO"[side], 16)
        if self.fold:
            for c in self.cuts:
                x = self.x_of(c.start)
                if 0 <= x <= self.width():
                    p.setPen(QPen(AMBER, 1.5, Qt.DashLine))
                    p.drawLine(QPointF(x, 0), QPointF(x, h))
                    badge(x, max(32, h * .68), "✂", 24)
        for f, x, tip, knob in self._handles():
            if f.length:
                path = QPainterPath(QPointF(x, h/2))
                path.cubicTo(x+(tip-x)/3, h/2, tip-(tip-x)/3, 11, tip, 11)
                p.setPen(QPen(AMBER, 2))
                p.setBrush(Qt.NoBrush)
                p.drawPath(path)
                path.lineTo(tip, 0)
                path.lineTo(x, 0)
                p.fillPath(path, QColor(250, 180, 70, 38))
            p.setBrush(AMBER)
            p.setPen(QPen(ink, 1.5))
            p.drawEllipse(QPointF(knob, 11), 5.5, 5.5)
            if f == self.fade_preview:
                badge(knob + 45 if knob + 86 < self.width() else knob - 45, 11, f"{f.length:.3f}" + _(" с"), 74)
        p.restore()

    def _range_handle(self, pos: QPointF):
        bottom = self.height() - self.RULER
        if not 22 <= pos.y() < bottom:
            return None
        # The bottom lane belongs to the loop even when its ends coincide with the selection.
        kind = "loop-bounds" if self.loop and pos.y() >= bottom - self.LOOP_LANE else "select"
        span = self.loop[:2] if kind == "loop-bounds" else self.sel
        if not span:
            return None
        side = min((0, 1), key=lambda i: abs(self.x_of(span[i]) - pos.x()))
        if abs(self.x_of(span[side]) - pos.x()) <= self.RANGE_EDGE:
            return kind, side, span
        return None

    def _near_marker(self, x: float) -> bool:
        return self.t0 is not None and abs(x - self.x_of(self.t0)) < 10

    def _bar_at(self, t: float) -> int | None:
        i = bisect_right(self.bars, t, key=lambda bar: bar.start) - 1
        return i if i >= 0 and t < self.bars[i].end else None

    def _near_edge(self, x: float):
        """Index and side of the closest pause edge within 9 pixels."""
        best = min(((abs(x - px), (x <= px) != (side == "end"), i, side)
                    for i, z in enumerate(self.zones)
                    for side, at in zip(("start", "end"), zn.bounds(self.bars, z))
                    for px in (self.x_of(at),)), default=None)
        return best[2:] if best and best[0] < 9 else None

    def _snap_beat(self, at: float, lo: float, hi: float, fallback: float) -> float:
        return min((b for b in (*self.beats, 0.0, self.duration) if lo <= b <= hi and not self._hidden(b)),
                   key=lambda b: abs(b - at), default=fallback)

    def _selection_range(self, x: float, free: bool) -> tuple[float, float]:
        _, _, side, previous, origin, _ = self.drag
        b = float(np.clip(self.t_of(max(0., min(x, self.width()))), 0., self.duration))
        if side is not None:
            a = previous[1 - side]
            lo, hi = (0., a - .001) if side == 0 else (a + .001, self.duration)
            if lo > hi:
                return previous
            b = min(max(b, lo), hi)
            if self.beats and not free:
                b = self._snap_beat(b, lo, hi, previous[side])
            return (b, a) if side == 0 else (a, b)
        a = origin
        if self.beats and not free:
            a, b = (self._snap_beat(t, 0.0, self.duration, t) for t in (a, b))
        return tuple(sorted((a, b)))

    def _start_selection(self, x: float, popup: bool, handle=None):
        origin = float(np.clip(self.t_of(x), 0., self.duration))
        kind, side, span = handle if handle else ("select", None, self.sel)
        self.drag = (kind, x, side, span, origin, popup)
        self.selection_pointer = None

    def _preview_range(self, x: float, free: bool):
        span = self._selection_range(x, free)
        if self.drag[0] == "loop-bounds":
            self.loop_preview = span
        else:
            self.sel = span
        self.update()

    def _scroll_selection(self):
        if not self.drag or self.drag[0] not in ("select", "loop-bounds") or self.selection_pointer is None:
            self.selection_scroll.stop()
            return
        x, free = self.selection_pointer
        edge = max(1., min(48., self.width() / 6))
        direction = min(0., (x - edge) / edge) + max(0., (x - self.width() + edge) / edge)
        if not direction:
            self.selection_scroll.stop()
            return
        step = .045 * self._display_span() * max(-2., min(direction, 2.))
        previous = self.v0
        self.show_range(self._source(self._display(self.v0) + step), self._source(self._display(self.v1) + step))
        if self.v0 == previous:
            self.selection_scroll.stop()
        self._preview_range(x, free)

    def _resize_pause(self, x: float, free: bool) -> bool:
        _, z, side, x0, original = self.drag
        if not any(z is other for other in self.zones):
            return False
        a, b = zn.bounds(self.bars, original)
        neighbors = [zn.bounds(self.bars, other) for other in self.zones if other is not z]
        start = side == "start"
        if start:
            lo, hi = max((end for _, end in neighbors if end <= a), default=0.0), b - .001
        else:
            lo, hi = a + .001, min((first for first, _ in neighbors if first >= b), default=self.duration)
        old = a if start else b
        target = float(np.clip(old + self.t_of(x) - self.t_of(x0), lo, hi))
        if not free and self.beats:
            target = self._snap_beat(target, lo, hi, old)
        updated = original
        if abs(x - x0) > 2 and abs(target - old) > 1e-8:
            updated = zn.mapped(original, self.bars, target if start else a, b if start else target)
            updated.manual = True
            updated.free = original.free or free
        z.first, z.last, z.start, z.end = updated.first, updated.last, updated.start, updated.end
        z.manual, z.free = updated.manual, updated.free
        self.update()
        return z != original

    def _zone_at(self, bar: int) -> int | None:
        return next((i for i, z in enumerate(self.zones) if z.first <= bar <= z.last), None)

    def _zone_at_time(self, at: float) -> int | None:
        return next((i for i, z in enumerate(self.zones)
                     if (bounds := zn.bounds(self.bars, z))[0] <= at < bounds[1]), None)

    def _set_zones(self, zones: list):
        self.hover_close = None
        self.zones = sorted(zones, key=lambda z: z.first)
        self.zonesEdited.emit(self.zones)
        self.update()

    def _remove_pause_at(self, pos) -> bool:
        close = next((i for box, i in self.closes if box.contains(pos)), None)
        if close is None:
            return False
        self.current_zone = None
        self._set_zones(self.zones[:close] + self.zones[close + 1:])
        self.navChanged.emit()
        return True

    def add_zone(self, bar: int, length: int = 1):
        """A pause over bars bar..bar+length-1, unless one already covers it. Next to a pause that follows the
        song, that pause grows instead, so the hi-hat runs on without a count-in in between."""
        last = min(bar + length, len(self.bars)) - 1
        if not self.bars or any(self._zone_at(i) is not None for i in range(bar, last + 1)):
            return
        for z in self.zones:
            if z.bpm is None and z.beats is None and z.last == bar - 1:
                z.last, z.end, z.manual = last, self.bars[last].end, True
                return self._set_zones(self.zones)
            if z.bpm is None and z.beats is None and z.first == last + 1:
                z.first, z.start, z.manual = bar, self.bars[bar].start, True
                return self._set_zones(self.zones)
        self._set_zones(self.zones + [zn.Zone(bar, last, manual=True)])

    def mousePressEvent(self, e):
        if isinstance(QApplication.focusWidget(), QAbstractSpinBox):
            QApplication.focusWidget().clearFocus()  # a click on the waveform ends typing in a number field
        x, pos = e.position().x(), e.position()
        if e.button() == Qt.LeftButton:
            if cut := self._seam_hit(pos):
                self.seamRequested.emit((cut.start + cut.end) / 2, e.globalPosition().toPoint())
                return
            if fade := self._fade_hit(pos):
                self.drag = ("fade", fade, x)
                self.fade_preview = fade
                self.update()
                return
            if self.pending and abs(self.x_of(self.pending[1]) - x) < 10 and pos.y() > 22:
                self.drag = ("boundary", self.pending)
                return
        if e.button() == Qt.LeftButton and (handle := self._range_handle(pos)):
            self._start_selection(x, popup=False, handle=handle)
            return
        if e.button() == Qt.LeftButton and self.duration and (
                (self.selection_mode and not self.pending) or e.modifiers() & Qt.ShiftModifier
                or pos.y() > self.height() - self.RULER):
            self._start_selection(x, popup=not self.selection_mode)
            self.update()
            return
        if e.button() == Qt.LeftButton and e.modifiers() & Qt.AltModifier and self.bars:
            at = self.t_of(x)
            hit = self._near_edge(x)
            if hit:
                z = self.zones[hit[0]]
                self.current_zone = hit[0]
                self.drag = ("edge", z, hit[1], x, replace(z))
                return
            i = self._zone_at_time(at)
            if i is not None:
                z = self.zones[i]
                self.current_zone = i
                self.drag = ("free-zone", z, at, *zn.bounds(self.bars, z))
            elif self._near_marker(x) and pos.y() < 22:
                self.drag = "marker"
            else:
                self.drag = ("phase", at, x)
            return
        if e.button() == Qt.RightButton:
            m = next((i for box, i in self.marker_boxes if box.contains(pos)), None)
            if m is not None:
                self.markerMenu.emit(m)
            else:
                self.waveMenu.emit(self.t_of(x), e.globalPosition().toPoint())
            return
        if e.button() == Qt.LeftButton and self._remove_pause_at(pos):
            return
        label = next((i for box, i in self.labels if box.contains(pos)), None)
        self.press_x = x
        hit = self._near_edge(x) if self.bars else None
        if label is not None and e.button() == Qt.LeftButton:
            z = self.zones[label]
            self.drag = ("zone-move", z, x, replace(z))
            return
        if e.button() == Qt.LeftButton and hit and (pos.y() > 22 or not self._near_marker(x)):
            z = self.zones[hit[0]]
            self.drag = ("edge", z, hit[1], x, replace(z))
        elif e.button() == Qt.LeftButton and self._near_marker(x) and pos.y() < 22:
            self.drag = "marker"
        elif e.button() == Qt.LeftButton and self.duration:
            self._start_selection(x, popup=False)
        else:
            self.drag = ("pan", x, self.v0, self.v1)

    def mouseMoveEvent(self, e):
        x = e.position().x()
        if self.drag and self.drag[0] == "fade":
            self.fade_preview = self._drag_fade(self.drag[1], x)
            self.update()
            return
        if self.drag and self.drag[0] == "boundary":
            at = max(0., min(self.duration, self.t_of(x)))
            if self.beats and not e.modifiers() & Qt.AltModifier:
                at = self._snap_beat(at, 0., self.duration, at)
            self.pending = self.drag[1][0], at
            self.update()
            return
        if not self.drag and (self._fade_hit(e.position()) or self._seam_hit(e.position())):
            fade = self._fade_hit(e.position())
            self.setCursor(Qt.SizeHorCursor if fade else Qt.PointingHandCursor)
            if fade:
                label = "Fade In" if fade.incoming else "Fade Out"
                QToolTip.showText(e.globalPosition().toPoint(), f"{label} · {fade.length:.3f}" + _(" с"), self)
            return
        if self.drag == "marker":
            t = self.t_of(x)

            # Snap to a detected beat within 6 px; Alt places it freely.
            if self.beats and not e.modifiers() & Qt.AltModifier:
                b = min(self.beats, key=lambda b: abs(self.x_of(b) - x))
                if abs(self.x_of(b) - x) < 6:
                    t = b
            self.t0 = float(np.clip(t, 0.0, max(self.duration - 0.01, 0.0)))
            self.update()
        elif self.drag and self.drag[0] == "free-zone":
            _, z, at, a, b = self.drag
            if z not in self.zones:
                self.drag = None
                return
            dt = self.t_of(x) - at
            lo = max((zn.bounds(self.bars, o)[1] for o in self.zones if o is not z and zn.bounds(self.bars, o)[1] <= a),
                     default=0.0)
            hi = min((zn.bounds(self.bars, o)[0] for o in self.zones if o is not z and zn.bounds(self.bars, o)[0] >= b),
                     default=self.duration)
            dt = float(np.clip(dt, lo - a, hi - b))
            a, b = a + dt, b + dt
            moved = zn.mapped(z, self.bars, a, b)
            z.first, z.last, z.start, z.end = moved.first, moved.last, a, b
            z.free = z.manual = True
            self.update()
        elif self.drag and self.drag[0] == "phase":
            self.setCursor(Qt.SizeHorCursor)
        elif self.drag and self.drag[0] in ("select", "loop-bounds"):
            if self.selection_pointer is not None or abs(x - self.drag[1]) > 4:
                free = bool(e.modifiers() & Qt.AltModifier)
                self.selection_pointer = (x, free)
                self._preview_range(x, free)
                if not self.selection_scroll.isActive():
                    self.selection_scroll.start()
        elif self.drag and self.drag[0] == "zone-move":
            _, z, x0, original = self.drag
            if not any(z is other for other in self.zones):
                return
            first, last = zn.bounds(self.bars, original)
            bars = original.last - original.first
            neighbors = [zn.bounds(self.bars, other) for other in self.zones if other is not z]
            lo = max((b for _, b in neighbors if b <= first), default=0.0)
            hi = min((a for a, _ in neighbors if a >= last), default=self.duration)
            desired = first + self.t_of(x) - self.t_of(x0)
            bounds = ((bar.start, bar.start + last - first if z.free else self.bars[i + bars].end)
                      for i, bar in enumerate(self.bars[:len(self.bars) - bars]))
            picked = min(((a, b) for a, b in bounds if lo <= a < b <= hi),
                         key=lambda span: abs(span[0] - desired), default=None)
            if picked and picked != (first, last) and abs(x - x0) > 4:
                moved = zn.mapped(z, self.bars, *picked)
                z.first, z.last, z.start, z.end, z.manual = moved.first, moved.last, *picked, True
            else:
                z.first, z.last, z.start, z.end, z.manual = (original.first, original.last, original.start,
                                                            original.end, original.manual)
            self.update()
        elif self.drag and self.drag[0] == "edge":
            self._resize_pause(x, bool(e.modifiers() & Qt.AltModifier))
        elif self.drag:
            _kind, x0, a, b = self.drag
            dt = (x - x0) / max(self.width(), 1) * (self._display(b) - self._display(a))
            self.show_range(self._source(self._display(a) - dt), self._source(self._display(b) - dt))
        else:
            handle = self._range_handle(e.position())
            edge = not handle and self.bars and self._near_edge(x)
            close = next((i for box, i in self.closes if box.contains(e.position())), None)
            if (edge or None) != self.hover_edge or close != self.hover_close:
                self.hover_edge = edge or None
                self.hover_close = close
                self.update()
            on_label = any(box.contains(e.position()) for box, _i in self.labels)
            on_downbeat = e.position().y() < 22 and self._near_marker(x)
            self.setCursor(Qt.PointingHandCursor if close is not None else
                           Qt.SizeHorCursor if handle else
                           Qt.CrossCursor if self.selection_mode else
                           Qt.PointingHandCursor if on_label else
                           Qt.SizeHorCursor if on_downbeat or edge else Qt.CrossCursor)

    def leaveEvent(self, e):
        if self.hover_close is not None:
            self.hover_close = None
            self.update()
        super().leaveEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton and (fade := self._fade_hit(e.position())):
            self.drag = self.fade_preview = None
            self.fadeChanged.emit(replace(fade, length=0.))
            return
        if e.button() == Qt.LeftButton and not self.selection_mode:
            self.playFrom.emit(self.t_of(e.position().x()))

    def clear_selection(self) -> bool:
        if self.drag and self.drag[0] == "loop-bounds":
            self.drag = self.selection_pointer = self.loop_preview = None
            self.selection_scroll.stop()
            self.update()
            return True
        if self.drag and self.drag[0] == "select":
            self.drag = None
            self.selection_scroll.stop()
            self.selection_pointer = None
        if self.drag and self.drag[0] in ("fade", "boundary"):
            self.drag = self.fade_preview = None
            self.update()
            return True
        if self.sel is None and self.pending is None:
            return False
        self.pending = self.sel = None
        self.spanSelected.emit(False)
        return True

    def _clear_selection_on_click(self, e):
        if (self.sel and e.button() == Qt.LeftButton and not e.modifiers()
                and e.position().y() < self.height() - self.RULER):
            a, b = self.sel
            if not a <= self.t_of(e.position().x()) <= b:
                self.clear_selection()

    def mouseReleaseEvent(self, e):
        if self.drag and self.drag[0] == "fade":
            _, f, x = self.drag
            self.drag = self.fade_preview = None
            if abs(e.position().x() - x) >= 2:
                self.fadeChanged.emit(self._drag_fade(f, e.position().x()))
            self.update()
            return
        if self.drag and self.drag[0] == "boundary":
            self.drag = None
            return
        if self.drag == "marker":
            self.t0Changed.emit(self.t0)
        elif self.drag and self.drag[0] == "phase":
            at, x0 = self.drag[1:]
            if abs(e.position().x() - x0) > 2:
                self.phaseDragged.emit(at, self.t_of(e.position().x()) - at)
            else:
                self.set_playhead(at, snap=False)
                self.playheadClicked.emit()
        elif self.drag and self.drag[0] in ("select", "loop-bounds"):
            kind, x0, side, previous, _, popup = self.drag
            x = e.position().x()
            a, b = self._selection_range(x, bool(e.modifiers() & Qt.AltModifier))
            moved = self.selection_pointer is not None or abs(x - x0) > 4
            self.selection_scroll.stop()
            self.selection_pointer = None
            changed = moved and b - a >= .000999 and (a, b) != previous
            if kind == "loop-bounds":
                self.drag = self.loop_preview = None
                self.update()
                if changed:
                    self.loopResized.emit((a, b))
                return
            self.sel = (a, b) if changed else previous
            self.drag = None
            self.update()
            if changed:
                self.pending = None
                self.spanSelected.emit(popup)
            elif side is None and not moved and not e.modifiers() & Qt.ShiftModifier:
                if not self._remove_pause_at(e.position()):
                    self._clear_selection_on_click(e)
                    if not self.selection_mode or self.pending:
                        self.set_playhead(self.t_of(x), snap=not e.modifiers() & Qt.AltModifier)
                        self.playheadClicked.emit()
        elif self.drag and self.drag[0] == "zone-move":
            _, z, x0, original = self.drag
            if any(z is other for other in self.zones):
                if abs(e.position().x() - x0) > 4:
                    if z != original:
                        self.zonesEdited.emit(self.zones)
                else:
                    self.current_zone = next(i for i, other in enumerate(self.zones) if other is z)
                    self.zoneClicked.emit(self.current_zone)
        elif self.drag and self.drag[0] == "edge":
            if self._resize_pause(e.position().x(), bool(e.modifiers() & Qt.AltModifier)):
                self.zonesEdited.emit(self.zones)
        elif self.drag and self.drag[0] == "free-zone":
            self.zonesEdited.emit(self.zones)
        elif self.drag and self.drag[0] == "pan" and abs(e.position().x() - self.press_x) < 4:
            self._clear_selection_on_click(e)
            self.set_playhead(self.t_of(e.position().x()), snap=not e.modifiers() & Qt.AltModifier)
            self.playheadClicked.emit()
        self.drag = None

    def set_playhead(self, t: float, snap: bool = True):
        """Puts the play position at t, on the nearest beat within 8 px unless snap is off, and makes the
        pause under it the current one."""
        if snap and self.beats:
            b = min(self.beats, key=lambda b: abs(b - t))
            if abs(self.x_of(b) - self.x_of(t)) < 8:
                t = b
        self.play_t = float(np.clip(t, min(self.v0, 0.0), max(self.duration, 0.0)))
        self.current_zone = self._zone_at_time(self.play_t)
        self.navChanged.emit()
        self.update()

    def wheelEvent(self, e):
        """Zoom in proportion to the scroll, so a trackpad zooms smoothly and a wheel notch by about 20%;
        sideways trackpad scrolling pans."""
        span = self._display_span()
        dx = e.pixelDelta().x() or e.angleDelta().x() / 4
        if abs(dx) > abs(e.pixelDelta().y() or e.angleDelta().y() / 4):
            d = -dx / max(self.width(), 1) * span
            self.show_range(self._source(self._display(self.v0) + d), self._source(self._display(self.v1) + d))
            return
        dy = e.pixelDelta().y() * 4 if not e.pixelDelta().isNull() else e.angleDelta().y()
        if not dy:
            return
        t = self.t_of(e.position().x())
        k = 0.9985 ** dy
        r = e.position().x() / max(self.width(), 1)
        span = float(np.clip(span * k, 0.3, max(self.duration + 10, 10)))
        self.show_range(self._source(self._display(t) - r * span), self._source(self._display(t) + (1 - r) * span))
