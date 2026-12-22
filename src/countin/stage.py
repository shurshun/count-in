"""A Live set plays pre-rendered music, click and cues on a single device clock."""
from bisect import bisect_right
from dataclasses import replace
import json
from pathlib import Path
import re
from threading import Event, Thread
from uuid import uuid4

import numpy as np
import soundfile as sf

from . import audio_devices as audio, export, loop_audio, midi_out
from .core import render as rd, songs
from .i18n import _


def lyrics(text):
    result = []
    for line in text.splitlines():
        stamps = re.findall(r"\[(\d+):(\d+(?:\.\d+)?)\]", line)
        for minute, seconds in stamps:
            result.append((int(minute)*60+float(seconds),line.split("]")[-1].strip()))
    return sorted(result)


def prepare(job, t, pcm, sr, s, stems, target, destination, words, voices, midi):
    """Only the explicit Live prepare action creates stage files. No song edits."""
    from .takes import resample
    if s.needs_stems and not stems:
        raise ValueError(_("Сначала подготовьте дорожки в микшере."))
    if s.suppress_lead:
        raise ValueError(_("Отключите ослабление соло-гитары для Live."))
    s = replace(s, pre_roll="keep", split=False, gap=None)
    job.report("Live · "+t.path.name)
    clock = loop_audio.edit_clock(t, s)
    if t.fx:
        pcm = t.fx[0]
        stems = {**stems, **t.fx[1]}
    mix = export._file_mix(t, replace(s, click_bus_db=-np.inf), pcm, stems, sr, clock if t.edits else None,
                           0., len(pcm)/sr, None, None, None, job.check_cancel)
    clicks = ([c for c in loop_audio.edited_clicks(t, s, clock) if c.time < clock.length] if t.edits else
              [replace(c,time=c.time/s.speed) for c in loop_audio.clicks_for(t,s) if c.time < t.duration])
    tick = rd.click_track(clicks, sr, -mix.pad/sr, mix.shape[0], s.click_bus_db)
    data = np.zeros((len(tick),4), np.float32)
    first = 0
    for block in mix:
        job.check_cancel()
        data[first:first+len(block), :2] = block
        first += len(block)
    data[:,2] = tick

    def at(t):
        return clock.output_at(t)+mix.pad/sr

    markers = sorted((at(sec), name) for sec, name in t.markers if clock.contains(sec))
    for sec, name in markers:
        if name in voices:
            job.check_cancel()
            with sf.SoundFile(voices[name]) as f:
                cue = resample(f.read(f.samplerate*15, dtype="float32", always_2d=True).mean(axis=1), f.samplerate, sr)
            start = max(0, round(sec*sr)-len(cue))
            end = min(start+len(cue),len(data))
            if end > start:
                data[start:end,3] += cue[:end-start]
    data = resample(data,sr,target)
    if not np.isfinite(data).all() or not len(data):
        raise ValueError("Live · invalid audio")
    times, ticks = midi_out.grid(t.bars)
    # Carry only the ticks in audible source intervals across a cut.
    mapped = []
    kept = 0.
    if len(times) > 1:
        for a, b, _rate, _start, _end in clock.pieces:
            a, b = max(a, times[0]), min(b, times[-1])
            if a >= b:
                continue
            points = [a, *times[bisect_right(times,a):bisect_right(times,b)], b]
            values = np.interp(points, times, ticks)
            for sec, value in zip(points, values):
                if not mapped or at(sec) > mapped[-1][0]:
                    mapped.append((at(sec), float(kept + value - values[0])))
            kept += values[-1]-values[0]
    seq = midi_out.Sequence(t.bars, midi, 1, True)
    meta = dict(title=t.path.stem, key=t.key, rate=target, frames=len(data), markers=markers,
                words=[(at(sec), line) for sec,line in words if clock.contains(sec)],
                beats=mapped, events=[(at(sec),pc,scene) for sec,pc,scene in seq.cues if clock.contains(sec)])
    job.check_cancel()
    destination.mkdir(parents=True, exist_ok=True)
    p = destination/(uuid4().hex+".npy")
    try:
        np.save(p, data, allow_pickle=False)
        songs._write(p.with_suffix(".json"), meta)
    except Exception:
        p.unlink(missing_ok=True)
        raise
    return p


def routes(numbers, device, send):
    active = [i for i in numbers if i]
    if not numbers[0] or not numbers[1] or send in active:
        raise ValueError(_("Укажите два выхода музыки. Не используйте Reamp Send."))
    audio.check_channels(active, device.outputs)
    return active


class Set:
    def __init__(self, paths, rate):
        self.meta, self.clips, self.ends, self.position = [], [], [], 0
        self.jump = self.loop = None
        self.error = ""
        self.drops = 0
        for p in paths:
            meta = json.loads(p.with_suffix(".json").read_text("utf8"))
            data = np.load(p, mmap_mode="r", allow_pickle=False)
            if meta["rate"]!=rate or data.shape != (meta["frames"],4) or data.dtype != np.float32 or not len(data):
                raise ValueError(_("Проверьте частоту и файлы Live."))
            self.meta.append(meta)
            self.clips.append(data)
            self.ends.append(len(data)+(self.ends[-1] if self.ends else 0))
        if not self.clips:
            raise ValueError(_("Сначала подготовьте песню для Live."))
        self.rate = rate

    def start(self, index):
        return self.ends[index-1] if index else 0

    def location(self):
        i = min(len(self.clips)-1, bisect_right(self.ends,self.position))
        return i, (self.position-self.start(i))/self.rate

    def audible(self, lag):
        pos, span = self.position, self.loop
        if span and span[0] <= pos <= span[1] and span[1] > span[0]:
            return span[0] + (pos - lag - span[0]) % (span[1]-span[0])
        return max(0, pos-lag)

    def read(self, frames):
        pos = self.position
        if self.jump is not None:
            pos, self.jump = self.jump, None
        out = np.zeros((frames,4), np.float32)
        count = 0
        while count < frames:
            span = self.loop
            if span and pos >= span[1]:
                pos = span[0]
            if pos >= self.ends[-1]:
                break
            i = bisect_right(self.ends,pos)
            start = pos-self.start(i)
            end = min(self.ends[i], span[1]) if span else self.ends[i]
            n = min(end-pos,frames-count)
            if n <= 0:
                raise ValueError("Empty Live region")
            out[count:count+n] = self.clips[i][start:start+n]
            count += n
            pos += n
        self.position = pos
        return out[:count]


def output(data, numbers, width, slots, volume):
    out = np.zeros((len(data),width),np.float32)
    j = 0
    for lane, dest in enumerate(numbers):
        if dest:
            out[:,slots[j]] = data[:,lane] if lane < 4 else .5*(data[:,lane-4]+data[:,2]+data[:,3])
            j += 1
    return np.clip(out*volume, -.99, .99)


class Show:
    def __init__(self, playlist, device, numbers, send, volume):
        self.playlist = playlist
        self.stopped = Event()
        channels = routes(numbers, device, send)
        sd = audio.driver()
        width, slots, mapping = audio.mapping(sd, device, channels)
        self.stream = sd.OutputStream(device=device.index, channels=width, dtype="float32", blocksize=1024,
                                      samplerate=playlist.rate, extra_settings=mapping, latency="high")
        self.finished = False
        self.delay = 0.

        def play():
            try:
                with self.stream:
                    self.delay = self.stream.latency
                    while not self.stopped.is_set():
                        block = playlist.read(1024)
                        if not len(block):
                            break
                        if self.stream.write(output(block,numbers,width,slots,volume)):
                            playlist.drops += 1
            except Exception as exc:
                if not self.stopped.is_set():
                    playlist.error = str(exc)
            finally:
                self.finished = True

        self.thread = Thread(target=play,name="Live playback",daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.thread.join(1)
        if self.thread.is_alive():
            self.stream.abort()
            self.thread.join(1)


def open_live(w):
    from PySide6.QtCore import QTimer, Qt, QThreadPool, QObject, Slot
    from PySide6.QtWidgets import (QLabel, QPushButton, QListWidget, QListWidgetItem, QFileDialog,
                                   QComboBox, QInputDialog, QAbstractItemView, QCheckBox, QMessageBox)
    from .jobs import Job
    from .studio import row, panel, stored, save, spin, clock

    if w.job or (w.take_panel and w.take_panel.busy()):
        w.status.setText(_("Сначала остановите запись или реампинг."))
        return
    w._stop()
    d, layout = panel(w, "Live", 940)
    w.live_dialog = d
    d.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
    folder = songs.folder().parent/"live"
    device = QComboBox()
    rate = QComboBox()
    rate.addItems(["48000","44100","96000","88200"])
    notice = QLabel(wordWrap=True)
    preferred = audio.Route.load()
    def devices():
        device.clear()
        try:
            for item in audio.devices(refresh=True):
                if item.outputs:
                    device.addItem(f"{item.key} · {item.outputs} out", item)
                    if item.key == preferred.output:
                        device.setCurrentIndex(device.count()-1)
        except Exception as exc:
            notice.setText(str(exc))
    devices()
    refresh = QPushButton("↻", clicked=devices)
    check = QPushButton(_("Проверить выходы"))
    row(layout, device, refresh, rate, check)
    channels = [spin(n,0,128,"") for n in (1,2,0,0,0,0)]
    for b in channels:
        b.setSpecialValueText("—")
    row(layout, QLabel("FOH"), *channels[:2], QLabel("Click"), channels[2], QLabel("Cue"), channels[3],
        QLabel("IEM"), *channels[4:])
    listing = QListWidget()
    listing.setDragDropMode(QAbstractItemView.InternalMove)
    layout.addWidget(listing)
    title = QLabel("Live", alignment=Qt.AlignCenter, textFormat=Qt.PlainText)
    text = QLabel(alignment=Qt.AlignCenter, wordWrap=True, textFormat=Qt.PlainText)
    for label in (title,text):
        label.setStyleSheet("font-size: 24px; font-weight:600")
        layout.addWidget(label)
    markers = QComboBox()
    loop = QPushButton("↻ Loop",checkable=True)
    jump = QPushButton("Jump")
    lock = QCheckBox(_("Блокировка"))
    row(layout,markers,jump,loop,None,lock)
    add = QPushButton(_("Подготовить текущую песню"))
    words = QPushButton("+ LRC")
    cue = QPushButton("+ Cue WAV")
    remove = QPushButton("−")
    row(layout, add,words,cue,remove)
    previous, start, stop, next_b = [QPushButton(s) for s in ("|◀","▶ Play","■ Stop","▶|")]
    for b in (start,stop,previous,next_b):
        b.setMinimumHeight(46)
    fullscreen = QPushButton("⛶", checkable=True, toolTip=_("На весь экран"))
    fullscreen.toggled.connect(lambda on: d.showFullScreen() if on else d.showNormal())
    row(layout,previous,start,stop,next_b,fullscreen)
    layout.addWidget(notice)
    files = {}
    lines, voices = [], {}
    running = task = midi = sequence = current = None
    timer = QTimer(d, interval=5, timerType=Qt.PreciseTimer)
    def paths():
        return [folder/listing.item(i).data(Qt.UserRole) for i in range(listing.count())]

    def insert(p):
        meta = json.loads(p.with_suffix(".json").read_text("utf8"))
        f = QListWidgetItem(f"{meta['title']}   ·   {clock(meta['frames']/meta['rate'])}   ·   {meta['rate']} Hz")
        f.setData(Qt.UserRole,p.name)
        files[p.name] = meta
        listing.addItem(f)
        listing.setCurrentItem(f)

    def select(i):
        markers.clear()
        markers.addItem("00:00", 0.)
        if i>=0:
            for sec,name in files[listing.item(i).data(Qt.UserRole)]["markers"]:
                if sec>0:
                    markers.addItem(clock(sec)+" · "+name,sec)
    listing.currentRowChanged.connect(select)
    for name in stored("stage-set", []):
        try:
            if Path(name).name == name and name.endswith(".npy"):
                insert(folder/name)
        except (ValueError, OSError, KeyError, TypeError):
            continue
    listing.setCurrentRow(0)

    def enable():
        idle = not running and not task and not lock.isChecked()
        for b in [add,words,cue,remove,rate,device,refresh,check,listing,*channels]:
            b.setEnabled(idle)
        start.setEnabled(not task and not running and listing.count()>0)
        for b in (previous,next_b,markers,loop,jump):
            b.setEnabled(not task and not lock.isChecked())
    lock.toggled.connect(enable)

    def read_words():
        path = QFileDialog.getOpenFileName(d,"LRC","","*.lrc")[0]
        if path:
            try:
                lines[:] = lyrics(Path(path).read_text("utf-8-sig"))
                notice.setText(f"LRC · {len(lines)}")
            except (ValueError,OSError) as exc:
                notice.setText(str(exc))

    def attach():
        names = [name for _,name in w.current.markers] if w.current else []
        if not names:
            notice.setText(_("Сначала добавьте маркер песни."))
            return
        name, ok = QInputDialog.getItem(d,"Cue WAV","Marker",names,0,False)
        if ok:
            path = QFileDialog.getOpenFileName(d,"Cue","","*.wav")[0]
            if path:
                voices[name] = path
                notice.setText(name+" · "+Path(path).name)

    def complete(p=None):
        nonlocal task
        task = None
        if p:
            insert(p)
            notice.setText("Live · "+p.stem[:8]+" ✓")
        enable()

    class Receiver(QObject):
        @Slot(object)
        def done(self, p):
            complete(p)

        @Slot(str)
        def failed(self, msg):
            notice.setText(msg)
            complete()

        @Slot()
        def cancel(self):
            complete()

    receiver = Receiver(d)
    def build():
        nonlocal task
        if task or not w.current or w.pcm is None or not w.current.analysis:
            notice.setText(_("Сначала откройте песню"))
            return
        task = Job(prepare, w.current, w.pcm, w.sr, w.settings(), w._full_stems() or {},
                   int(rate.currentText()), folder, list(lines), dict(voices),
                   stored("midi-events/"+str(w.current.key),[]))
        task.signals.done.connect(receiver.done)
        task.signals.failed.connect(receiver.failed)
        task.signals.cancelled.connect(receiver.cancel)
        notice.setText(_("Готовлю воспроизведение…"))
        enable()
        QThreadPool.globalInstance().start(task)

    def end():
        nonlocal running, midi, sequence, current
        if task:
            task.cancelled.set()
        timer.stop()
        if running:
            running.stop()
            notice.setText(running.playlist.error or f"Live · drops {running.playlist.drops}")
        if midi:
            try:
                if sequence and sequence.tick is not None:
                    midi.send_message([252])
                midi.close_port()
            except Exception as exc:
                notice.setText(str(exc))
        running = current = midi = sequence = None
        loop.setChecked(False)
        enable()

    config = stored("midi-output", {})
    def update():
        nonlocal current, sequence
        if not running or running.finished:
            end()
            return
        playlist = running.playlist
        audible = playlist.audible(round(running.delay*playlist.rate))
        index = min(len(playlist.meta)-1, bisect_right(playlist.ends, audible))
        sec = (audible-playlist.start(index))/playlist.rate
        meta = playlist.meta[index]
        if index != current:
            current = index
            listing.setCurrentRow(index)
            select(index)
            if midi:
                if sequence and sequence.tick is not None:
                    try:
                        midi.send_message([252])
                    except Exception as exc:
                        end()
                        notice.setText(str(exc))
                        return
                sequence = midi_out.Sequence([], [], config["channel"], config["clock"])
                if meta["beats"]:
                    sequence.times,sequence.pulses = zip(*meta["beats"])
                    sequence.cues = [tuple(r) for r in meta["events"]]
        if midi:
            try:
                for packet in sequence.messages(sec):
                    midi.send_message(packet)
            except Exception as exc:
                end()
                notice.setText(str(exc))
                return
        name = next((m for x,m in reversed(meta["markers"]) if x<=sec), "")
        line = next((m for x,m in reversed(meta["words"]) if x<=sec), "")
        title.setText(f"{meta['title']}   ·   {clock(sec)}   ·   {name}")
        upcoming = playlist.meta[index+1]["title"] if index+1<len(playlist.meta) else "■"
        text.setText(line or "→ "+upcoming)

    def launch(play):
        nonlocal running,midi
        if running or task:
            return
        try:
            dev = device.currentData()
            if not dev:
                raise ValueError(_("Выберите интерфейс и каналы для проверки."))
            selected = audio.resolve(audio.devices(refresh=True),dev.key)
            hz = int(rate.currentText())
            buses = [b.value() for b in channels]
            send = preferred.send if dev.key==preferred.output else 0
            active = routes(buses, selected, send)
            sd = audio.driver()
            width, _slots, mapping = audio.mapping(sd,selected,active)
            sd.check_output_settings(device=selected.index, channels=width, samplerate=hz,
                                     dtype="float32", extra_settings=mapping)
            playlist = Set(paths(),hz)
            if config.get("port"):
                import rtmidi
                port = rtmidi.MidiOut()
                port_index = port.get_ports().index(config["port"])
                if play:
                    port.open_port(port_index)
                    midi = port
            notice.setText(f"✓ {len(playlist.meta)} · {hz} Hz · {dev.name}")
            if play:
                playlist.position = playlist.start(max(0,listing.currentRow()))
                running = Show(playlist,selected,buses,send,w.player.volume)
                enable()
                timer.start()
        except Exception as exc:
            end()
            notice.setText(str(exc))

    def seek(delta=None):
        if not running:
            if delta is not None:
                listing.setCurrentRow(max(0,min(listing.count()-1,listing.currentRow()+delta)))
            return
        p = running.playlist
        i = p.location()[0]
        if delta is not None:
            loop.setChecked(False)
            p.loop = None
            p.jump = p.start(max(0,min(len(p.meta)-1,i+delta)))
            return
        k = markers.currentIndex()
        if k<0:
            return
        a = p.start(i)+round(markers.currentData()*p.rate)
        b = p.start(i)+round(markers.itemData(k+1)*p.rate) if k+1<markers.count() else p.ends[i]
        if b>a:
            p.loop = (a,b) if loop.isChecked() else None
            p.jump = a

    def drop():
        if listing.currentItem():
            listing.takeItem(listing.currentRow())
            enable()
    add.clicked.connect(build)
    remove.clicked.connect(drop)
    words.clicked.connect(read_words)
    cue.clicked.connect(attach)
    check.clicked.connect(lambda:launch(False))
    start.clicked.connect(lambda:launch(True))
    stop.clicked.connect(end)
    def repeat(enabled):
        if enabled and running:
            seek()
        elif running:
            running.playlist.loop = None
        else:
            loop.setChecked(False)
    loop.clicked.connect(repeat)
    jump.clicked.connect(lambda:seek())
    next_b.clicked.connect(lambda:seek(1))
    previous.clicked.connect(lambda:seek(-1))
    timer.timeout.connect(update)
    enable()
    d.live_title = title
    d.commands = dict(play=start.click,stop=stop.click,prev=previous.click,next=next_b.click,loop=loop.click)
    try:
        d.exec()
    finally:
        end()
        save("stage-set",[p.name for p in paths()])
        w.live_dialog = None
        d.deleteLater()
