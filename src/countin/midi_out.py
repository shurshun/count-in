"""Output follows the audible source clock, including loops and speed changes."""
from bisect import bisect_right

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import QComboBox, QLabel, QPushButton, QCheckBox, QListWidget

from .core.render import meter_shape, meter_parts
from .i18n import _


def grid(bars):
    times, pulses = [], []
    tick = 0
    for bar in bars:
        meter = bar.meter or "4/4"
        step = 96 * meter_shape(meter)[1] / meter_parts(meter)[1]
        for beat in bar.beats:
            if times and beat <= times[-1]:
                continue
            times.append(beat)
            pulses.append(tick)
            tick += step
    if times and bars[-1].end > times[-1]:
        times.append(bars[-1].end)
        period = bars[-1].pulse
        if not period and len(bars[-1].beats) >= 2:
            period = bars[-1].beats[-1] - bars[-1].beats[-2]
        fraction = min(1., (times[-1]-times[-2])/period) if period and period > 0 else 1.
        pulses.append(pulses[-1] + fraction*step)
    return times, pulses


class Sequence:
    def __init__(self, bars, cues, channel, clock):
        self.times, self.pulses = grid(bars)
        self.cues = sorted((bars[bar-1].start, pc, scene) for bar, pc, scene in cues if 1 <= bar <= len(bars))
        self.channel = channel-1
        self.clock = clock
        self.reset()

    def reset(self):
        self.last = None
        self.tick = None
        self.current = None

    def messages(self, pos):
        if not self.times:
            return []
        jump = self.last is None or pos < self.last-.015 or pos > self.last+.12
        if not jump and pos <= self.last:
            return []
        self.last = pos
        packets = []
        if self.tick is not None and pos < self.times[0]:
            packets.append([0xfc])
            self.tick = None
        index = bisect_right(self.cues, (pos, 128, 128))
        if jump or index != self.current:
            self.current = index
            program, scene = -1, -1
            for _, p, s in self.cues[:index]:
                if p >= 0:
                    program, scene = p, -1
                if s >= 0:
                    scene = s
            if index:
                if program >= 0 and (jump or self.cues[index-1][1] >= 0):
                    packets.append([0xc0+self.channel, program])
                if scene >= 0:
                    packets.append([0xb0+self.channel, 43, scene])
        if self.clock and len(self.times) > 1 and pos >= self.times[0]:
            i = min(len(self.times)-2, bisect_right(self.times, pos)-1)
            fraction = (pos-self.times[i])/(self.times[i+1]-self.times[i])
            tick = int(self.pulses[i] + fraction*(self.pulses[i+1]-self.pulses[i]) + 1e-7)
            if jump or self.tick is None or tick-self.tick > 8:
                if self.tick is not None:
                    packets.append([0xfc])
                start = min(16383, tick//6)
                packets.extend([[0xf2, start & 127, start >> 7], [0xfb if tick else 0xfa]])
                self.tick = tick-1
            packets.extend([[0xf8] for _ in range(tick-self.tick)])
            self.tick = tick
        return packets


class Output(QObject):
    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.port = self.track = self.sequence = None
        self.timer = QTimer(self, interval=4, timerType=Qt.PreciseTimer, timeout=self.poll)

    def stop(self):
        self.timer.stop()
        if self.port:
            try:
                if self.sequence and self.sequence.tick is not None:
                    self.port.send_message([0xfc])
            except Exception as exc:
                self.w.status.setText(str(exc))
            finally:
                self.port.close_port()
        self.port = self.track = self.sequence = None

    def start(self):
        from .studio import stored
        self.stop()
        w = self.w
        self.track = w.current
        conf = stored("midi-output", {})
        if not self.track or not conf.get("port"):
            return
        try:
            import rtmidi
            self.port = rtmidi.MidiOut()
            self.port.open_port(self.port.get_ports().index(conf["port"]))
            cues = stored("midi-events/"+str(self.track.key), [])
            self.sequence = Sequence(self.track.bars, cues, conf["channel"], conf["clock"])
            self.timer.start()
        except Exception as exc:
            self.stop()
            w.status.setText(f"MIDI · {exc}")

    def poll(self):
        w = self.w
        if w.play_start is None or w.current is not self.track:
            self.stop()
            return
        if w.ready_preview is None:
            return
        try:
            for packet in self.sequence.messages(w.player.source_position(w.ready_preview)):
                self.port.send_message(packet)
        except Exception as exc:
            self.stop()
            w.status.setText(f"MIDI · {exc}")


def edit(w):
    import rtmidi
    from .studio import panel, row, spin, stored, save, buttons
    conf = stored("midi-output", {})
    d, layout = panel(w, _("MIDI-выход и сцены"), 570)
    ports = QComboBox()
    ports.addItem(_("Выключено"), "")
    if conf.get("port"):
        ports.addItem(conf["port"], conf["port"])
        ports.setCurrentIndex(1)
    def scan():
        previous = ports.currentData()
        try:
            names = rtmidi.MidiOut().get_ports()
        except Exception as exc:
            layout.addWidget(QLabel(str(exc)))
            return
        while ports.count() > 1:
            ports.removeItem(1)
        for name in names:
            ports.addItem(name, name)
        ports.setCurrentIndex(max(0, ports.findData(previous)))
        ports.showPopup()
    channel = spin(conf.get("channel", 1), 1, 16, "")
    row(layout, ports, QPushButton(_("Найти MIDI-выходы"), clicked=scan), QLabel("CH"), channel)
    clock = QCheckBox("MIDI Clock · 24 PPQN", checked=conf.get("clock", False))
    layout.addWidget(clock)
    key = "midi-events/"+str(w.current.key)
    cues = {bar:(pc, scene) for bar, pc, scene in stored(key, [])}
    bar = spin(1, 1, max(len(w.current.bars), 1), "")
    pc = spin(-1, -1, 127, "")
    pc.setSpecialValueText("—")
    scene = QComboBox()
    scene.addItems(["—", *[f"{s} · {p}" for p in ("I","II") for s in "ABCD"]])
    row(layout, QLabel(_("Такт")), bar, QLabel("PC"), pc, QLabel("CC 43"), scene)
    items = QListWidget()
    layout.addWidget(items)

    def refresh():
        items.clear()
        for b, (p, s) in sorted(cues.items()):
            items.addItem(f"{b}    ·    PC {p if p>=0 else '—'}    ·    {scene.itemText(s+1)}")

    def update():
        if pc.value() != -1 or scene.currentIndex():
            cues[bar.value()] = pc.value(), scene.currentIndex()-1
        refresh()

    def select(index):
        if index >= 0:
            b = sorted(cues)[index]
            bar.setValue(b)
            pc.setValue(cues[b][0])
            scene.setCurrentIndex(cues[b][1]+1)

    refresh()
    items.currentRowChanged.connect(select)
    row(layout, QPushButton(_("Добавить / заменить"), clicked=update),
        QPushButton(_("Убрать"), clicked=lambda: (cues.pop(bar.value(), None), refresh())))
    layout.addWidget(QLabel(_("Порт и канал общие. События сохраняются для этой песни."), wordWrap=True))
    if buttons(d, layout):
        save("midi-output", dict(port=ports.currentData(), channel=channel.value(), clock=clock.isChecked()))
        save(key, [[b, *values] for b, values in sorted(cues.items())])
        if w.play_start is not None:
            w.midi_out.start()
    d.deleteLater()
