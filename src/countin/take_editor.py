"""Non-destructive take boundaries in recorded frames, independent of song speed."""
import json
import re

import numpy as np
import soundfile as sf
from PySide6.QtCore import Qt, Signal, QLineF, QRectF, Slot, QObject, QPoint, QTimer
from PySide6.QtGui import QPainter, QPixmap, QColor, QBrush
from PySide6.QtWidgets import QWidget, QListWidget

from . import take_playback as cue
from .core import songs, eqmatch, tone
from .i18n import _
from .theme import AMBER


def wet_only(path):
    # Channel count alone cannot distinguish stereo Wet from DI plus mono Wet.
    return path.name.startswith("take-wet-v2-")


def timing(path):
    # A reamp may start partway through the original backing. Keep this immutable
    # information with the WAV even if the optional trim file is removed.
    match = re.match(r"(?:take(?:-wet)?|reamp)-v2-(\d{2,3})-(\d{1,13})-", path.name)
    if not match:
        return 100, 0.
    speed, micros = map(int, match.groups())
    if not 50 <= speed <= 150:
        raise ValueError(_("Проверьте файл дубля"))
    return speed, micros / 1_000_000


def bounds(path, frames):
    try:
        start, end = json.loads(path.with_suffix(".trim.json").read_text("utf-8"))["frames"]
        if type(start) is int and type(end) is int and 0 <= start < end <= frames:
            return start, end
    except (KeyError, ValueError, TypeError, OSError):
        pass
    return 0, frames


def commit(path, span):
    songs._write(path.with_suffix(".trim.json"), {"frames": list(span)})


def move_take(path, restore=False):
    dest = path.with_suffix(".wav" if restore else ".removed")
    if path.is_symlink() or not path.is_file() or dest.exists() or dest.is_symlink():
        raise OSError(_("Проверьте файл дубля"))
    return path.rename(dest)


def signal_span(di, rate):
    """Detect only outer silence. Keep weak/noisy takes intact when unsure."""
    hop = max(1, rate // 100)
    size = len(di)
    if size < hop * 10:
        return 0, size
    chunks = di[:size//hop*hop].reshape(-1, hop)
    rms = np.sqrt(np.einsum("ij,ij->i", chunks, chunks)/hop)
    peak = float(rms.max())
    if peak < 1e-5:
        return 0, size
    floor = float(np.percentile(rms, 10))
    threshold = max(peak * .003, min(floor * 3, peak * .025))
    active = np.flatnonzero(rms >= threshold)
    if len(active) < 3:
        return 0, size
    return int(active[0])*hop, min(size, int(active[-1]+2)*hop)


def padded(region, frames, rate, seconds):
    margin = round(rate*seconds)
    return max(0, region[0]-margin), min(frames, region[1]+margin)


def thumbnail(job, path, bins=256):
    """Bound memory even when the selected region spans an entire song."""
    with sf.SoundFile(path) as audio:
        hop = max(1, (len(audio)+bins-1)//bins)
        peaks = []
        for data in audio.blocks(blocksize=hop*8, dtype="float32", always_2d=True):
            job.check_cancel()
            selected = data if wet_only(path) or data.shape[1] == 1 else data[:, 1:]
            peaks.extend(np.maximum.reduceat(np.max(np.abs(selected), axis=1), np.arange(0, len(data), hop)))
    values = np.asarray(peaks, dtype=np.float32)
    if len(values) and np.isfinite(values).all():
        return values / max(.001, float(values.max()))


class TrackList(QListWidget):
    """Keep a whole number of labelled lanes visible alongside the waveform."""
    thumbnails = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_rows()

    def fit_rows(self):
        available = self.viewport().height()
        shown = sum(not self.item(i).isHidden() for i in range(self.count()))
        minimum = 82 if self.thumbnails else 46
        height = available // max(1, min(shown, available // minimum))
        if self.thumbnails:
            height = min(144, height)
        if not shown or height < minimum or self.item(0).sizeHint().height() == height:
            return
        for i in range(self.count()):
            item = self.item(i)
            hint = item.sizeHint()
            hint.setHeight(height)
            item.setSizeHint(hint)
        self.doItemsLayout()
        if self.currentItem() and not self.currentItem().isHidden():
            self.scrollToItem(self.currentItem())


class TakeThumbnail(QWidget):
    """Share the editor's lazy peak cache with the take selector."""

    def __init__(self, preview):
        super().__init__()
        self.preview = preview
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setMinimumHeight(25)
        if preview is not None:
            preview.changed.connect(self.update)

    def paintEvent(self, event):
        if self.preview is None:
            return
        self.preview.request()
        peaks = self.preview.peaks
        if peaks is None or not len(peaks):
            return
        width, mid = self.width(), self.height()/2
        values = np.maximum.reduceat(peaks, np.arange(width)*len(peaks)//width)
        painter = QPainter(self)
        painter.setPen(QColor("#12b49c"))
        painter.drawLines([QLineF(i, mid-v, i, mid+v)
                           for i, v in enumerate(np.maximum(.5, values*mid*.94).tolist())])


class TrackPreview(QObject):
    """Load a small envelope only for a row in view, off the GUI thread."""
    changed = Signal()

    def __init__(self, card, path, pool, duration, length, start):
        super().__init__(card)
        self.path, self.pool, self.duration = path, pool, length
        self.peaks = self.job = None
        self.retry = None
        speed, offset = timing(path)
        self.clock = cue.mapping(duration, speed, card.meta.get("timeline", {}))
        self.origin = self.clock.output_at(start) + offset

    def request(self):
        if self.retry is not None and self.retry.isActive():
            return
        if self.peaks is None and self.job is None:
            from .jobs import Job
            self.job = Job(thumbnail, self.path, 2048)
            self.job.signals.done.connect(self.ready)
            self.job.signals.failed.connect(self.failed)
            self.job.signals.cancelled.connect(self.failed)
            self.pool.start(self.job)

    @Slot()
    def failed(self):
        self.job = None
        # Repaint visible rows only. A disconnected drive must not trigger a tight read loop.
        if self.retry is None:
            self.retry = QTimer(self, singleShot=True, interval=2000)
            self.retry.timeout.connect(self.changed.emit)
        else:
            self.retry.setInterval(min(60000, self.retry.interval()*2))
        self.retry.start()

    @Slot(object)
    def ready(self, peaks):
        self.job = None
        if peaks is None:
            self.failed()
            return
        self.peaks = peaks
        self.changed.emit()

    def aligned(self, clock, start, end, width, shift):
        """Map other performances through song time, including cuts and reamp offsets."""
        values = np.zeros(width, dtype=np.float32)
        if self.peaks is None or not self.duration or end <= start:
            return values
        scale = len(self.peaks) / self.duration
        pixels = width / (end-start)
        overlaps = False
        for left, right, speed in clock.slices(clock.source_at(start), clock.source_at(end)):
            for a, b, other_speed in self.clock.slices(left, right):
                offset = self.clock.output_at(a) - self.origin - shift/1000
                x = (clock.output_at(a)-start)*pixels
                step = speed / (other_speed*pixels)
                first = max(0, round(x), round(x-offset/step))
                last = min(width, round(x+(b-a)*pixels/speed), round(x+(self.duration-offset)/step))
                if last <= first:
                    continue
                overlaps = True
                indices = ((offset+(np.arange(first, last+1)-x)*step)*scale).astype(int)
                indices = np.clip(indices, 0, len(self.peaks)-1)
                values[first:last] = np.maximum.reduceat(self.peaks, indices)[:-1]
        return values if overlaps else None


def notes(path):
    try:
        data = json.loads(path.with_suffix(".info.json").read_text("utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_notes(path, **fields):
    songs._write(path.with_suffix(".info.json"), {**notes(path), **fields})


def passage(path, sr, frames):
    try:
        rate, a, b = map(int, path.parent.name.split("-"))
        if rate > 0 and 0 <= a < b and round(b*sr/rate) <= frames:
            return round(a*sr/rate), round(b*sr/rate)
    except ValueError:
        pass
    raise ValueError(_("Проверьте файл дубля"))


def _peak_bins(data, indices):
    if hasattr(tone.native, "peak_bins") and data.dtype == np.float32:
        return tone.native.peak_bins(data[:, None] if data.ndim == 1 else data, indices.astype(np.int64, copy=False))
    values = np.maximum(np.maximum.reduceat(data, indices), -np.minimum.reduceat(data, indices))
    return values.max(axis=1) if values.ndim == 2 else values


def envelope(data, normalize=True):
    indices = np.arange(0, len(data), max(1, len(data)//16000))
    values = _peak_bins(data, indices)
    return values/max(float(values.max()), .001) if normalize else values


def _mapped_peaks(data, clock, sr, left, right):
    """Project peaks onto the take timeline without time-stretching audio for display."""
    start = clock.output_at(left/sr)
    duration = clock.output_at(right/sr) - start
    peaks = np.zeros(16000, dtype=np.float32)
    for a, b, _rate in clock.slices(left/sr, right/sr):
        i, j = round(a*sr)-left, round(b*sr)-left
        lo, hi = (round((clock.output_at(t)-start)*len(peaks)/duration) for t in (a, b))
        if j <= i or hi <= lo:
            continue
        indices = np.linspace(0, j-i, hi-lo, endpoint=False, dtype=np.intp)
        peaks[lo:hi] = _peak_bins(data[i:j], indices)
    return peaks/max(float(peaks.max()), .001)


def read_clip(job, path, pcm, sr, beats, mix=None, studio=False, *, reference=True):
    from .takes import aligned
    a, b = passage(path, sr, len(pcm))
    pct, start = timing(path)
    state = notes(path).get('timeline', {})
    clock = cue.mapping(len(pcm)/sr, pct, state)
    origin = clock.output_at(a/sr) + start
    with sf.SoundFile(path) as f:
        if f.channels > 3 or not len(f) or origin+len(f)/f.samplerate > clock.output_at(b/sr) + .002:
            raise ValueError(_("Проверьте файл дубля"))
        rate = f.samplerate
        data = f.read(dtype="float32", always_2d=True)
    job.check_cancel()
    if not np.isfinite(data).all():
        raise ValueError(_("Проверьте файл дубля"))
    delta = int(notes(path).get("shift", 0))
    if delta:
        data = aligned(data, -round(delta*rate/1000), len(data))
    left = round(clock.source_at(origin)*sr)
    right = min(b, round(clock.source_at(origin+len(data)/rate)*sr))
    if right <= left:
        raise ValueError(_("Проверьте файл дубля"))
    if mix:
        renderer, sources = mix
        backing = renderer._mix_segment(pcm, sources, left, right, [], False)
    else:
        backing = pcm[left:right]
    job.check_cancel()
    def peaks(samples):
        job.check_cancel()
        if state.get("edits"):
            return _mapped_peaks(samples, clock, sr, left, right)
        return envelope(samples)

    wet = data if wet_only(path) else data[:, 1:]
    lanes = [(_("Минусовка"), "#7399c2", peaks(backing))]
    if not wet_only(path):
        lanes.append(("DI", "#51d9bc", envelope(data[:, 0], normalize=False)))
    if wet.shape[1]:
        lanes.append(("Wet", "#b497ff", envelope(wet)))
    grid = [round((clock.output_at(t)-origin)*rate) for t in beats if left <= t*sr < right and clock.contains(t)]
    trim_signal = np.abs(data).max(axis=1) if data.shape[1] > 1 else data[:, 0]
    result = (data, rate, pct, start, signal_span(trim_signal, rate), bounds(path, len(data)),
            lanes, grid, (a, b))

    if not studio:
        return result
    guitar = mix[1].get("guitar") if reference and mix else None
    if guitar is None:
        return result, None, (None, None)
    reference = guitar[0][left:right]
    bed = pcm[left:right]-reference
    job.check_cancel()

    def preview(samples, hz):
        if not len(samples) or hz < 20000:
            return None
        mono = samples[:8*hz].mean(axis=1)
        if np.mean(mono**2) > 1e-9:
            return eqmatch.bands(mono, hz).tolist()
    spectra = preview(reference, sr), preview(wet, rate) if wet.shape[1] else None
    return result, (peaks(bed), peaks(reference)), spectra


class TakeWave(QWidget):
    seek = Signal(int)
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(100)
        self.setMouseTracking(True)
        self.setToolTip(_("Тяните края для обрезки. Щёлкните по волне, чтобы перейти к нужному месту."))
        self.drag = None
        self.deck = self.reference = None
        self.tracks = None
        self.trimming = False
        self.wet = False
        self.preview = True
        self.load(None, 1, (0, 0))

    def load(self, data, rate, span, lanes=None, grid=()):
        self.zoom = 1
        self.left = 0
        self.grid = grid
        self.lanes = lanes
        self.live = None
        self.rate = rate
        self.span = span
        self.frames = len(data) if data is not None else 0
        self.peaks = None
        self.image = None
        self.drag = None
        self.cursor_frame = span[0]
        if self.frames:
            if lanes is None:
                self.lanes = [("DI", "#51d9bc", envelope(data))]
            self.peaks = self.lanes[0][2]
        self.update()

    @property
    def visible_frames(self):
        return max(1, self.frames//self.zoom)

    def magnify(self, scale):
        self.zoom = max(1, min(32, int(self.zoom * scale) if scale else 1))
        self.center()
        self.update()

    def center(self):
        self.left = max(0, min(self.frames-self.visible_frames, self.cursor_frame-self.visible_frames//2))
        self.image = None

    def start_recording(self, frames, rate, label="DI"):
        # Keep the selected take intact until its replacement has been saved.
        self.live = (frames, rate, np.zeros(min(frames, max(1, self.width())), dtype=np.float32))
        self.live_lanes = [(name, np.zeros_like(self.live[2]) if i else self.live[2])
                           for i, name in enumerate(label.split(" + "))]
        self.live_end = self.live_frames = 0
        self.image = None
        self.update()

    def monitor(self, samples):
        # Read only completed input frames. A decaying meter cannot reconstruct a waveform.
        total, _, points = self.live
        stop = min(len(samples), total)
        if stop <= self.live_frames:
            return
        start = self.live_frames * len(points) // total
        end = (stop-1) * len(points) // total + 1
        offsets = (np.arange(start, end)*total + len(points)-1)//len(points)
        offsets[0] = self.live_frames
        block = samples[self.live_frames:stop].reshape(stop-self.live_frames, -1)
        for i, (name, lane) in enumerate(self.live_lanes):
            signal = block[:, :1] if name == "DI" else block[:, i:]
            values = _peak_bins(signal, offsets-self.live_frames)
            lane[start:end] = np.maximum(lane[start:end], values)
        self.live_frames, self.live_end = stop, end
        # Include the open peak bucket and both cursor positions. Qt coalesces
        # these regions if more input arrives before the next paint event.
        scale = (self.width()-24)/len(points)
        left = 10+int(start*scale)
        self.update(left, 22, max(5, 17+int(end*scale)-left), self.height()-26)

    def end_recording(self):
        self.live = self.image = None
        self.update()

    def follow(self, frame):
        self.cursor_frame = frame
        if self.zoom > 1 and not self.left <= frame < self.left+self.visible_frames:
            self.center()
        self.update()

    def redraw(self):
        self.image = None
        self.update()

    def track_rows(self):
        tracks = self.tracks
        if tracks is None or tracks.isHidden() or self.live:
            return
        top = self.height() - tracks.height()
        first = tracks.indexAt(QPoint(1, 1)).row()
        for i in range(max(0, first), tracks.count()):
            item = tracks.item(i)
            if item.isHidden():
                continue
            rect = tracks.visualItemRect(item)
            if rect.y() >= tracks.viewport().height():
                break
            yield item, tracks.itemWidget(item), top+rect.y(), rect.height()

    def wheelEvent(self, event):
        if self.tracks is None or self.tracks.isHidden():
            return super().wheelEvent(event)
        bar = self.tracks.verticalScrollBar()
        delta = event.pixelDelta().y() or event.angleDelta().y()
        if delta:
            bar.setValue(bar.value() - (1 if delta > 0 else -1))

    def x(self, frame):
        return 12 + round((self.width()-24)*(frame-self.left)/self.visible_frames)

    def at(self, event):
        return max(0, min(self.frames, self.left+round((event.position().x()-12)*self.visible_frames/max(1,self.width()-24))))

    def handle(self, event):
        if self.frames and self.preview and self.trimming:
            d = [abs(event.position().x()-self.x(f)) for f in self.span]
            if min(d) <= 12:
                return (0 if event.position().y() > self.height()/2 else 1) if max(d) <= 12 else d.index(min(d))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.frames:
            self.drag = self.handle(event)
            if self.drag is None:
                for item, card, y, height in self.track_rows():
                    if y <= event.position().y() < y+height and item != self.tracks.currentItem():
                        self.tracks.setCurrentItem(item)
                        return
                self.seek.emit(self.at(event))

    def mouseMoveEvent(self, event):
        if self.drag is None:
            self.setCursor(Qt.SizeHorCursor if self.handle(event) is not None else Qt.PointingHandCursor)
            return
        pos = self.at(event)
        a, b = self.span
        gap = min(self.frames, max(1, self.rate//10))
        self.span = (max(0, min(pos, b-gap)), b) if self.drag == 0 else (a, min(self.frames, max(pos, a+gap)))
        self.changed.emit()
        self.update()

    def mouseReleaseEvent(self, event):
        self.drag = None

    def _paint_lanes(self, painter, width, height):
        def draw(peaks, color, y, size, label="", projected=False):
            mid = y+size/2
            if projected:
                values = peaks
            else:
                lo = self.left*len(peaks)//self.frames
                hi = max(lo+1, (self.left+self.visible_frames)*len(peaks)//self.frames)
                values = np.maximum.reduceat(peaks[lo:hi], np.arange(width)*(hi-lo)//width)
            painter.setPen(QColor(color))
            painter.drawLines([QLineF(i+12, mid-v, i+12, mid+v)
                               for i, v in enumerate((np.minimum(values, 1)*size*.43).tolist())])
            if label:
                painter.fillRect(17, y, painter.fontMetrics().horizontalAdvance(label)+14, 18, QColor("#101b28"))
                painter.drawText(24, y+14, label)

        if self.deck is not None:
            step = (height-28)/3
            bed, guitar = self.reference if self.reference is not None else (self.lanes[0][2], None)
            mine = self.lanes[2 if self.wet and len(self.lanes)>2 else 1][2]
            for index, (peaks, color) in enumerate(((bed, "#68b9f0"), (guitar, "#c39bff"), (mine, "#4fdcc2"))):
                y = int(23+index*step)
                painter.fillRect(12, y, width, int(step)-1, QColor(90, 151, 213, 16))
                if peaks is None:
                    painter.setPen(QColor("#a6bbce"))
                    painter.drawText(18, int(y+step/2+4), _("Сначала подготовьте дорожки в микшере."))
                else:
                    painter.setOpacity(1. if self.deck.active[index] else .29)
                    draw(peaks, color, y, step)
                    painter.setOpacity(1.)
            return
        if self.tracks is None or self.tracks.isHidden():
            lanes = self.lanes[1:] if len(self.lanes)>1 else self.lanes
            step = (height-30)/len(lanes)
            for i, (label, color, peaks) in enumerate(lanes):
                draw(peaks, color, int(24+i*step), step, label)
            return
        top = self.height() - self.tracks.height()
        if len(self.lanes) > 2:
            name, color, peaks = self.lanes[1 if self.wet else -1]
            draw(peaks, color, 24, top-25, name)
        painter.save()
        painter.setClipRect(0, top, width+24, height-top)
        start = self.origin+self.left/self.rate
        end = start+self.visible_frames/self.rate
        for item, card, y, size in self.track_rows():
            if card is None:
                continue
            if item == self.tracks.currentItem():
                painter.fillRect(12, y+1, width, size-2, QColor(31, 176, 167, 40))
                name, color, peaks = self.lanes[2 if self.wet and len(self.lanes)>2 else 1]
                draw(peaks, color, y, size)
            elif card.preview is not None:
                card.preview.request()
                values = card.preview.aligned(self.clock, start, end, width, card.meta.get("shift", 0))
                if values is None:
                    painter.setPen(QColor("#a7baca"))
                    painter.drawText(24, y+size//2+4, _("Вне фрагмента"))
                else:
                    draw(values, "#8179a8" if card.has_wet else "#388c89", y, size, projected=True)
            painter.setPen(QColor("#2a3d50"))
            painter.drawLine(12, y, width+12, y)
        painter.restore()

    def paintEvent(self, event):
        w, h = self.width()-24, self.height()
        if w < 1:
            return
        if self.image is None or self.image.size() != self.size()*self.devicePixelRatioF():
            self.image = QPixmap(self.size()*self.devicePixelRatioF())
            self.image.setDevicePixelRatio(self.devicePixelRatioF())
            self.image.fill(Qt.transparent)
            with QPainter(self.image) as p:
                p.setRenderHint(QPainter.Antialiasing)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor("#101b28"))
                p.drawRoundedRect(self.rect(), 12, 12)
                if self.peaks is None and not self.live:
                    p.setPen(QColor("#b4c6d9"))
                    message = (_("Выберите дубль или запишите гитару во вкладке «Запись».")
                               if self.deck is not None else _("Здесь появится волна записанного дубля"))
                    p.drawText(self.rect().adjusted(12, 0, -12, 0), Qt.AlignCenter | Qt.TextWordWrap, message)
                else:
                    count = max(1, w//88)
                    for i in range(count+1):
                        duration = self.live[0]/self.live[1] if self.live else self.visible_frames/self.rate
                        t = duration*i/count + (0 if self.live else self.left/self.rate)
                        x = 12+round(w*i/count)
                        p.setPen(QColor("#304254"))
                        p.drawLine(x, 26, x, h-9)
                        p.setPen(QColor("#b4c6d9"))
                        p.drawText(min(max(4, x-26), w-32), 3, 52, 20, Qt.AlignCenter,
                                   f"{int(t)//60}:{int(t)%60:02d}.{int(t*10)%10}")
                    mid = (h+18)/2
                    p.setPen(QColor("#344657"))
                    p.drawLine(12, int(mid), 12+w, int(mid))
                    if not self.live:
                        for frame in self.grid:
                            x = self.x(frame)
                            if 12 <= x <= w+12:
                                p.setPen(QColor("#425268"))
                                p.drawLine(x, 25, x, h-9)
                        self._paint_lanes(p, w, h)
                    else:
                        self.painted_end = 0
        if self.live and self.live_end:
            # Peak values only grow within a bucket. The cursor stays outside
            # the cache so advancing it never erases a recorded sample.
            start = max(0, self.painted_end-1)
            step = (h-30)/len(self.live_lanes)
            scale = w/len(self.live[2])
            with QPainter(self.image) as p:
                for row, (name, points) in enumerate(self.live_lanes):
                    mid = 24+(row+.5)*step
                    values = np.minimum(points[start:self.live_end], 1.)*((step-8)/2)
                    p.setPen(QColor("#51d9bc" if name == "DI" else "#b497ff"))
                    p.drawLines([QLineF(12+i*scale, mid-v, 12+i*scale, mid+v)
                                 for i, v in enumerate(values.tolist(), start)])
            self.painted_end = self.live_end
        with QPainter(self) as p:
            p.drawPixmap(0, 0, self.image)
            if self.live:
                step = (h-30)/len(self.live_lanes)
                scale = w/len(self.live[2])
                for row, (name, _points) in enumerate(self.live_lanes):
                    p.setPen(QColor("#51d9bc" if name == "DI" else "#b497ff"))
                    p.drawText(19, int(38+row*step), name)
                p.fillRect(12+round(self.live_end*scale), 22, 2, h-28, Qt.white)
                return
            if not self.frames:
                return
            if self.preview and (self.trimming or self.span != (0, self.frames)):
                a, b = map(self.x, self.span)
                for x, width in ((12, a-12), (b, w+12-b)):
                    p.fillRect(x, 26, width, h-35, QColor(7, 14, 22, 164))
                    p.fillRect(x, 26, width, h-35, QBrush(QColor(255, 190, 84, 58), Qt.BDiagPattern))
                p.fillRect(a, 26, b-a, h-35, QColor(60, 165, 250, 22))
            p.fillRect(self.x(self.cursor_frame), 22, 2, h-28, Qt.white)
            if self.preview and self.trimming and self.isEnabled():
                p.setRenderHint(QPainter.Antialiasing)
                p.setPen(Qt.NoPen)
                p.setBrush(AMBER)
                for x, y in ((a, h-40), (b, 28)):
                    p.fillRect(x-1, 26, 2, h-35, AMBER)
                    p.drawRoundedRect(QRectF(x-9, y, 18, 29), 5, 5)
                    for dx in (-3, 1):
                        p.fillRect(x+dx, y+8, 2, 13, QColor("#182431"))
