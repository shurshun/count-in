"""Record a passage with duplex device timing. Monitoring is opt-in and never routed to the send."""
from copy import deepcopy
from functools import partial
import logging
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import soundfile as sf
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QFileDialog, QLabel, QPushButton, QSpinBox)

from . import audio_devices as audio, reliability
from . import take_playback as cue
from .core import render, songs, tone
from .i18n import _
from .player import Player


def aligned(captured, delay, length):
    output = np.zeros((length, *captured.shape[1:]), np.float32)
    start = max(0, -delay)
    n = min(len(captured)-max(0,delay), length-start)
    if n > 0:
        output[start:start+n] = captured[max(0,delay):max(0,delay)+n]
    return output


def combined(backing, take, db):
    if take.ndim == 1:
        take = take[:, None]
    return np.clip(backing[:len(take)] + take * 10**(db/20), -1, 1)


def recording_speed(w, span):
    rate = w.settings().speed
    if w.loop_on and span == w.loop and w.loop_rate is not None:
        rate = w.loop_rate
    return round(rate*100)


def stretch_mix(music, sr, pct):
    from .core.render import stretch
    return stretch(music, sr, pct/100)


def mix_slice(music, sr, offset, start, end, rate):
    first = round((offset+start/rate)*sr)
    return music[first:first+round((end-start)*sr/rate)]


def mix_window(clock, passage, sr, offset, lo, hi, rate):
    """Keep context for the stretcher and slice on the same sample grid as a full render."""
    a, b = passage
    origin = clock.output_at(a/sr)
    start = origin + offset + lo/rate
    end = origin + offset + hi/rate
    left = max(a, round(clock.source_at(start - .25)*sr))
    right = min(b, round(clock.source_at(end + .25)*sr))
    first = round(origin*sr) + round((offset+lo/rate)*sr) - round(clock.output_at(left/sr)*sr)
    return (left, right), slice(first, first + round((hi-lo)*sr/rate))


def save_take(folder, capture, sr, length, *, speed=100, offset=0., first=0):
    folder.mkdir(parents=True, exist_ok=True)
    prefix = "reamp-" if capture.dry is not None else "take-wet-" if capture.wet_only else "take-"
    prefix += f"v2-{speed}-{round(offset*1_000_000)}-"
    with NamedTemporaryFile(dir=folder, suffix=".part", prefix=prefix, delete=False) as f:
        tmp = Path(f.name)
    try:
        audio = aligned(capture.input[:capture.pos], (capture.delay or 0)+first, length)
        if capture.dry is not None:
            audio = np.column_stack((capture.dry[:length], audio))
        sf.write(tmp, audio, sr, format="WAV", subtype="FLOAT")
        if sf.info(tmp).frames != length:
            raise OSError(_("Не удалось сохранить дубль"))
        path = tmp.with_suffix(".wav")
        tmp.replace(path)
        return path
    finally:
        tmp.unlink(missing_ok=True)


def export_take(job, path, sample, sample_rate, rate, gain, processor=None, bus=None):
    """Render an immutable selection, keeping the destination intact on errors or cancellation."""
    if not len(sample) or not sample.shape[1]:
        raise ValueError(_("Проверьте файл дубля"))
    converter = None
    if sample_rate != rate:
        import soxr
        converter = soxr.ResampleStream(sample_rate, rate, sample.shape[1])
    channels = 2 if bus is not None else sample.shape[1]
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        pos = 0
        with sf.SoundFile(tmp, "w", samplerate=rate, channels=channels, format="WAV", subtype="PCM_24") as dest:
            for offset in range(0, len(sample), 65536):
                job.check_cancel()
                block = sample[offset:offset+65536]
                if processor is not None:
                    block = processor(block)
                if converter is not None:
                    block = converter.resample_chunk(block, last=offset+65536 >= len(sample))
                if bus is not None:
                    block = block[:max(0, len(bus.base)-pos)]
                    if not len(block):
                        continue
                    block = bus.backing(pos, len(block)) + bus.guitar(block)
                else:
                    block = block * gain
                if not np.isfinite(block).all():
                    raise ValueError(_("Проверьте файл дубля"))
                dest.write(np.clip(block, -1, 1))
                pos += len(block)
        if not pos or sf.info(tmp).frames != pos:
            raise ValueError(_("Проверьте файл дубля"))
        job.check_cancel()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class Capture:
    """Record the selected guitar inputs together or send a clean DI in a loop."""
    def __init__(self, backing, sr, trim, volume, *, inputs=(0,), outputs=None, dry=None, send_db=-12):
        self.backing, self.sr = backing, sr
        self.pos, self.trim, self.volume = 0, trim, volume
        self.delay, self.overrun = None, False
        self.drops = self.underruns = self.calls = self.late = self.max_ns = 0
        self.inputs = inputs
        self.outputs = outputs or tuple(range(backing.shape[1]))
        self.dry = dry
        self.wet_only = False
        self.wet = self.repeat = True
        self.monitor = False
        self.di_processor = None
        self.send_level = None
        self.take_gain = 1.
        self.processor = self.probe = self.mix = None
        self.send_gain = 10**(send_db/20)
        self.with_mix = True
        self.mix_gain = volume
        self.origin = 0 if dry is None else None
        self.input = self._buffer() if dry is None else None
        self.peaks = (0., 0., 0.)
        self.clipped = [False]*3
        self.clip_until = [0]*3

    def add_guitar(self, out, main, signal):
        if tone.native is not None and out.dtype == signal.dtype == np.float32 and len(main) in (1, 2):
            tone.native.add_monitor(out, signal, main, self.volume)
            return
        if len(main) == 1:
            out[:, main[0]] += signal.mean(axis=1)*self.volume
        else:
            for i, ch in enumerate(main):
                out[:, ch] += signal[:, i % signal.shape[1]]*self.volume

    def _buffer(self):
        frames = len(self.backing) + self.sr*2
        return np.zeros(frames if len(self.inputs) == 1 else (frames, len(self.inputs)), np.float32)

    def capture_next(self):
        # Allocate on the UI thread. Publishing the buffer arms the next complete pass.
        if self.dry is not None and self.wet and self.inputs and self.input is None:
            self.input = self._buffer()

    @property
    def recorded(self):
        if self.origin is None:
            return 0
        return max(0, min(len(self.backing), self.pos-self.origin-max(0, self.delay or 0)))

    def block(self, x, out, timing, status):
        if not self.inputs:
            self.delay = 0
        elif self.delay is None:
            seconds = timing.outputBufferDacTime - timing.inputBufferAdcTime
            self.delay = round(self.sr * (max(0, min(1., seconds)) + self.trim/1000))
        self.overrun |= bool(status.input_overflow or status.output_underflow)
        length = len(self.backing)
        if self.input is not None and self.origin is None:
            self.origin = ((self.pos+length-1)//length)*length
        out.fill(0)
        offset = 0
        loop = self.dry is not None
        main = self.outputs[:-1] if loop else self.outputs
        wet_mode = self.wet
        once = loop and not self.repeat and self.input is None
        native = (tone.native is not None and out.dtype == self.backing.dtype == np.float32
                  and (x is None or x.dtype == np.float32) and (not loop or self.dry.dtype == np.float32))
        while offset < len(out):
            if once and self.pos + offset >= length:
                break
            # Drain the return after the last armed pass without starting another riff.
            if self.origin is not None and self.pos + offset >= self.origin + length:
                break
            i = (self.pos+offset) % length if loop else self.pos+offset
            count = min(len(out)-offset, length-i)
            if count <= 0:
                break
            view = out[offset:offset+count]
            target = self.volume if self.with_mix else 0.
            backing = self.mix.backing(i, count) if self.mix is not None else self.backing[i:i+count]
            send_data = None
            if loop:
                clean = self.dry[i:i+count, None]
                process = self.di_processor
                if process is not None:
                    clean = process(clean)
                if wet_mode:
                    send = self.send_gain if self.mix is None or self.mix.mine_audible() else 0.
                    prev = send if self.send_level is None else self.send_level
                    send_data = (clean, self.outputs[-1], prev, send)
                    self.send_level = send
            if native:
                tone.native.route(view, backing, main, (self.mix_gain, target),
                                  self.headroom if self.mix is not None else 1., send_data)
            else:
                if self.mix is not None:
                    backing = backing*self.headroom
                if target != self.mix_gain:
                    # Fade the backing only. The send and loop clock stay continuous.
                    gain = np.linspace(self.mix_gain, target, count, dtype=np.float32)[:, None]
                    audio.write_channels(view, main, backing*gain)
                elif target:
                    audio.write_channels(view, main, backing*target)
                if send_data is not None:
                    level = send if prev == send else np.linspace(prev, send, count, dtype=np.float32)
                    view[:, self.outputs[-1]] = clean[:, 0]*level
            self.mix_gain = target
            if loop and not wet_mode:
                # Enter Wet with the original DI attack, even in a short buffer.
                self.send_level = None
                signal = self.mix.guitar(clean) if self.mix else clean*self.take_gain
                self.add_guitar(view, main, signal)
            offset += count
        if not native and self.origin is not None:
            dest = self.pos-self.origin
            lo, hi = max(0, -dest), min(len(x), len(self.input)-dest)
            if hi > lo:
                target = self.input.reshape(len(self.input), -1)
                for i, ch in enumerate(self.inputs):
                    target[dest+lo:dest+hi, i] = x[lo:hi, ch]
        if loop and wet_mode and self.inputs:
            probe = self.probe
            if probe is not None:
                start, data = probe
                dest = self.pos-start-self.delay
                lo, hi = max(0, -dest), min(len(x), len(data)-dest)
                if hi > lo:
                    for i, ch in enumerate(self.inputs):
                        data[dest+lo:dest+hi, i] = x[lo:hi, ch]
            if self.monitor:
                returned = x[:, self.inputs]
                processor = self.processor
                if processor is not None:
                    returned = processor(returned)
                signal = self.mix.guitar(returned) if self.mix else returned*self.take_gain
                self.add_guitar(out, main, signal)
            elif self.mix:
                self.mix.channel.peak = (0., 0.)
        if native:
            save = None if self.origin is None else (self.input.reshape(len(self.input), -1), self.pos-self.origin)
            peaks = tone.native.capture(x, out, self.inputs, self.outputs, loop, save)
        else:
            wet = self.inputs if loop else self.inputs[1:]
            peaks = (float(np.max(np.abs(out[:, self.outputs[-1]] if loop else x[:, self.inputs[0]]))),
                     max((float(np.max(np.abs(x[:, c]))) for c in wet), default=0.),
                     max(float(np.max(np.abs(out[:, c]))) for c in main))
            np.clip(out, -1., 1., out=out)
        if self.wet_only:
            peaks = (0., max(peaks[:2]), peaks[2])
        self.peaks = tuple(max(p, old*.94) for p, old in zip(peaks, self.peaks))
        for i, p in enumerate(peaks):
            if p >= 1:
                self.clip_until[i] = self.pos + len(out) + self.sr
            self.clipped[i] = self.pos < self.clip_until[i]
        self.pos += len(out)
        return self.recorded >= length or (once and self.pos >= length + (max(0, self.delay) if wet_mode else 0))


def resample(samples, rate, target):
    if rate == target:
        return samples
    import soxr
    return soxr.resample(samples, rate, target)


def open_session(route, backing, song_rate, volume, trim, dry=None, send_db=-12, passes=1, *, intro=0, repeat_count=False, configure=None):
    sd = audio.driver()
    src, out = route.validate(audio.devices(refresh=True))
    if dry is None and not src:
        raise ValueError(_("Сначала выберите гитарный вход в настройках звука."))
    if dry is not None and not route.send:
        raise ValueError(_("Выберите выход Reamp Send в настройках звука."))
    rate = route.rate or out.rate
    inputs = route.record_inputs if dry is None else route.wet
    outputs = route.playback if dry is None else (*route.playback, route.send)
    ni, ins, in_map = audio.mapping(sd, src, inputs, True) if inputs else (0, (), None)
    no, outs, out_map = audio.mapping(sd, out, outputs)
    music = resample(backing, song_rate, rate)
    if dry is not None:
        signal, di_rate = dry
        dry = resample(signal, di_rate, rate)
        n = min(len(dry), len(music))
        if n < rate//10 or not np.isfinite(dry).all():
            raise ValueError(_("Проверьте файл дубля"))
        dry = dry[:n]
        music = music.window(slice(n)) if isinstance(music, render.StreamTrack) else music[:n]
    if not len(music):
        raise ValueError(_("Проверьте файл дубля"))
    intro = round(intro*rate/song_rate)
    if intro >= len(music):
        raise ValueError(_("Проверьте файл дубля"))
    if dry is not None:
        from .audio_probe import correction
        trim += correction(route, rate)
    elif passes > 1 and len(music)*passes > min(rate*600, 32_000_000):
        raise ValueError(_("Сократите фрагмент или число повторов."))
    if isinstance(music, (render.Preroll, render.StreamTrack)):
        # A full peak scan would stall the duplex start. Reserve monitor headroom
        # for a full-scale source. The DI send and recorded inputs bypass this gain.
        headroom = .89
    else:
        headroom = .89/max(.89, float(music.max()), -float(music.min()))
    music, starts, lap = cue.passes(music if configure else music*headroom, intro, passes, repeat_count)
    cap = Capture(music, rate, trim, volume, inputs=ins, outputs=outs, dry=dry, send_db=send_db)
    cap.wet_only = dry is None and not route.di
    cap.lap, cap.starts, cap.headroom = lap, starts, headroom
    if configure is not None:
        configure(cap)
        if cap.mix is not None:
            cap.mix.prime(cap.pos, dry is not None or passes > 1)

    def callback(x, output, frames, timing, status):
        before = time.perf_counter()
        done = cap.block(x, output, timing, status)
        audio.monitor.measure(before, frames, rate, status)
        if not native_stats:
            duration = int((time.perf_counter()-before)*1e9)
            cap.calls += 1
            cap.drops += int(status.input_overflow)
            cap.underruns += int(status.output_underflow)
            cap.late += int(duration*rate > frames*1e9)
            cap.max_ns = max(cap.max_ns, duration)
        if done:
            raise sd.CallbackStop

    config = dict(capture=cap, samplerate=rate, dtype="float32", blocksize=route.buffer or audio.PROFILES[route.profile][0],
                  latency=audio.stream_latency(route))
    if inputs:
        stream = audio.device_stream(sd, device=(src.index, out.index), channels=(ni, no),
                                     extra_settings=(in_map, out_map), callback=callback, **config)
    else:
        stream = audio.device_stream(sd, device=out.index, channels=no, extra_settings=out_map,
                                     callback=lambda *args: callback(None, *args), **config)
    native_stats = getattr(stream, "native_callback", None)
    try:
        stream = audio.live_stream(stream)
        stream.start()
        audio.monitor.opened(stream)
    except Exception:
        stream.close()
        raise
    return stream, cap


def log_session(cap, stream, frames):
    native = getattr(stream, "native_callback", None)
    gaps, interval = native.intervals() if hasattr(native, "intervals") else (0, 0)
    if native is not None:
        calls, late, underruns, drops, peak, errors = native.stats()
    else:
        calls, late, underruns, drops, peak, errors = cap.calls, cap.late, cap.underruns, cap.drops, cap.max_ns, 0
    logging.getLogger("countin").info(
        "%s audio engine=%s rate=%s frames=%s inputs=%d calls=%d input_overflows=%d "
        "output_underflows=%d late=%d max_ms=%.3f errors=%d gap_2x=%d max_interval_ms=%.3f",
        "Record" if cap.dry is None else "Reamp", "Rust" if native is not None else "Python",
        cap.sr, frames, len(cap.inputs), calls, drops, underruns, late, peak/1e6, errors, gaps, interval/1e6)


def record_panel(w, initial_mode):
    from datetime import datetime
    from PySide6.QtCore import Qt, QSize, QThreadPool, QObject, Slot
    from PySide6.QtGui import QColor, QShortcut, QKeySequence
    from PySide6.QtWidgets import (QWidget, QCheckBox, QLineEdit, QInputDialog, QListWidgetItem, QMessageBox, QComboBox,
                                   QHBoxLayout, QVBoxLayout, QProgressDialog, QFrame, QApplication, QSizePolicy)
    from .theme import is_dark
    from .audio_setup import configure, label
    from .gui import GlyphButton, glyph
    from .jobs import Job
    from .studio import decorate, panel, meter, row as add_row, clock, close_button, buttons
    from . import take_editor as editor, take_eq, take_mix, reamp

    track, sr = w.current, w.sr
    span = w.wave.sel or (w.loop if w.loop_on else None) or (0., track.duration)
    speed = recording_speed(w, span)
    a, b = [round(t*sr) for t in span]
    if b <= a or not track.key:
        return
    folder = songs.folder().parent/"takes"/track.key/f"{sr}-{a}-{b}"
    dialog = QFrame()
    decorate(dialog, reusable=True)
    outer = QVBoxLayout(dialog)
    outer.setSpacing(4)
    outer.setContentsMargins(4, 2, 4, 2)
    routing = QLabel(objectName="secondary", wordWrap=True, alignment=Qt.AlignRight | Qt.AlignVCenter)
    audio_button = QPushButton(_("Звук"))
    body = QHBoxLayout()
    body.setSpacing(8)
    outer.addLayout(body, 1)
    layout = QVBoxLayout()
    layout.setSpacing(6)
    body.addLayout(layout, 5)
    undo = QPushButton(_("Отменить"))
    takes = editor.TrackList(accessibleName=_("Дубли"))
    takes.setFixedWidth(210)
    takes.setUniformItemSizes(True)
    takes.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Ignored)
    takes.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    takes.setVerticalScrollMode(editor.TrackList.ScrollPerItem)
    takes.setStyleSheet("""
        QListWidget {border:0; padding:0; background:transparent;}
        QListWidget::item, QListWidget::item:selected {padding:0; background:transparent;}
        QScrollBar:vertical {background:transparent; width:10px; margin:0;}
        QScrollBar::handle:vertical {background:rgba(128,145,166,140); border-radius:4px; min-height:22px;}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {height:0;}
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {background:transparent;}
    """)
    filters = QComboBox()
    filters.addItems([_("Все дубли"), _("Текущий фрагмент"), _("Избранное")])
    star = QPushButton("☆", checkable=True, toolTip=_("Избранное"), accessibleName=_("Избранное"))
    details = QPushButton(_("Свойства"))
    bin_button = QPushButton(_("Корзина"))
    remove = QPushButton(objectName="trash", toolTip=_("Удалить дубль"), accessibleName=_("Удалить дубль"))
    trim_button = QPushButton(_("Обрезка"), checkable=True)
    options = QPushButton("…", checkable=True, toolTip=_("Настройки дубля"), accessibleName=_("Настройки дубля"))
    previews = QThreadPool(dialog)
    previews.setMaxThreadCount(1)
    dark = is_dark(QApplication.instance())
    accent, selected = ("#54bcff", "#173752") if dark else ("#0769cf", "#e2f1ff")
    dialog.setStyleSheet(dialog.styleSheet() + f"""
        QFrame#well[chosen="true"] {{background:{selected}; border-color:{accent};}}
        QFrame#well[chosen="true"] QLabel#takeTitle {{color:{accent};}}
        QLabel#takeTitle {{font-weight:650; font-size:14px;}}
        QPushButton#trash, QPushButton#preview {{border:0; padding:0; background:transparent;}}
        QPushButton#preview:hover {{background:rgba(75,155,240,40);}}
        QPushButton#trash:hover {{background:rgba(244,90,110,40);}}
        QPushButton#record:disabled {{background:rgba(185,62,83,120);}}
    """)
    track_title = QLabel(objectName="headline")
    smaller = QPushButton("−")
    larger = QPushButton("+")
    entire = QPushButton("1×")
    compare_button = QPushButton(_("Сравнить"))
    tools_button = QPushButton(_("Дубли…"))
    punch = None
    track_title.setMinimumWidth(94)
    track_title.setMinimumHeight(24)
    track_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    trash_icon = glyph("trash", QColor("#ee7986" if dark else "#b52b44"))
    remove.setIcon(trash_icon)
    remove.setFixedWidth(36)
    device = reamp.RouteLabel()
    spread = QPushButton("↔ " + _("Разнести"), checkable=True)
    swap = QPushButton("⇄", accessibleName=_("Поменять гитары местами"),
                       toolTip=_("Поменять гитары местами"), enabled=False)
    header = add_row(layout, track_title, star, remove, undo, None, filters, device, spread, swap,
                     audio_button, trim_button, options)
    header.setStretch(0, 2)
    header.setStretch(6, 5)
    track_title.setMaximumWidth(230)
    graph = QHBoxLayout()
    graph.setSpacing(6)
    layout.addLayout(graph, 3)
    labels = QFrame()
    column = QVBoxLayout(labels)
    column.setContentsMargins(0, 0, 0, 0)
    column.setSpacing(0)
    backing_label = QLabel(objectName="secondary", alignment=Qt.AlignCenter)
    backing_label.setFixedHeight(24)
    column.addWidget(backing_label)
    column.addWidget(takes, 1)
    graph.addWidget(labels)
    wave = editor.TakeWave()
    wave.setMinimumHeight(110)
    wave.writing = False
    takes.verticalScrollBar().valueChanged.connect(wave.redraw)
    graph.addWidget(wave, 1)
    info = QLabel(objectName="secondary")
    original = QPushButton(_("Оригинал"), checkable=True)
    preview = QPushButton(_("После обрезки"), checkable=True, checked=True)
    info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    transport = QHBoxLayout()
    timecode = QLabel("0:00.0", alignment=Qt.AlignCenter)
    timecode.setToolTip(_("Время дубля"))
    timecode.setStyleSheet("font-size:25px;font-weight:650")
    rate_text = QLabel(alignment=Qt.AlignCenter, objectName="secondary")
    timebox = QVBoxLayout()
    timebox.setSpacing(1)
    timebox.addWidget(timecode)
    timebox.addWidget(rate_text)
    transport.addLayout(timebox, 1)
    transport.addStrut(52)
    keys = QHBoxLayout()
    keys.setSpacing(8)
    transport.addLayout(keys)

    def control(kind, text, width=42):
        role = {"play":"go", "record":"record"}.get(kind, "transport")
        button = GlyphButton(objectName=role, toolTip=text, accessibleName=text)
        button.setStyleSheet(f"QPushButton {{border-radius:{width//2}px; padding:0; min-width:{width}px;"
                             f" max-width:{width}px; min-height:{width}px; max-height:{width}px;}}")
        button.setFixedSize(width, width)
        button.setCursor(Qt.PointingHandCursor)
        button.setIconSize(QSize(26, 26))
        button.ink = QColor("white") if kind=="record" else (
            dialog.palette().base().color() if kind=="play" else dialog.palette().text().color())
        button.setIcon(glyph(kind, button.ink, 26))
        keys.addWidget(button, 0, Qt.AlignCenter)
        return button

    home = control("start", _("В начало"))
    stop = control("stop", _("Стоп"))
    playback = control("play", _("Играть"), 52)
    rec = control("record", _("Записать DI"), 48)
    repeat = control("loop", _("Цикл"))
    repeat.setCheckable(True)
    modes = QHBoxLayout()
    modes.setSpacing(6)
    transport.addLayout(modes, 1)
    di = QPushButton("DI", checkable=True, checked=True)
    wet = QPushButton("Wet", checkable=True)
    listen = QPushButton(_("С миксом"), checkable=True, checked=True)
    recorded = QPushButton(_("Запись Wet"), checkable=True)
    modes.addStretch()
    click_only = QPushButton(_("Только метроном"), checkable=True)
    click_only.setToolTip(_("Записывать под клик и отсчёт без песни"))
    for button in (di, wet, recorded, listen, click_only):
        modes.addWidget(button)
    auto = QPushButton(_("Авто"), checkable=True)
    pad = QComboBox()
    for sec in (0, .5, 1, 2):
        pad.addItem(_("{n} с", n=f"{sec:g}"), sec)
    pad.setCurrentIndex(2)
    reset = QPushButton(_("Сбросить"))
    apply = QPushButton(_("Применить"), objectName="go")
    apply.setToolTip(_("Сохранить границы дубля без изменения исходного WAV."))
    edit_box = QFrame()
    edit_row = QHBoxLayout(edit_box)
    edit_row.setContentsMargins(0, 0, 0, 0)
    for widget in (info, original, preview, auto, pad, reset, apply):
        edit_row.addWidget(widget, int(widget is info))
    layout.addWidget(edit_box)
    edit_box.hide()
    layout.addLayout(transport)
    auto.setToolTip(_("Тишина по краям"))
    pad.setToolTip(_("Оставить с каждой стороны"))
    meters = []
    meter_box = QWidget()
    meter_row = QHBoxLayout(meter_box)
    meter_row.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(meter_box)
    for text in ("DI", "Wet", "Out"):
        peak = meter(7)
        reading = QLabel("−∞ dB", minimumWidth=58)
        name = QLabel(text)
        meter_row.addWidget(name)
        meter_row.addWidget(peak, 1)
        meter_row.addWidget(reading)
        meters.append((name, peak, reading))
    trim = QSpinBox(minimum=-250, maximum=250, suffix=" ms")
    volume = QSpinBox(minimum=-40, maximum=12, suffix=" dB")
    send_gain = QSpinBox(minimum=-60, maximum=0, value=-12, suffix=" dB")
    send_label = QLabel("Send")
    pass_label = QLabel(_("Повторы записи"))
    each = QCheckBox(_("Отсчёт перед каждым кругом"))
    each.setChecked(w.loop_count_a.isChecked())
    each.toggled.connect(w.loop_count_a.setChecked)
    w.loop_count_a.toggled.connect(each.setChecked)
    reamping = False
    latency = QLabel(_("Поправка задержки"))
    take_level = QLabel(_("Громкость дубля"))
    capture_button = QPushButton(_("Сохранить результат"))
    passes = QSpinBox(minimum=1, maximum=32, value=1)
    apply_eq = QCheckBox(_("Применить эквалайзер при экспорте WAV"))
    status = QLabel()
    status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    status.setMinimumWidth(60)
    export = QPushButton(_("Экспорт WAV"))
    extras = QFrame()
    extra = QVBoxLayout(extras)
    extra.setContentsMargins(0, 0, 0, 0)
    extra.setSpacing(3)
    add_row(extra, latency, trim, send_label, send_gain, pass_label, passes, each, None, take_level, volume)
    add_row(extra, details, bin_button, compare_button, tools_button, None, apply_eq, export)
    layout.addWidget(extras)
    extras.hide()
    footer = add_row(layout, routing, status, capture_button, smaller, entire, larger)
    footer.setStretch(1, 1)
    routing.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    routing.setWordWrap(False)
    routing.setMinimumWidth(140)
    footer.setStretch(0, 2)
    status.setMinimumHeight(22)
    for button in dialog.findChildren(QPushButton):
        if not isinstance(button, GlyphButton):
            button.setStyleSheet("QPushButton { padding:3px 9px; border-radius:12px; }")
    for button in dialog.findChildren(QPushButton):
        button.setAutoDefault(False)

    def update_audio():
        scene = deck.scene
        scene.vocal_eq = eq.curve("vocals")
        wet_playback = recorded.isChecked() or (wet.isChecked() and (not reamping or eq.monitor.isChecked()))
        scene.correction = 10**(eq.gain/20) if wet_playback and eq.match_level.isChecked() and "wet" not in eq.bypassed else 1.
        if capture is not None and capture.dry is not None:
            cap = capture
            cap.di_processor = eq.processor(cap.sr, 1, "di", cap.di_processor)
            cap.monitor = eq.monitor.isChecked() and bool(cap.inputs)
            cap.processor = eq.processor(cap.sr, len(cap.inputs), previous=cap.processor) if cap.monitor else None
        elif audition is not None:
            samples = player.src[1]["studio"][1]
            previous_wet, previous = player.voice
            channels = player.signal(samples, wet_playback).shape[1]
            processor = eq.processor(sr, channels, "wet" if wet_playback else "di",
                                     previous if previous_wet == wet_playback else None)
            player.select_voice(wet_playback, processor)

    eq = take_eq.GuitarEQ(w, update_audio, lambda: auto_match())
    eq.hide()
    stream = capture = None
    timer = QTimer(dialog, interval=60, objectName="takeTransport")
    player = take_mix.TakePlayer()
    channel = take_mix.TakeChannel()
    strip, meter_take, clear_mix, exclusive_mix = take_mix.strip(w, channel, volume, eq)
    deck = reamp.ReampDeck(channel, strip, volume)
    match = QPushButton("Guitar Match", checkable=True, autoDefault=False)
    expand = QPushButton("⛶", accessibleName=_("Развернуть спектр"), checkable=True, autoDefault=False)
    expand.setFixedWidth(34)
    tools = QHBoxLayout()
    tools.addWidget(deck, 1)
    tools.addWidget(match)
    tools.addWidget(expand)
    layout.insertLayout(1, tools)
    graph.insertWidget(0, deck.controls)
    graph.addWidget(deck.pan_strip)
    graph.addWidget(eq, 3)
    graph.setStretchFactor(wave, 4)

    def show_match():
        opened = reamping and match.isChecked()
        expanded = opened and expand.isChecked()
        eq.setVisible(opened)
        wave.setVisible(not expanded)
        expand.setVisible(opened)
        expand.setText("↙" if expanded else "⛶")
        expand.setToolTip(_("Вернуть дорожки") if expanded else _("Развернуть спектр"))
        expand.setAccessibleName(expand.toolTip())

    def toggle_match(opened):
        if not opened:
            expand.setChecked(False)
        show_match()

    match.toggled.connect(toggle_match)
    expand.toggled.connect(show_match)
    deck.changed.connect(wave.redraw)
    output_title = QLabel(_("Слушать через"), objectName="secondary")
    for j, widget in enumerate((output_title, eq.direct, eq.monitor)):
        footer.insertWidget(j, widget)
    dialog.setStyleSheet(dialog.styleSheet() + """
        QPushButton#mute, QPushButton#solo {padding:0; min-height:22px; border-radius:12px;}
        QPushButton#mute:checked {background:#ff8793; color:#281821}
        QPushButton#solo:checked {background:#ffcd6b; color:#251e11}
    """)
    for button in (deck.findChildren(QPushButton)+eq.findChildren(QPushButton)+[eq.direct, eq.monitor, match, expand]):
        button.setAutoDefault(False)
        if button.objectName() not in ("mute", "solo"):
            button.setStyleSheet("QPushButton {padding:3px 8px; border-radius:12px;}")
    for button in deck.compare.values():
        button.setStyleSheet("QPushButton {padding:3px 9px;border-radius:12px;}"
                             "QPushButton:checked {background:#51d9bc;color:#092022;border-color:#51d9bc;}")
    studio_visible = False

    def show_channel(shown):
        nonlocal studio_visible
        studio_visible = shown
        if not shown:
            spread.setChecked(False)
        strip.setVisible(shown and clip is not None)

    def clear_peaks():
        meter_take.clear()
        channel.peak = (0., 0.)
        for indicator in w.meters.values():
            indicator.clear()
    backing = backing_key = None
    converted = {}
    take_state = record_state = {}
    take_clock = record_clock = None
    live_pass = -1
    route = audio.Route.load()
    clip = None
    audition = None
    region = saved = (0, 0)
    group = folder.parent
    passage = (a, b)
    pending = None
    autoplay = detect_next = False
    history = []
    edits = (original, preview, auto, pad, reset, apply)
    stopped = (home, playback, repeat, export, di, listen, trim_button, *edits)
    position = 0
    start_offset = 0.
    take_speed = speed
    offset = 0.
    mini_play = glyph("play", QColor(accent))
    mini_pause = glyph("pause", QColor(accent))

    def play_card(item):
        nonlocal autoplay
        if w.play_start is not None or w.want_play:
            w._stop()
        if takes.currentItem() == item and audition is not None:
            pause()
            return
        takes.setCurrentItem(item)
        autoplay = clip is None
        if clip is not None:
            play()

    def update_tracks():
        multiple = sum(not takes.item(i).isHidden() for i in range(takes.count())) > 1
        multiple = multiple and not (stream is not None and capture.dry is None)
        deck.setVisible(reamping)
        deck.controls.setVisible(reamping)
        deck.pan_strip.setVisible(reamping)
        wave.deck = deck if reamping else None
        sidebar = reamping and multiple
        labels.setVisible(sidebar or multiple)
        wave.tracks = takes if multiple and not reamping else None
        filters.setVisible(takes.count() > 1 or filters.currentIndex() != 0)
        star.setVisible((sidebar or not multiple) and takes.currentItem() is not None)
        remove.setVisible((sidebar or not multiple) and takes.currentItem() is not None)
        wave.setMinimumHeight(166 if reamping else 150 if multiple and not options.isChecked() else 110)
        if sidebar or multiple:
            takes.fit_rows()
        wave.redraw()

    def update_cards():
        track_title.setText(_("Новая запись"))
        track_title.setToolTip("")
        for i in range(takes.count()):
            item = takes.item(i)
            card = takes.itemWidget(item)
            if card is None:
                continue
            active = item == takes.currentItem()
            name = card.meta.get("name") or f"{_('Дубль')} {i+1:02d}"
            card.name.setText(card.name.fontMetrics().elidedText(name, Qt.ElideRight, 132 if reamping else 86))
            card.thumb.setVisible(reamping)
            for action in (card.listen, card.fav, card.trash):
                action.setVisible(not reamping)
            card.fav.setChecked(bool(card.meta.get("star")))
            card.fav.setText("★" if card.fav.isChecked() else "☆")
            item.setToolTip(name+"\n"+card.meta.get("comment", "")+"\n"+str(item.data(Qt.UserRole)))
            if active:
                star.setChecked(card.fav.isChecked())
                star.setText(card.fav.text())
                suffix = f"  ·  {card.kind}"
                metrics = track_title.fontMetrics()
                room = track_title.maximumWidth() - metrics.horizontalAdvance(suffix)
                track_title.setText(metrics.elidedText(name, Qt.ElideRight, room) + suffix)
                track_title.setToolTip(item.toolTip())
            if card.property("chosen") != active:
                card.setProperty("chosen", active)
                for widget in (card, card.name):
                    widget.style().unpolish(widget)
                    widget.style().polish(widget)
                    widget.update()
        update_tracks()

    def metadata(path):
        stamp = datetime.fromtimestamp(path.stat().st_mtime)
        return stamp, sf.info(path), editor.timing(path)[0], editor.notes(path)

    def append_take(path, select=True, details=None):
        try:
            stamp, meta, pct, notes = details or metadata(path)
        except (OSError, ValueError, RuntimeError):
            return
        kind = "Wet" if editor.wet_only(path) else "DI + Wet" if meta.channels > 1 else "DI"
        item = QListWidgetItem()
        item.setData(Qt.UserRole, path)
        detail = f"{stamp:%d.%m  %H:%M:%S}  ·  {clock(meta.duration)}  ·  {pct}%"
        item.setData(Qt.AccessibleTextRole, f"{kind} {detail}")
        item.setToolTip(str(path))
        item.setSizeHint(takes.item(0).sizeHint() if takes.count() else QSize(0, 48))
        card = QFrame(objectName="well")
        card.setCursor(Qt.PointingHandCursor)
        card.kind = kind
        card.meta = notes
        card.has_wet = kind != "DI"
        try:
            left, _right = editor.passage(path, sr, len(w.pcm))
            card.preview = editor.TrackPreview(card, path, previews, len(w.pcm)/sr, meta.duration, left/sr)
            card.preview.changed.connect(wave.redraw)
        except (TypeError, ValueError, KeyError):
            card.preview = None
        box = QHBoxLayout(card)
        box.setContentsMargins(6, 2, 4, 2)
        box.setSpacing(2)
        card.name = QLabel(objectName="takeTitle")
        card.listen = QPushButton(objectName="preview", toolTip=_("Играть"), accessibleName=_("Играть"),
                                  autoDefault=False, icon=mini_play)
        card.listen.clicked.connect(lambda: play_card(item))
        card.fav = QPushButton("☆", objectName="preview", checkable=True, accessibleName=_("Избранное"),
                               autoDefault=False, toolTip=_("Избранное"))
        card.fav.clicked.connect(lambda on: edit_info(True, item, on))
        card.trash = trash = QPushButton(objectName="trash", toolTip=_("Удалить дубль"), accessibleName=_("Удалить дубль"),
                             autoDefault=False, icon=trash_icon)
        trash.clicked.connect(lambda: delete_take(item))
        box.addWidget(card.listen)
        text = QVBoxLayout()
        text.setSpacing(0)
        box.addLayout(text, 1)
        card.name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        text.addWidget(card.name)
        card.thumb = editor.TakeThumbnail(card.preview)
        text.addWidget(card.thumb, 1)
        text.addWidget(QLabel(f"{clock(meta.duration)} · {pct}%", objectName="secondary"))
        for button in (card.listen, card.fav, trash):
            button.setFixedSize(28, 32)
        box.addWidget(card.fav)
        box.addWidget(trash)
        takes.addItem(item)
        takes.setItemWidget(item, card)
        if select:
            filters.setCurrentIndex(0)
            takes.setCurrentItem(item)
            takes.scrollToItem(item)

    def record_title():
        return _("Записать {signal}", signal=route.record_label)

    def show_route():
        text = _("Запись отключена")
        if route.input:
            text = f"{route.input.split(' · ')[-1]}  ·  DI {route.di or '—'}  ·  Wet {label(route.wet) or '—'}"
        routing.setText(f"{text}  ·  Out {label(route.playback)}  ·  Send {route.send or '—'}")
        routing.setToolTip(f"{route.input} → {route.output}")
        output = route.output.split(" · ")[-1] or _("Системный выход")
        device.describe(output, f"DI {route.di or '—'}  ·  Send {route.send or '—'}  ·  Wet {label(route.wet) or '—'}  ·  Out {label(route.playback)}")
        audio_button.setToolTip(routing.text())
        capture_button.setToolTip(_("Сохранить следующий полный круг Wet вместе с DI в новом дубле.")
                                  if route.wet else _("Для сохранения результата выберите Wet Return в настройках звука."))
        rec.setToolTip(f"{record_title()}  ·  {speed}%")

    def match_blocker():
        if clip is None:
            return _("Выберите дубль для сравнения.")
        if (w._full_stems() or {}).get("guitar") is None:
            return _("Нет оригинальной гитары. Подготовьте дорожки в микшере.")
        if not recorded.isChecked():
            if di.isChecked() and recorded.isEnabled():
                return _("DI без обработки. Выберите «Запись Wet».")
            if not (route.send and route.input and route.wet):
                return _("Нет Wet. Откройте «Звук» и задайте Send и Wet Return.")
            if not wet.isChecked():
                return _("DI без обработки. Выберите Wet · USB.")

        if eq.key != "wet":
            return _("Для подбора выберите канал Wet в EQ.")
        return ""

    def auto_match():
        if not reamping or match_blocker() or eq.job is not None:
            return
        guitar = w._full_stems()["guitar"]
        deck.choose("mine")
        lo, hi = interval()
        if recorded.isChecked():
            n = min(hi-lo, wave.rate*8)
            eq.analyse(player.signal(clip[lo:lo+n], True), wave.rate, guitar, sr, take_clock,
                       passage, take_state.get("semis", 0), offset+lo/wave.rate, 0, hi-lo)
            return
        if capture is None:
            start(True, after=auto_match)
            return
        cap = capture
        if not cap.wet or not cap.inputs or cap.input is not None:
            return
        first = cap.pos + cap.sr//8
        n = min(cap.lap, cap.sr*8)
        if not cap.repeat:
            n = min(n, cap.lap-first)
        if n < cap.sr//5:
            eq.set_note(_("Включите цикл и повторите подбор."))
            return
        eq.cancel()
        cap.probe = first, np.zeros((n, len(cap.inputs)), np.float32)
        eq.set_note(_("Слушаю возврат Wet…"))
        refresh()

    def collect_probe(cap):
        if cap.probe is None:
            return
        first, data = cap.probe
        if cap.pos < first+len(data)+(cap.delay or 0):
            return
        cap.probe = None
        refresh()
        guitar = (w._full_stems() or {}).get("guitar")
        if guitar is not None:
            eq.analyse(data, cap.sr, guitar, sr, take_clock, passage, take_state.get("semis", 0),
                       start_offset, first % cap.lap, cap.lap)
        else:
            eq.set_note(_("Сначала подготовьте дорожки в микшере."))

    def interval():
        return wave.span if wave.preview else (0, wave.frames)

    def update_clock():
        lo, hi = interval()
        timecode.setText(clock(max(0, position-lo)/wave.rate))
        rate_text.setText(_("Дубль") + f"  ·  {clock((hi-lo)/wave.rate)}  ·  {take_speed}%")
        wave.follow(position)
        if clip is not None:
            left, right = wave.span
            info.setText(f"{clock(left/wave.rate)}  –  {clock(right/wave.rate)}    ·    "
                         + _("Убрать по краям: {a} / {b}", a=clock(left/wave.rate), b=clock((wave.frames-right)/wave.rate)))
        else:
            info.setText(f"{clock(a/sr)}  –  {clock(b/sr)}  ·  {speed}%")

    def set_spread(pan):
        channel.spread = pan
        w.pans["guitar"].preview(-pan if pan else None)
        strip.controls[2].preview(pan or None)
        swap.setEnabled(bool(pan))
        if audition is not None and player._control:
            player._control.publish()

    spread.toggled.connect(lambda enabled: set_spread(70 if enabled else 0))
    swap.clicked.connect(lambda: set_spread(-channel.spread))
    for knob in (w.pans["guitar"], strip.controls[2]):
        knob.end_preview.connect(spread.toggle)

    def sync_spread():
        reason = ""
        if len(route.playback) != 2 or w.pcm is None or w.pcm.shape[1] != 2:
            reason = _("Для разнесения гитар выберите стереовыход.")
        elif reamping or stream is not None or clip is None or not wet.isChecked() or not listen.isChecked():
            reason = _("Выберите записанный Wet и включите «С миксом».")
        elif "guitar" not in (w._full_stems() or {}):
            reason = _("Нет оригинальной гитары. Подготовьте дорожки в микшере.")
        elif audition is not None and "guitar" not in player.src[1]["studio"][0].stems:
            reason = _("Дорожки готовы. Остановите и снова запустите дубль, чтобы разнести гитары.")
        elif (w.player.original or w.player.solo or channel.solo or channel.muted
              or not w.player.gains.get("guitar", 1.)):
            reason = _("Выберите B · Микс, включите обе гитары и отключите соло на всех дорожках.")
        if reason:
            spread.setChecked(False)
        spread.setEnabled(not reason)
        spread.setToolTip(reason or _("Разнести гитары на 70%. Повторное нажатие вернёт прежнюю панораму."))

    def refresh():
        sync_spread()
        busy = stream is not None
        writing = busy and capture.dry is None
        show_channel(studio_visible)
        strip.setEnabled(not writing)
        if writing != wave.writing:
            wave.writing = writing
            update_tracks()
        remove.setEnabled(not busy and takes.currentItem() is not None)
        undo.setVisible(bool(history))
        if writing or clip is None:
            trim_button.setChecked(False)
        if writing:
            channel.peak = (0., 0.)
        valid = clip is not None and not busy
        for widget in stopped:
            widget.setEnabled(valid)
        for widget in (audio_button, trim, takes, send_gain, volume, apply_eq, filters, bin_button, passes):
            widget.setEnabled(not busy)
        for button in (star, details, compare_button, tools_button, smaller, larger, entire):
            button.setEnabled(valid)
        rec.setEnabled(writing or (bool(route.input) and not busy and pending is None))
        rec.setIcon(glyph("stop" if writing else "record", rec.ink, 26))
        rec.setToolTip(_("Стоп") if writing else record_title())
        rec.setAccessibleName(rec.toolTip())
        each.setEnabled(not busy)
        wave.setEnabled(valid)
        live = busy and not writing
        armed = live and capture.input is not None
        stored = clip is not None and (player.wet_only or clip.shape[1] > 1)
        paired = stored and not player.wet_only
        backing_label.setFixedHeight(56 if paired else 24)
        backing_label.setText(("DI" if wet.isChecked() else "Wet") if paired else "")
        if player.wet_only:
            di.setEnabled(False)
            compare_button.setEnabled(False)
        if live:
            for button in (di, repeat, playback, listen, volume):
                button.setEnabled(not armed or button in (listen, volume))
        wet.setEnabled((valid or live) and not armed and (bool(route.send) and not player.wet_only if reamping else stored))
        recorded.setVisible(reamping and stored)
        recorded.setEnabled(valid and stored)
        if live and capture.probe is not None and match_blocker():
            capture.probe = None
            eq.set_note()
        probing = live and capture.probe is not None
        for widget in (deck, deck.controls, deck.pan_strip):
            widget.setEnabled((valid or live) and not armed and not probing)
        click_only.setEnabled(not busy and audition is None)
        wet_lane = stored and (recorded.isChecked() or (not reamping and wet.isChecked()))
        if wave.wet != wet_lane:
            wave.wet = wet_lane
            wave.redraw()
        eq.setEnabled(reamping and (valid or live) and not armed)
        direct_wet = reamping and wet.isChecked() and not eq.monitor.isChecked()
        eq.monitor.setEnabled(wet.isChecked() and bool(route.wet) and not armed)
        eq.direct.setEnabled(eq.monitor.isEnabled())
        deck.monitoring(direct_wet, len(route.playback) == 2)
        eq.direct_wet = direct_wet
        available = {"di": not recorded.isChecked(), "vocals": "vocals" in (w._full_stems() or {}),
                     "wet": not di.isChecked()}
        for key, enabled in available.items():
            eq.channel.model().item(eq.channel.findData(key)).setEnabled(enabled)
        if not available[eq.key] and (live or valid):
            eq.choose("di" if di.isChecked() else "wet")
        blocker = match_blocker() if reamping else ""
        if blocker and eq.job is not None:
            eq.cancel()
            eq.set_note()
        eq.match_ready = reamping and not blocker and not armed and not probing
        eq.sync()
        if reamping:
            wet.setText("Wet · USB")
            listen.hide()
            click_only.hide()
        else:
            wet.setText("Wet")
            click_only.show()
            listen.show()
        for widget in (output_title, eq.direct, eq.monitor):
            widget.setVisible(reamping)
        routing.setVisible(not reamping)
        device.setVisible(reamping)

        if reamping:
            source = _("Запись Wet") if recorded.isChecked() else "Wet · USB"
            hint = blocker or _("{source} ↔ гитара песни. EQ меняет только Wet.", source=source)
            if direct_wet and not blocker:
                hint = _("Wet · USB: Match анализирует возврат. Для прослушивания EQ отключите прямой мониторинг и выберите Count-In.")
            if armed:
                hint = _("Дождитесь окончания записи Wet.")
            elif probing:
                hint = _("Слушаю возврат Wet…")
            elif eq.job is not None:
                hint = _("Сравниваю с гитарой песни…")
            eq.hint.setText(hint)
            eq.hint.setVisible(not eq.note.text() or bool(blocker))
            eq.listen_eq.setVisible(direct_wet and not blocker and not armed and not probing
                                    and eq.job is None and eq.levels is not None)
            eq.auto.setToolTip(hint)
            export.setEnabled(valid and not wet.isChecked())
        wet.setToolTip(_("Wet — USB Input {send} на Cortex. После остановки верните In 1.", send=route.send)
                       if reamping and "quad cortex" in route.output.casefold() else "")
        export.setToolTip(_("Сначала сохраните Wet и выберите «Запись Wet».") if reamping and wet.isChecked() else "")
        undo.setEnabled(bool(history) and not busy)
        undo.setToolTip(_("Вернуть удалённый дубль") if history and history[-1][1] is None else _("Отменить"))
        apply_eq.setVisible(reamping or bool(w.player.eq) or recorded.isChecked() or (not reamping and wet.isChecked()))
        apply_eq.setEnabled(not busy and (listen.isChecked() or recorded.isChecked() or (not reamping and wet.isChecked())))
        can_capture()
        playing = audition is not None or live
        stop.setEnabled(busy or playing or position != interval()[0])
        playback.setIcon(glyph("pause" if playing else "play", playback.ink, 26))
        text = _("Пауза") if playing else _("Играть")
        playback.setToolTip(text)
        playback.setAccessibleName(text)
        if takes.currentItem():
            card = takes.itemWidget(takes.currentItem())
            card.listen.setIcon(mini_pause if playing else mini_play)
            card.listen.setAccessibleName(text)
            card.listen.setToolTip(text)
            card.listen.setEnabled(not busy)
        original.setChecked(not wave.preview)
        preview.setChecked(wave.preview)
        if not busy:
            update_clock()
        if w.take_panel is dialog:
            w._sync_transport_loop()

    def pause(*, keep_cursor=False):
        nonlocal audition, position, autoplay
        autoplay = False
        if audition is not None:
            position = min(interval()[1], interval()[0]+round(player.position()*wave.rate))
            timer.stop()
            player.stop()
            clear_peaks()
            audition = None
            if not keep_cursor:
                reset_cursor()
        refresh()

    def select_take(current=None, previous=None):
        nonlocal clip, position, take_speed, offset, pending, autoplay, detect_next, loader
        cancel_prepare()
        spread.setChecked(False)
        deck.spread.setChecked(False)
        if loader is not None:
            loader.deleteLater()
            loader = None
        if pending is not None:
            pending.cancelled.set()
            pending = None
        autoplay = detect_next = False
        eq.load(None)
        if previous and (card := takes.itemWidget(previous)):
            card.listen.setIcon(mini_play)
            card.listen.setAccessibleName(_("Играть"))
            card.listen.setToolTip(_("Играть"))
        if audition is not None:
            pause()
        update_cards()
        item = takes.currentItem()
        clip = None
        take_speed, offset = speed, 0.
        wave.reference = None
        wave.load(None, 1, (0, 0))
        position = 0
        status.clear()
        auto.setChecked(False)
        wave.preview = True
        if item:
            path = item.data(Qt.UserRole)
            beats = w.wave.beats if w.wave.beats is not None else ()
            pending = Job(partial(editor.read_clip, reference=reamping or initial_mode == "reamp"), path, w.pcm, sr, tuple(beats),
                          mixer(w._full_stems() or {}, w.player.eq), True)
            # A queued result from a cancelled read can outlive its Qt sender.
            loader = Loader(dialog)
            pending.signals.done.connect(loader.loaded)
            pending.signals.failed.connect(loader.failed)
            status.setText(_("Загрузка…"))
            QThreadPool.globalInstance().start(pending)
        refresh()

    class Loader(QObject):
        @Slot(object)
        def loaded(self, result):
            nonlocal take_clock, take_state
            nonlocal pending, clip, saved, region, take_speed, offset, position, passage, autoplay, detect_next
            if pending is None or self is not loader:
                return
            pending = None
            result, wave.reference, spectra = result
            if reamping and wave.reference is None and "guitar" in (w._full_stems() or {}):
                select_take()
                return
            deck.available(wave.reference is not None)
            clip, rate, take_speed, offset, region, saved, lanes, grid, passage = result
            player.wet_only = editor.wet_only(takes.currentItem().data(Qt.UserRole))
            take_state = editor.notes(takes.currentItem().data(Qt.UserRole)).get("timeline", {})
            take_clock = cue.mapping(len(w.pcm)/sr, take_speed, take_state)
            wave.clock = take_clock
            wave.origin = take_clock.output_at(passage[0]/sr)+offset
            wave.load(clip, rate, saved, lanes, grid)
            position = saved[0]
            eq.load(takes.currentItem().data(Qt.UserRole))
            if eq.target is None:
                eq.target = spectra[0]
            if eq.levels is None:
                eq.preview = spectra[1]
            stored = player.wet_only or clip.shape[1] > 1
            eq.choose("wet" if stored or (reamping and route.send) else "di")
            apply_eq.setChecked(False)
            recorded.setChecked(reamping and stored)
            wet.setChecked(not recorded.isChecked() and (bool(route.send) if reamping else stored))
            di.setChecked(not wet.isChecked() and not recorded.isChecked())
            if status.text() == _("Загрузка…"):
                status.clear()
            refresh()
            if detect_next:
                detect_next = False
                detect()
            if autoplay:
                autoplay = False
                play()

        @Slot(str)
        def failed(self, message):
            nonlocal pending
            if pending is not None and self is loader:
                pending = None
                status.setText(message)
                refresh()

    loader = None

    def change_range(bounds=None, automatic=False):
        nonlocal position
        pause()
        wave.preview = True
        if bounds is not None:
            wave.span = bounds
        auto.setChecked(automatic)
        position = wave.span[0]
        refresh()

    def detect():
        change_range(editor.padded(region, wave.frames, wave.rate, pad.currentData()), True)

    def use_original(on):
        nonlocal position
        pause()
        wave.preview = not on
        position = interval()[0]
        refresh()

    def save_range():
        nonlocal saved
        pause()
        path = takes.currentItem().data(Qt.UserRole)
        try:
            editor.commit(path, wave.span)
        except OSError as exc:
            status.setText(str(exc))
            return
        if saved != wave.span:
            history.append((path, saved))
        saved = wave.span
        use_original(False)
        status.setText(_("Границы сохранены"))

    def delete_take(item):
        if stream is not None:
            return
        pause()
        path = item.data(Qt.UserRole)
        try:
            history.append((editor.move_take(path), None))
        except OSError as exc:
            status.setText(str(exc))
            return
        takes.takeItem(takes.row(item))
        update_cards()
        refresh()
        status.setText(_("Дубль удалён"))

    def revert():
        if not history:
            return
        pause()
        path, span = history[-1]
        try:
            if span is None:
                append_take(editor.move_take(path, restore=True))
            else:
                editor.commit(path, span)
                for i in range(takes.count()):
                    if takes.item(i).data(Qt.UserRole) == path:
                        takes.setCurrentRow(i)
                        select_take()
                        break
        except OSError as exc:
            status.setText(str(exc))
            return
        history.pop()
        status.clear()
        refresh()

    def edit_route():
        nonlocal route
        pause()
        configure(w, dialog)
        route = audio.Route.load()
        eq.monitor.setChecked(False)
        if reamping and wet.isChecked() and not route.send:
            compare(False)
        show_route()
        refresh()

    def mixer(st, eq):
        source = {k:(v,0) for k,v in st.items()}
        # Render once. Audition plays the resulting stereo file at unity.
        renderer = Player()
        renderer.sr = sr
        renderer.eq, renderer.gains, renderer.pans = eq, w.player.gains, w.player.pans
        renderer.solo = w.player.solo.copy()
        renderer.click_pan = w.player.click_pan
        if w.player.suppress_lead and w.lead_estimate and w.lead_estimate[0] is st.get("guitar"):
            renderer.suppress_lead = True
            renderer.lead = (w.lead_estimate[1], 0, st["guitar"])
        return renderer, source

    preparation = warming = None
    prefetch = QTimer(dialog, singleShot=True, interval=180)

    def cancel_warmup():
        nonlocal warming
        prefetch.stop()
        if warming is not None:
            warming.job.cancelled.set()
            warming.deleteLater()
            warming = None

    def record_span():
        selection = w.wave.sel or (w.loop if w.loop_on else None) or (0., track.duration)
        return selection, max(0, round(selection[0]*sr)), min(len(w.pcm), round(selection[1]*sr))

    def warm_record():
        if (w.current is not track or w._take_mode != "record" or w.pcm is None or
                w.play_start is not None or w.want_play or dialog.busy() or preparation is not None):
            return
        settings = w._playback_settings()
        if click_only.isChecked() or not route.input or (w._needs_parts(settings) and not w._full_stems()):
            cancel_warmup()
            return
        _, left, right = record_span()
        if left < right:
            try:
                prepare(w.speed, (left, right), None, settings, warm=True)
            except (ValueError, RuntimeError):
                # Device availability is checked again on the explicit Record action.
                cancel_warmup()

    prefetch.timeout.connect(warm_record)
    click_only.toggled.connect(lambda: prefetch.start())

    def cancel_prepare():
        nonlocal preparation, autoplay
        autoplay = False
        if preparation is not None:
            preparation.job.cancelled.set()
            preparation.deleteLater()
            preparation = None
            w.status_stack.setCurrentWidget(w.status)
            dialog.setEnabled(True)

    class Preparation(QObject):
        def __init__(self, job, key, resume):
            super().__init__(dialog)
            self.job, self.key, self.resume = job, key, resume
            job.signals.done.connect(self.ready)
            job.signals.failed.connect(self.failed)
            QTimer.singleShot(150, self, self.show_progress)

        def show_progress(self):
            if self is preparation:
                w.backing_caption.setText(_("Минусовка · скорость {pct}%", pct=self.key[0]))
                w.status_stack.setCurrentIndex(1)

        @Slot(object)
        def ready(self, result):
            nonlocal backing, backing_key
            if self is warming:
                cancel_warmup()
                if w.current is track:
                    backing, backing_key = result[0], self.key
                return
            if self is not preparation:
                return
            cancel_prepare()
            if w.current is not track or w.play_start is not None or w.want_play:
                return
            backing, rendered = result
            backing_key = self.key
            self.resume(rendered)

        @Slot(str)
        def failed(self, message):
            if self is warming:
                cancel_warmup()
            elif self is preparation:
                cancel_prepare()
                status.setText(message)

    def prepare(pct, bounds, resume, recording=None, *, warm=False, usb=None):
        from .preview import stretch_preview, audio_key, playback_entry, audible_edits
        from .core import playback_cache
        from .core.timeline import fade_tracks
        nonlocal backing, backing_key, preparation, warming
        settings = recording or w.settings()
        st = w._full_stems() or {}
        metro_record = recording is not None and click_only.isChecked()
        if not metro_record and w._needs_parts(settings) and not st:
            w._request_parts()
            raise ValueError(_("Сначала подготовьте дорожки в микшере."))
        pcm = w.pcm
        state = cue.snapshot(track, settings) if warm else record_state if recording else take_state
        timeline = cue.mapping(len(pcm)/sr, pct, state) if warm else record_clock if recording else take_clock
        rate = sr
        if recording:
            pct = round(timeline.rate_at(bounds[0]/sr)*100)
            rate = route.rate or next((d.rate for d in audio.devices(refresh=False) if d.key == route.output), sr)
        cache, memo = w.stem_cache, w.preview_audio
        edits = audible_edits(track, settings) if recording else ()
        preview_key = audio_key(pcm, cache, None, sr, *bounds, settings, edits, track.fade_key)
        lead = w.lead_estimate
        lead = lead[1] if lead and lead[0] is st.get("guitar") else None
        fades = track.fades
        key = (pct, bounds, state, id(pcm), tuple((k, id(v)) for k, v in st.items()), id(lead), metro_record, fades, rate)
        cached = backing if backing_key == key else None
        # Only device monitoring streams. A WAV export reads the selected range in full.
        realtime = warm or resume is not None
        single = passes.value() == 1
        cursor = 0. if recording else max(0., (position-interval()[0])/wave.rate)
        if cached and isinstance(cached[0], render.StreamTrack):
            batch = cached[0].batch
            if batch.ready < min(len(cached[0]), round((cursor+.25)*rate)):
                cached = None
        if warming is not None and warming.key == key and recording:
            if not warm:
                # Join the running render. Build the click track with the settings at button press.
                cancel_prepare()
                preparation, warming = warming, None
                preparation.resume = lambda _: prepare(pct, bounds, resume, recording)
                preparation.show_progress()
                dialog.setEnabled(False)
            return None
        cancel_warmup()
        if cached is not None and not usb and (not recording or warm):
            return cached

        def reuse_playback(job):
            if not recording or lead is not None or track.extra is not None:
                return None
            entry = memo.get("audio")
            if entry is not None and entry[0] == preview_key and set(entry[2]) == set(st):
                return entry[1:3]
            if not track.key or fades or (settings.speed == 1 and not edits and not settings.semis):
                return None
            # Don't hash hundreds of MB of in-memory stems just to check for a disk hit.
            if cache and not hasattr(cache[1], "generation") and "stem_digest" not in memo and realtime:
                return None
            names = tuple(sorted(st))
            path, length = playback_entry(track, sr, *bounds, settings, edits, names,
                                          timeline if edits else None, cache, memo, job.check_cancel)
            return playback_cache.read(path, names, pcm.shape[1], length)

        queued = time.monotonic()

        def render_mix(job):
            from .diagnostics import metrics
            metrics.record("studio-queue", queued)
            device_ready = False
            left, right = bounds
            start, end = left/sr, right/sr
            if cached is not None:
                music, parts, _ = cached
            elif metro_record:
                n = round((timeline.output_at(end) - timeline.output_at(start))*rate)
                music, parts = np.zeros((n, pcm.shape[1]), np.float32), {}
            elif (ready := reuse_playback(job)) is not None:
                music, parts = ready
            else:
                parts = {k: x[left:right] for k, x in st.items()}
                if lead is not None:
                    parts["lead"] = lead[left:right]
                music, parts = fade_tracks(pcm[left:right], parts, sr, left, fades)
                if state.get("speed", pct/100) != 1 or state.get("edits") or state.get("semis"):
                    pair = None
                    if realtime and single:
                        pair = render.studio_stream(music, parts, sr, rate, state.get("semis", 0),
                                                    list(timeline.stretch_regions(sr, start, end)),
                                                    job.check_cancel, cursor)
                    if pair is not None:
                        music, parts = pair
                        device_ready = True
                    else:
                        music, parts = stretch_preview(music, parts, timeline, sr, start, end,
                                                       pct/100, state.get("semis", 0), job.check_cancel,
                                                       urgent=realtime, stream_at=cursor if realtime else None,
                                                       device_rate=rate if realtime else 0)
            if cached is None and not device_ready and not metro_record and rate != sr:
                streaming = render.studio_convert(music, parts, sr, rate, job.check_cancel) if realtime else None
                if streaming is not None:
                    music, parts = streaming
                else:
                    music = resample(music, sr, rate)
                    parts = parts.copy()
                    for name, data in parts.items():
                        job.check_cancel()
                        parts[name] = resample(data, sr, rate)
            clean = (music, parts, 0)
            if usb:
                cut, origin, target = usb
                music, parts = take_section(clean, cut, True)
                parts["pulse"] = cue.pulse(music, sr, track, settings, timeline, origin)
                if target != sr:
                    converted_mix = render.studio_convert(music, parts, sr, target, job.check_cancel, cursor)
                    if converted_mix is not None:
                        return clean, (*converted_mix, target)
                    music = resample(music, sr, target)
                    for name, data in parts.items():
                        job.check_cancel()
                        parts[name] = resample(data, sr, target)
                return clean, (music, parts, target)
            if not recording or warm:
                return clean, clean
            # Click settings can change independently of the expensive, time-aligned music.
            paged = single and isinstance(music, render.StreamTrack)
            clicks, intro = cue.monitor(music if paged else np.zeros(music.shape, np.float32), rate, track,
                                        cue.metronome(settings) if metro_record else settings,
                                        timeline, start, 1.)
            if paged:
                result = render.Preroll(music, intro)
            else:
                result = clicks.copy()
                result[intro:] += music
            return clean, (result, {**parts, "click": clicks}, intro, rate)

        if cached is None:
            backing = backing_key = None
            converted.clear()
        job = Job(render_mix)
        if warm:
            warming = Preparation(job, key, None)
            QThreadPool.globalInstance().start(job)
            return None
        if resume is None:  # Explicit WAV export retains its own cancellation dialog.
            clean, rendered = run_job(job, _("Экспорт WAV"))
            backing, backing_key = clean, key
            return rendered
        cancel_prepare()
        preparation = Preparation(job, key, resume)
        dialog.setEnabled(False)
        QThreadPool.globalInstance().start(job)
        return None

    def run_job(job, message):
        class Progress(QProgressDialog):
            error = ""

            @Slot(object)
            def completed(self, value):
                self.value_out = value
                self.accept()

            @Slot(str)
            def failed(self, message):
                self.error = message
                self.reject()

            @Slot()
            def stop_job(self):
                job.cancelled.set()
                self.reject()

        progress = Progress(message, _("Отмена"), 0, 0, dialog)
        progress.setMinimumDuration(0)
        # Deliver the result and close the dialog in a single GUI-thread slot.
        # Destroying the receiver also disconnects late completions after a cancel.
        job.signals.done.connect(progress.completed)
        job.signals.failed.connect(progress.failed)
        job.signals.cancelled.connect(progress.reject)
        progress.canceled.connect(progress.stop_job)
        QThreadPool.globalInstance().start(job)
        try:
            if not progress.exec() or not hasattr(progress, "value_out"):
                job.cancelled.set()
                raise ValueError(progress.error or _("Отмена"))
            return progress.value_out
        finally:
            progress.deleteLater()

    def take_section(prepared, cut, realtime):
        def section(x):
            return x.window(cut) if realtime and isinstance(x, render.StreamTrack) else x[cut]

        base, parts, _intro = prepared
        return section(base), {name: section(part) for name, part in parts.items()}

    def selected_mix(resume, prepared, device_rate=0):
        lo, hi = interval()
        bounds, cut = mix_window(take_clock, passage, sr, offset, lo, hi, wave.rate)
        if device_rate:
            if prepared is not None:
                return prepared
            origin = take_clock.output_at(passage[0]/sr)+offset+lo/wave.rate
            return prepare(take_speed, bounds, resume, usb=(cut, origin, device_rate))
        if prepared is None:
            prepared = prepare(take_speed, bounds, resume)
            if prepared is None:
                return None
        music, layers = take_section(prepared, cut, resume is not None)
        if reamping:
            origin = take_clock.output_at(passage[0]/sr)+offset+lo/wave.rate
            layers["pulse"] = cue.pulse(music, sr, track, w.settings(), take_clock, origin)
        return music, layers, sr

    def make_bus(music, parts, rate, intro=0, source_rate=sr):
        def convert(key, data):
            if source_rate == rate:
                return data
            if source_rate != sr or key in ("pulse", "click"):
                return resample(data, source_rate, rate)
            token = (data.ctypes.data, data.shape, data.strides, rate)
            old = converted.get(key)
            if old is not None and old[0] == token:
                return old[1]
            value = resample(data, sr, rate)
            converted.pop(key, None)
            if value.nbytes + sum(v.nbytes for _, v in converted.values()) <= 96 * 1024**2:
                converted[key] = token, value
            return value
        stems = {key: (convert(key, data), 0 if key == "click" else intro)
                 for key, data in parts.items()}
        lead = stems.pop("lead", None)
        if lead:
            lead = (*lead, stems["guitar"][0])
        bus = take_mix.LiveMix(w.player, channel, rate, music, stems, intro=intro,
                               repeat_count=each.isChecked(), lead=lead)
        if reamping:
            bus.scene = deck.scene
            bus.scene.vocal_eq = eq.curve("vocals")
        return bus

    def reset_cursor():
        w.session_status = None
        if w.play_start is None:
            w.wave.cursor_t = None
            w.wave.playhead_layer.sync()
            w._nav_changed()
        status.setStyleSheet("")
        status.clear()

    def follow(clock_map, origin, seconds):
        song = w.wave
        song.cursor_t = clock_map.source_at(origin+seconds)
        width = song.v1-song.v0
        if (song.drag is None and song.overview.grab_dt is None and width > 0 and
                not song.v0 <= song.cursor_t <= song.v1 - width*.03):
            song.show_range(song.cursor_t-.05*width, song.cursor_t+.95*width)
        song.playhead_layer.sync()
        w._nav_changed()

    def idle():
        nonlocal stream, audition, position
        timer.stop()
        if wave.live:
            wave.end_recording()
            if clip is None:
                track_title.setText(_("Новая запись"))
            update_cards()
        if stream is not None:
            try:
                stream.close()
                if capture is not None:
                    log_session(capture, stream, route.buffer or audio.PROFILES[route.profile][0])
            except audio.driver().PortAudioError as exc:
                status.setText(str(exc))
            finally:
                stream = None
                Player.streams -= 1
        player.stop()
        clear_peaks()
        audition = None
        reset_cursor()
        position = interval()[0]
        meters[0][1].setToolTip(_("Микс и клик не записываются. Слушайте гитару через интерфейс."))
        meters[0][0].setText("DI")
        for name, peak, reading in meters:
            peak.setValue(0)
            reading.setText("−∞ dB")
            reading.setStyleSheet("")
        refresh()

    journal = None

    def finish():
        nonlocal capture, detect_next, journal, punch
        armed_patch, punch = punch, None
        cancel_prepare()
        idle()
        if capture is None:
            return
        cap, capture = capture, None
        was_reamp = cap.dry is not None
        n = cap.recorded
        if was_reamp and n != len(cap.backing):
            if cap.probe is not None:
                eq.set_note()
            if cap.wet and "quad cortex" in route.output.casefold():
                status.setText(_("Верните вход пресета на Cortex в исходное положение (обычно In 1)."))
            return
        origin = takes.currentItem().data(Qt.UserRole) if was_reamp else None
        destination = origin.parent if origin else folder
        intervals = [(i, min(cap.lap, n-i)) for i in cap.starts if i < n]
        while intervals:
            first, length = intervals[0]
            try:
                path = save_take(destination, cap, cap.sr, length, speed=take_speed if was_reamp else speed,
                                 offset=start_offset, first=first)
            except (OSError, RuntimeError) as exc:
                choice = QMessageBox.critical(
                    dialog if dialog.isVisible() else w, _("Не удалось сохранить дубль"), str(exc),
                    QMessageBox.Retry | QMessageBox.Discard, QMessageBox.Retry)
                if choice == QMessageBox.Discard:
                    break
                continue
            try:
                fields = {"source": editor.notes(origin).get("source", origin.name), "guitar_eq": eq.state()} if origin else {}
                from dataclasses import asdict
                editor.save_notes(path, timeline=take_state if was_reamp else record_state,
                                  chain=dict(route=asdict(route), send_db=send_gain.value(), trim_ms=trim.value()), **fields)
            except OSError as exc:
                status.setText(str(exc))
            intervals.pop(0)
            append_take(path, select=not intervals and not armed_patch)
            if armed_patch and not was_reamp:
                parent, bounds = armed_patch
                merge_take(parent, path, bounds)
            detect_next = not was_reamp
            if cap.overrun:
                status.setText(_("Есть пропуски звука. Проверьте дубль."))

        if journal:
            journal.close()
            journal = None

    def tick():
        nonlocal position, live_pass
        if stream is not None:
            try:
                active = stream.active
            except audio.driver().PortAudioError:
                active = False
            if hasattr(stream, "control"):
                stream.control.poll()
            reliability.sample(capture.pos/capture.sr)
            if journal:
                journal.checkpoint(capture)
                if journal.failed:
                    status.setText(_("Аварийная копия недоступна. Запись продолжается."))
            if capture.dry is not None:
                collect_probe(capture)
            if not active:
                ended = capture.dry is not None and not capture.repeat and capture.pos >= capture.lap
                interrupted = not ended and capture.recorded < len(capture.backing)
                finish()
                if interrupted:
                    status.setText(_("Аудиопоток остановлен. Проверьте интерфейс."))
                return
        if w.mixer.isVisible() and (capture or audition is not None):
            now = time.monotonic()
            bus = capture.mix if capture else player.src[1]["studio"][0]
            levels = bus.levels()
            for key, indicator in w.meters.items():
                indicator.show_level(levels.get(key, (0., 0.)), now)
            meter_take.show_level(channel.peak, now)
        if capture:
            for i, (name, peak, reading) in enumerate(meters):
                db = 20*np.log10(max(capture.peaks[i], 1e-6))
                value = max(0, min(100, round(100+db*100/60)))
                if peak.value() != value:
                    peak.setValue(value)
                text = "CLIP" if capture.clipped[i] else f"{db:.1f} dB" if db > -100 else "−∞ dB"
                if text != reading.text():
                    reading.setText(text)
                style = "color:#ff7080" if capture.clipped[i] else ""
                if style != reading.styleSheet():
                    reading.setStyleSheet(style)
            cap = capture
            cap.volume = w.player.volume
            if cap.dry is not None:
                cap.take_gain = 10**(volume.value()/20)
                elapsed = cap.pos % cap.lap / cap.sr
                wave.follow(interval()[0]+round(elapsed*wave.rate))
                mode = "Wet" if cap.wet else "DI"
                if cap.origin is not None and cap.pos >= cap.origin:
                    mode = "● REC"
                w.session_status = (mode, elapsed)
                follow(take_clock, take_clock.output_at(passage[0]/sr)+start_offset, elapsed)
            else:
                # The next count belongs to the next pass, even if DI compensation is still draining.
                index = next((k for k, start in enumerate(cap.starts) if cap.recorded < start+cap.lap),
                             len(cap.starts)-1)
                first = cap.starts[index]
                elapsed = (cap.recorded-first)/cap.sr
                if live_pass != index:
                    wave.start_recording(cap.lap, cap.sr, route.record_label)
                    live_pass = index
                base = first+(cap.delay or 0)
                samples = cap.input[max(0, base):max(0, base+min(cap.lap, max(0, cap.recorded-first)))]
                wave.monitor(samples)
                origin = record_clock.output_at(a/sr)
                info.setText(f"{route.record_label}  ·  {speed}%   ·   {index+1}/{len(cap.starts)}")
                mode = _("Отсчёт") if elapsed < 0 else "● REC"
                w.session_status = (mode, elapsed)
                follow(record_clock, origin, elapsed)
            stamp = ("−" if elapsed < 0 else "") + clock(abs(elapsed))
            timecode.setText(stamp)
            ink = "color:#ff435d; font-weight:700" if mode == "● REC" else ""
            if status.styleSheet() != ink:
                status.setStyleSheet(ink)
            status.setText(f"{mode}   {stamp} / {clock(cap.lap/cap.sr)}  ·  "
                           f"{cap.sr} Hz  ·  Δ {(cap.delay or 0)*1000/cap.sr:.1f} ms")
        elif audition is not None:
            if player.disconnected:
                idle()
                status.setText(_("Аудиопоток остановлен. Проверьте интерфейс."))
            elif player.finished:
                idle()
            else:
                player.volume = w.player.volume
                position = min(interval()[1], interval()[0]+round(player.position()*wave.rate))
                follow(take_clock, take_clock.output_at(passage[0]/sr)+offset, position/wave.rate)
                update_clock()

    def start(loop=False, prepared=None, after=None):
        nonlocal journal
        nonlocal stream, capture, start_offset, speed, a, b, folder, route, record_state, record_clock, live_pass, span
        if stream is not None or pending is not None or (loop and player.wet_only):
            return
        if prepared is None:
            # A saved take can hand off to USB reamping at its current position.
            pause(keep_cursor=loop)
            w._stop()
        update_audio()
        live_pass = -1
        intro = 0
        route = audio.Route.load()

        def configure(cap):
            prefix = cap.starts[0]
            base = cap.backing
            if len(base) > prefix+cap.lap:
                base = base[:prefix+cap.lap]
            cap.mix = make_bus(base, parts, cap.sr, prefix, source_rate)
            if not loop:
                cap.mix.channel = take_mix.TakeChannel()
                return
            cap.pos = max(0, round((position-lo)*cap.sr/wave.rate)) % cap.lap
            cap.wet = wet.isChecked()
            cap.repeat = repeat.isChecked()
            cap.with_mix = cap.mix.with_mix = listen.isChecked()
            cap.mix_gain = cap.volume if cap.with_mix else 0.
            cap.take_gain = 10**(volume.value()/20)
            update_audio()
            cap.di_processor = eq.processor(cap.sr, 1, "di")
            cap.monitor = eq.monitor.isChecked() and bool(cap.inputs)
            if cap.monitor:
                cap.processor = eq.processor(cap.sr, len(cap.inputs))

        try:
            dry = None
            start_offset = 0.
            if loop:
                target = route.rate or next((d.rate for d in audio.devices(refresh=False) if d.key == route.output), sr)
                mix = selected_mix(lambda result: start(True, result, after), prepared, target)
                if mix is None:
                    return
                music, parts, source_rate = mix
                lo, hi = interval()
                dry = clip[lo:hi, 0], wave.rate
                start_offset = offset+lo/wave.rate
            elif prepared is None:
                span, a, b = record_span()
                if a >= b:
                    raise ValueError(_("Проверьте файл дубля"))
                folder = group/f"{sr}-{a}-{b}"
                settings = w._playback_settings()
                record_state = cue.snapshot(track, settings)
                record_clock = cue.mapping(len(w.pcm)/sr, w.speed, record_state)
                speed = round(record_clock.rate_at(a/sr)*100)
                prepared = prepare(speed, (a, b), lambda result: start(False, result), recording=settings)
                if prepared is None:
                    return
            if not loop:
                music, parts, intro, source_rate = prepared
            stream, capture = open_session(route, music, source_rate, w.player.volume, trim.value(),
                                           dry, send_gain.value(), passes.value() if not loop else 1,
                                           intro=intro, repeat_count=each.isChecked(), configure=configure)
            Player.streams += 1
        except (OSError, RuntimeError, ValueError, audio.driver().PortAudioError) as exc:
            idle()
            status.setText(str(exc))
            return
        refresh()
        rate_text.setText(f"{clock(capture.lap/capture.sr)}  ·  {take_speed if loop else speed}%")
        if not loop:
            track_title.setText(_("Новая запись"))
            journal = reliability.Journal(folder, speed, record_state)
            wave.start_recording(capture.lap, capture.sr, route.record_label)
            info.setText(f"{route.record_label}  ·  {speed}%")
        meters[0][0].setText("Send" if loop else "DI")
        if loop:
            listen.setToolTip(_("Настройте звук на интерфейсе. Переключайте минусовку без остановки цикла.")
                              if route.wet else capture_button.toolTip())
        stop.setEnabled(True)
        timer.start()
        tick()
        if after is not None and capture is not None:
            after()

    def can_capture():
        capture_button.setEnabled(capture is not None and capture.dry is not None and capture.wet
                                  and bool(capture.inputs) and capture.input is None
                                  and capture.probe is None and deck.scene.audible(2, channel))

    def arm():
        if capture_button.isEnabled():
            capture.capture_next()
            refresh()
            capture_button.setToolTip(_("Следующий полный круг сохранится в новом дубле."))

    def play(save=False, prepared=None):
        nonlocal audition, position
        if stream is not None or clip is None:
            return
        if reamping and not recorded.isChecked() and route.send and not save:
            start(True)
            return
        if save:
            pause()
        elif w.play_start is not None or w.want_play:
            w._stop()
        try:
            lo, hi = interval()
            mix = listen.isChecked()
            use_return = recorded.isChecked() or wet.isChecked()
            sample = player.signal(clip[lo:hi], use_return)
            if not len(sample) or not sample.shape[1]:
                raise ValueError(_("Проверьте файл дубля"))
            if save:
                name, _filter = QFileDialog.getSaveFileName(dialog, "WAV", track.path.stem+("-mix" if mix else "-wet" if use_return else "-di")+".wav", "WAV (*.wav)")
                if not name:
                    return
                path = Path(name)
                if (path.resolve() == track.path.resolve() or (path.exists() and path.samefile(track.path))
                        or path.resolve().is_relative_to(group.resolve())):
                    raise ValueError(_("Выберите имя, отличное от исходного файла."))
            update_audio()
            bus = None
            if not save or mix:
                source = selected_mix(None if save else lambda result: play(prepared=result), prepared)
                if source is None:
                    return
                music, parts, source_rate = source
                if music.shape[1] == 1:
                    music = np.repeat(music, 2, axis=1)
                bus = make_bus(music, parts, sr, source_rate=source_rate)
                bus.with_mix = mix
            key = "wet" if use_return else "di"
            if save:
                include = apply_eq.isEnabled() and apply_eq.isChecked()
                processor = eq.processor(wave.rate, sample.shape[1], key) if include else None
                gain = 10**(volume.value()/20)
                if bus is not None:
                    bus.export_eq = include
                    bus.scene, bus.channel = deepcopy(bus.scene), deepcopy(bus.channel)
                    frozen = Player()
                    for field in ("routing", "pans", "eq", "click_pan", "suppress_lead"):
                        setattr(frozen, field, deepcopy(getattr(bus.source, field)))
                    bus.source = frozen
                elif include and use_return:
                    gain *= deck.scene.correction
                run_job(Job(export_take, path, sample, wave.rate, sr if mix else wave.rate,
                            gain, processor, bus), _("Экспорт WAV"))
                apply_eq.setChecked(False)
                return
            # Keep DI and the saved return sample-aligned through a single resampling pass.
            take = resample(clip[lo:hi], wave.rate, sr)
            result = music.window(slice(len(take))) if isinstance(music, render.StreamTrack) else music[:len(take)]
            if not len(result):
                raise ValueError(_("Проверьте файл дубля"))
            player.select_voice(use_return, eq.processor(sr, sample.shape[1], key), initial=True)
            player.volume = w.player.volume
            cursor = round((position-lo)*sr/wave.rate)
            player.set_loop((0, len(result)) if repeat.isChecked() else None)
            player.play(result, {"studio": (bus, take[:len(result)])}, sr, cursor if 0 <= cursor < len(result) else 0)
            audition = mix
            refresh()
            timer.start()
        except (OSError, RuntimeError, ValueError, audio.driver().PortAudioError) as exc:
            idle()
            status.setText(str(exc))

    def seek(value):
        nonlocal position
        lo, hi = interval()
        position = max(lo, min(hi-1, value))
        if audition is not None:
            player.seek(round((position-lo)*sr/wave.rate), [])
        refresh()

    def mode(mix):
        listen.setChecked(mix)
        listen.setText(_("С миксом") if mix else _("Только дубль"))
        apply_eq.setEnabled((mix or recorded.isChecked() or (not reamping and wet.isChecked())) and capture is None)
        if capture is not None:
            capture.with_mix = mix
            capture.mix.with_mix = mix
        elif audition is not None:
            player.src[1]["studio"][0].with_mix = mix
        sync_spread()

    def compare(use_wet, saved_wet=False):
        eq.cancel()
        eq.set_note()
        apply_eq.setChecked(False)
        di.setChecked(not use_wet and not saved_wet)
        wet.setChecked(use_wet)
        eq.choose("wet" if use_wet or saved_wet else "di")
        recorded.setChecked(saved_wet)
        if capture is not None:
            if capture.probe is not None and not use_wet:
                capture.probe = None
                eq.set_note()
            capture.wet = use_wet
            update_audio()
        elif audition is not None:
            if reamping and use_wet and route.send:
                start(True)
            else:
                update_audio()
        refresh()

    def toggle_play():
        nonlocal capture
        if preparation is not None:
            cancel_prepare()
            return
        if stream is not None:
            if capture.dry is not None and capture.input is None:
                frame = interval()[0]+round((capture.pos % capture.lap)*wave.rate/capture.sr)
                capture = None
                idle()
                seek(frame)
                eq.set_note()
            else:
                finish()
        elif audition is not None:
            pause()
        else:
            play()

    def loop_changed(enabled):
        if w.take_panel is dialog:
            w._sync_transport_loop()
        if capture is not None and capture.dry is not None:
            capture.repeat = enabled
        if audition is not None:
            player.set_loop((0, len(player.src[0])) if enabled else None)

    def filter_list():
        first = None
        for i in range(takes.count()):
            item = takes.item(i)
            hidden = ((filters.currentIndex() == 1 and item.data(Qt.UserRole).parent != folder)
                      or (filters.currentIndex() == 2 and not takes.itemWidget(item).meta.get("star")))
            item.setHidden(hidden)
            if not hidden and first is None:
                first = item
        if not takes.currentItem() or takes.currentItem().isHidden():
            takes.setCurrentRow(takes.row(first) if first else -1)

        update_cards()

    def edit_info(favourite=False, item=None, checked=None):
        if item is None:
            item = takes.currentItem()
        if not item or (not favourite and clip is None):
            return
        card = takes.itemWidget(item)
        path = item.data(Qt.UserRole)
        meta = dict(card.meta)
        if favourite:
            meta["star"] = star.isChecked() if checked is None else checked
        else:
            pause()
            form, box = panel(dialog, _("Свойства"), 480)
            name = QLineEdit(meta.get("name", ""), maxLength=80, placeholderText=_("Название"))
            comment = QLineEdit(meta.get("comment", ""), maxLength=400, placeholderText=_("Комментарий"))
            shift = QSpinBox(minimum=-500, maximum=500, suffix=" ms", value=meta.get("shift", 0))
            box.addWidget(name)
            box.addWidget(comment)
            add_row(box, QLabel(_("Сдвиг дубля")), shift)
            add_row(box, close_button(form), None, QPushButton(_("Применить"), clicked=form.accept))
            if not form.exec():
                return
            meta.update(name=name.text().strip(), comment=comment.text(), shift=shift.value())
        try:
            editor.save_notes(path, **meta)
        except OSError as exc:
            status.setText(str(exc))
            update_cards()
            return
        reload = meta.get("shift") != card.meta.get("shift")
        card.meta = meta
        filter_list()
        if reload:
            select_take()

    def restore():
        pause()
        files = sorted(group.glob("*/*.removed"), key=lambda p: p.stat().st_ctime, reverse=True)
        if not files:
            status.setText(_("Корзина пуста"))
            return
        labels = [f"{i+1} · {editor.notes(p).get('name') or p.stem}" for i, p in enumerate(files)]
        label, ok = QInputDialog.getItem(dialog, _("Корзина"), _("Вернуть удалённый дубль"), labels, 0, False)
        if ok:
            path = files[labels.index(label)]
            try:
                append_take(editor.move_take(path, restore=True))
                history[:] = [entry for entry in history if entry[0] != path]
                refresh()
            except OSError as exc:
                status.setText(str(exc))

    from . import take_tools
    from PySide6.QtWidgets import QMenu

    def merge_take(base, donor, bounds, double=False, spread=100):
        try:
            path = run_job(Job(take_tools.compose, base, donor, bounds, double, spread), "Double" if double else "Comp")
            append_take(path)
        except (OSError, RuntimeError, ValueError) as exc:
            status.setText(str(exc))

    def take_action(op):
        nonlocal punch
        if stream or clip is None or pending or preparation or not takes.currentItem():
            return
        pause()
        w._stop()
        path = takes.currentItem().data(Qt.UserRole)
        bounds = tuple(wave.span)
        if op == "punch":
            selection, left, right = record_span()
            if (path.parent != group/f"{sr}-{left}-{right}" or passes.value() != 1
                    or recording_speed(w, selection) != take_speed
                    or not route.input or editor.timing(path)[1] or bounds == (0, len(clip))):
                status.setText(_("Выберите тот же фрагмент песни, один проход и границы замены в дубле."))
                return
            punch = path, bounds
            start(False)
            if stream is None and preparation is None:
                punch = None
            return
        if op == "batch":
            from .studio import stored
            config = stored("midi-output", {})
            if not reamping or not config.get("port") or not route.wet or not route.send or editor.wet_only(path):
                status.setText(_("Проверьте MIDI-выход, DI, Send и возврат Wet."))
                return
            text, ok = QInputDialog.getText(dialog, "Reamp · " + config["port"],
                                           _("Номера PC через запятую. Будут переключены пресеты и записан Wet."))
            if not ok:
                return
            completed = []
            try:
                numbers = [int(n.strip()) for n in text.split(",")]
                job = Job(take_tools.batch, path, numbers, config, route, send_gain.value(), trim.value(),
                          interval(), completed)
                run_job(job, "Reamp · "+text)
            except (ValueError, OSError, RuntimeError) as exc:
                status.setText(str(exc))
            finally:
                for saved in completed.copy():
                    append_take(saved)
            return
        files = [takes.item(i).data(Qt.UserRole) for i in range(takes.count())]
        same = [p for p in files if p != path and p.parent == path.parent and editor.timing(p) == editor.timing(path)]
        if not same:
            status.setText(_("Нужны разные дубли одного фрагмента с одинаковой скоростью."))
            return
        names = [f"{files.index(p)+1} · {editor.notes(p).get('name') or p.stem}" for p in same]
        name, ok = QInputDialog.getItem(dialog, op, _("Второй дубль"), names, 0, False)
        if ok:
            width = 100
            if op == "Double":
                width, ok = QInputDialog.getInt(dialog, op, "L / R   %", 100, -100, 100)
            if ok:
                merge_take(path, same[names.index(name)], bounds, op == "Double", width)

    tools_menu = QMenu(tools_button)
    tools_button.setMenu(tools_menu)
    for op, text in [("Comp", _("Заменить выделение из другого дубля")), ("Double", _("Две гитары L / R")),
                     ("punch", _("Записать замену выделения")), ("batch", _("Реампинг по списку пресетов"))]:
        tools_menu.addAction(text, lambda checked=False, k=op: take_action(k))

    def audition_variants():
        from . import take_compare
        pause()
        w._stop()
        guitar = (w._full_stems() or {}).get("guitar")
        if guitar is None:
            status.setText(_("Сначала подготовьте дорожки в микшере."))
            return
        take_compare.show(dialog, takes.currentItem().data(Qt.UserRole), guitar, sr, w.player.volume)

    def next_take(delta):
        i = takes.currentRow()+delta
        while 0 <= i < takes.count():
            if not takes.item(i).isHidden():
                takes.setCurrentRow(i)
                return
            i += delta

    def bind(sequence, fn):
        def invoke():
            if isinstance(QApplication.focusWidget(), (QLineEdit, QSpinBox, QComboBox)):
                return
            if stream is None or sequence in ("A", "B", "Space"):
                fn()
        shortcut = QShortcut(QKeySequence(sequence), dialog)
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.setAutoRepeat(False)
        shortcut.activated.connect(invoke)

    bind("R", rec.click)
    bind("A", di.click)
    bind("B", wet.click)
    bind("Up", lambda: next_take(-1))
    bind("Down", lambda: next_take(1))
    bind("Delete", lambda: delete_take(takes.currentItem()) if takes.currentItem() else None)
    bind("Backspace", lambda: delete_take(takes.currentItem()) if takes.currentItem() else None)
    bind(QKeySequence.StandardKey.Undo, undo.click)
    compare_button.clicked.connect(audition_variants)
    filters.currentIndexChanged.connect(filter_list)
    bin_button.clicked.connect(restore)
    star.clicked.connect(lambda: edit_info(True))
    details.clicked.connect(lambda: edit_info(False))
    smaller.clicked.connect(lambda: wave.magnify(.5))
    larger.clicked.connect(lambda: wave.magnify(2))
    entire.clicked.connect(lambda: wave.magnify(0))
    timer.timeout.connect(tick)
    audio_button.clicked.connect(edit_route)
    def regular_record():
        nonlocal punch
        if stream:
            finish()
        else:
            punch = None
            start(False)
    rec.clicked.connect(regular_record)
    # Qt unchecks a checkable button before clicked. Reselecting the same
    # source must not change EQ, reset the transport or restart a live probe.
    def select_source(button):
        if not button.isChecked():
            button.setChecked(True)
            return
        compare(button is wet, button is recorded)

    for source_button in (di, wet, recorded):
        source_button.clicked.connect(partial(select_source, source_button))
    deck.changed.connect(can_capture)
    capture_button.clicked.connect(arm)
    stop.clicked.connect(finish)
    home.clicked.connect(lambda: seek(interval()[0]))
    playback.clicked.connect(toggle_play)
    repeat.toggled.connect(loop_changed)
    listen.clicked.connect(mode)
    eq.monitor.toggled.connect(lambda: refresh() if reamping else None)
    eq.channel.activated.connect(refresh)
    remove.clicked.connect(lambda: delete_take(takes.currentItem()) if takes.currentItem() else None)

    def show_edit(on):
        wave.trimming = on
        wave.update()
        edit_box.setVisible(on)
        if on:
            options.setChecked(False)
        w.fit_timer.start()

    def show_extra(on):
        extras.setVisible(on)
        update_tracks()
        if on:
            trim_button.setChecked(False)
        w.fit_timer.start()

    trim_button.toggled.connect(show_edit)
    options.toggled.connect(show_extra)
    export.clicked.connect(lambda: play(save=True))
    undo.clicked.connect(revert)
    auto.clicked.connect(detect)
    pad.activated.connect(detect)
    reset.clicked.connect(lambda: change_range((0, wave.frames)))
    apply.clicked.connect(save_range)
    original.clicked.connect(lambda: use_original(True))
    preview.clicked.connect(lambda: use_original(False))
    wave.seek.connect(seek)
    wave.changed.connect(change_range)
    def scan(job):
        reliability.recover(group)
        items, removed = [], []
        for path in group.glob("*/*"):
            job.check_cancel()
            try:
                if path.suffix == ".wav":
                    items.append((path, metadata(path)))
                elif path.suffix == ".removed":
                    removed.append((path.stat().st_ctime, path))
            except (OSError, ValueError, RuntimeError):
                continue
        items.sort(key=lambda pair: pair[1][0])
        return items, sorted(removed)

    class Catalog(QObject):
        @Slot(object)
        def populate(self, result):
            nonlocal scan_job
            if scan_job is None:
                return
            scan_job = None
            items, removed = result
            history.extend((path, None) for _, path in removed)
            for path, details in items:
                append_take(path, select=False, details=details)
            takes.setCurrentRow(takes.count()-1)
            takes.currentItemChanged.connect(select_take)
            dialog.setEnabled(True)
            select_take()

        @Slot(str)
        def failed(self, message):
            if scan_job is not None:
                self.populate(([], []))
                status.setText(message)

    takes.itemDoubleClicked.connect(play_card)
    show_route()
    idle()
    catalog = Catalog(dialog)
    scan_job = Job(scan)
    if w.play_start is not None or w.want_play:
        dialog.setEnabled(False)
        status.setText(_("Загрузка…"))
        scan_job.signals.done.connect(catalog.populate)
        scan_job.signals.failed.connect(catalog.failed)
        QThreadPool.globalInstance().start(scan_job)
    else:
        catalog.populate(scan(scan_job))

    initial_mode = None

    def shutdown():
        nonlocal pending, scan_job, backing, backing_key
        if scan_job is not None:
            scan_job.cancelled.set()
            scan_job = None
        spread.setChecked(False)
        cancel_warmup()
        cancel_prepare()
        strip.hide()
        w.take_strips.removeWidget(strip)
        strip.deleteLater()
        eq.cancel()
        for mini in takes.findChildren(editor.TrackPreview):
            if mini.job is not None:
                mini.job.cancelled.set()
        finish()
        if pending is not None:
            pending.cancelled.set()
            pending = None
        previews.clear()
        converted.clear()
        backing = backing_key = None

    def set_mode(value):
        nonlocal route, reamping
        nonlocal a, b, folder, span, speed
        cancel_warmup()
        cancel_prepare()
        if value == "record":
            prefetch.start()
        if reamping != (value == "reamp"):
            eq.cancel()
            eq.set_note()
            if audition is not None:
                pause()
            deck.spread.setChecked(False)
            reamping = value == "reamp"
            takes.thumbnails = reamping
            takes.setFixedWidth(166 if reamping else 210)
            backing_label.setVisible(not reamping)
            layout.setSpacing(1 if reamping else 6)
            if reamping:
                body.insertWidget(0, labels)
            else:
                graph.insertWidget(1, labels)
                match.setChecked(False)
            mode(True)
            update_cards()
            eq.monitor.setChecked(False)
            apply_eq.setChecked(False)
            repeat.setChecked(reamping)
            stored = clip is not None and (player.wet_only or clip.shape[1] > 1)
            recorded.setChecked(reamping and stored)
            wet.setChecked(bool(route.send) and not stored if reamping else stored)
            di.setChecked(not wet.isChecked() and not recorded.isChecked())
        if stream is None:
            span = w.wave.sel or (w.loop if w.loop_on else None) or (0., track.duration)
            a, b = max(0, round(span[0]*sr)), min(len(w.pcm), round(span[1]*sr))
            folder = group/f"{sr}-{a}-{b}"
            speed = recording_speed(w, span)
            route = audio.Route.load()
            show_route()
            refresh()
        if reamping:
            stems = w._full_stems()
            deck.available("guitar" in (stems or {}))
            if stems is None and track.path.is_file() and takes.count():
                w._request_parts()
            elif clip is not None and wave.reference is None and deck.has_reference:
                select_take()
        for widget in (rec, pass_label, passes, each, spread, swap):
            widget.setVisible(value == "record")
        for widget in (send_label, send_gain, capture_button, compare_button, match):
            widget.setVisible(reamping)
        show_match()
        latency.setText("Δ" if reamping else _("Поправка задержки"))
        latency.setToolTip(_("Поправка задержки"))
        take_level.setText("Gain" if reamping else _("Громкость дубля"))

    def stems_ready():
        sync_spread()
        if not reamping:
            prefetch.start()
        if reamping and not dialog.busy() and pending is None and wave.reference is None:
            if "guitar" in (w._full_stems() or {}):
                select_take()

    dialog.sync_spread = sync_spread
    dialog.stems_ready = stems_ready
    dialog.warm_record = lambda: prefetch.start()
    dialog.cancel_warmup = cancel_warmup
    dialog.repeat = repeat
    dialog.transport_buttons = dict(start=home, stop=stop, play=playback, loop=repeat)
    dialog.clear_mix = clear_mix
    dialog.mix_strip = strip
    dialog.exclusive_mix = exclusive_mix
    dialog.show_channel = show_channel
    dialog.solo_active = lambda: studio_visible and clip is not None and channel.solo
    dialog.set_mode = set_mode
    dialog.shutdown = shutdown
    dialog.busy = lambda: stream is not None or audition is not None
    dialog.capturing = lambda: stream is not None
    dialog.finish = finish
    dialog.cancel_prepare = cancel_prepare
    dialog.preparing = lambda: preparation is not None
    dialog.toggle_play = toggle_play
    dialog.can_play = lambda: clip is not None
    return dialog
