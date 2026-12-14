"""Optional local shortcuts and MIDI foot switches. Nothing opens a port by default."""
from PySide6.QtCore import Qt, QTimer, QObject
from PySide6.QtGui import QKeySequence, QShortcut, QAction
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QKeySequenceEdit, QLabel, QPushButton, QSpinBox, QVBoxLayout)

from .i18n import _


def pedal(data):
    if len(data) < 3:
        return
    kind = data[0] & 0xf0
    if kind in (0x80,0x90):
        return ("Note", data[1]), kind == 0x90 and data[2] > 0
    if kind == 0xb0:
        return ("CC", data[1]), data[2] >= 64


class Controls(QObject):
    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.timer = QTimer(self, interval=25, timeout=self.poll)
        self.port = None
        self.keys = []
        self.actions = {
            "play": (_("Играть / пауза"), w._play),
            "loop": (_("Петля"), lambda: w.loop_b.click()),
            "start": (_("К отсчёту"), w._to_start),
            "slower": ("−1%", lambda: w._set_speed(max(50, w.speed-1))),
            "faster": ("+1%", lambda: w._set_speed(min(150, w.speed+1))),
            "prev": (_("Предыдущая песня"), lambda: w._step_setlist(-1)),
            "next": (_("Следующая песня"), lambda: w._step_setlist(1)),
        }
        from .studio import stored
        config = stored("controls", {})
        if config.get("port"):
            QTimer.singleShot(0, self, lambda: self.apply(config))
            self.config = config
        else:
            self.apply(config)

    def trigger(self, key):
        if QApplication.activeModalWidget() or QApplication.activePopupWidget() or self.w.job:
            return
        if self.w.current and self.w.current.analysis or key in ("prev","next"):
            self.actions[key][1]()

    def close(self):
        self.timer.stop()
        if self.port is not None:
            try:
                self.port.close_port()
            except Exception:
                pass
            self.port = None

    def poll(self):
        try:
            for i in range(64):
                packet = self.port.get_message()
                if not packet:
                    return
                event = pedal(packet[0])
                if not event:
                    continue
                k, pressed = event
                if not pressed:
                    self.held.discard(k)
                elif k not in self.held and k in self.mapping:
                    self.held.add(k)
                    self.trigger(self.mapping[k])
                    return
        except Exception as exc:
            self.close()
            self.w.status.setText(str(exc))

    def apply(self, config):
        self.close()
        for item in self.keys:
            item.setEnabled(False)
            item.deleteLater()
        self.keys = []
        self.config = config
        self.mapping, self.held = {}, set()
        for key in self.actions:
            chord, kind, n = config.get(key, ["","CC",-1])
            if chord:
                item = QShortcut(QKeySequence.fromString(chord), self.w)
                item.activated.connect(lambda action=key: self.trigger(action))
                self.keys.append(item)
            if n >= 0:
                self.mapping[kind,n] = key
        if config.get("port") and self.mapping:
            try:
                import rtmidi
                self.port = rtmidi.MidiIn()
                self.port.open_port(self.port.get_ports().index(config["port"]))
                self.timer.start()
            except Exception:
                self.close()
                self.w.status.setText(_("MIDI-вход недоступен. Проверьте подключение педали."))

    def edit(self):
        from .studio import save, panel
        d, content = panel(self.w, _("Клавиши и MIDI-педаль"), 620)
        layout = QFormLayout()
        layout.setVerticalSpacing(8)
        layout.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        content.addLayout(layout)
        ports = QComboBox()
        ports.addItem(_("Выключено"), "")
        layout.addRow(_("Вход MIDI"), ports)
        error = QLabel(wordWrap=True)
        current = self.config.get("port", "")
        try:
            import rtmidi
            for p in rtmidi.MidiIn().get_ports():
                ports.addItem(p,p)
        except Exception as exc:
            error.setText(str(exc))
        if current and ports.findData(current)<0:
            ports.addItem(current + " (?)",current)
        ports.setCurrentIndex(ports.findData(current))
        layout.addRow(QLabel(_("Дополнительные сочетания с модификатором. Для MIDI укажите номер CC или ноты."),wordWrap=True))
        controls = {}
        for key,(label,fn) in self.actions.items():
            chord, kind, n = self.config.get(key, ["","CC",-1])
            sequence = QKeySequenceEdit(QKeySequence.fromString(chord))
            sequence.setMaximumSequenceLength(1)
            sequence.setClearButtonEnabled(True)
            mode = QComboBox()
            mode.addItems(["CC","Note"])
            mode.setCurrentText(kind)
            number = QSpinBox(minimum=-1, maximum=127, value=n, specialValueText="—")
            row = QHBoxLayout()
            row.setSpacing(8)
            controls[key] = (sequence,mode,number)
            for item in controls[key]:
                row.addWidget(item)
            mode.setMinimumWidth(85)
            number.setMinimumWidth(74)
            sequence.setToolTip(label)
            row.setStretch(0,1)
            layout.addRow(label,row)
        layout.addRow(error)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Cancel).setText(_("Отмена"))
        box.button(QDialogButtonBox.Ok).setText(_("Сохранить"))
        box.button(QDialogButtonBox.Ok).setObjectName("go")
        layout.addRow(box)
        box.rejected.connect(d.reject)
        def submit():
            used = {s.toString() for a in self.w.findChildren(QAction) for s in a.shortcuts()}
            config = {"port":ports.currentData()}
            assigned = set()
            for key,(field,mode,number) in controls.items():
                chord = field.keySequence().toString()
                control = mode.currentText(), number.value()
                if chord and (chord in used or not any(m in chord for m in ("Ctrl+","Alt+","Meta+"))):
                    error.setText(_("Выберите свободное сочетание с Ctrl, Alt или Command."))
                    return
                if control[1]>=0 and control in assigned:
                    error.setText(_("Уже назначено"))
                    return
                used.add(chord)
                assigned.add(control)
                config[key] = [chord,*control]
            save("controls", config)
            self.apply(config)
            d.accept()
        box.accepted.connect(submit)
        d.exec()


def mini(w):
    if getattr(w,"mini_player",None) is not None:
        w.mini_player.show()
        w.mini_player.raise_()
        return
    d = w.mini_player = QDialog(w, Qt.Tool | Qt.WindowStaysOnTopHint)
    d.setWindowTitle("Count-In")
    from .studio import decorate, meter
    decorate(d, 615, reusable=True)
    box = QVBoxLayout(d)
    box.setSpacing(7)
    row = QHBoxLayout()
    box.addLayout(row)
    row.setSpacing(5)
    title = QLabel(textFormat=Qt.PlainText)
    title.setMinimumWidth(132)
    position = QLabel(objectName="secondary")
    speed = QLabel(objectName="reading")
    progress = meter(4)
    progress.setRange(0,1000)
    box.addWidget(progress)
    controls = {}
    for key, text in [("prev","⏮"),("start","↤"),("play","▶"),("loop","↻"),("slower","−"),("faster","+"),("next","⏭")]:
        button = controls[key] = QPushButton(text,toolTip=w.controls.actions[key][0])
        button.clicked.connect(lambda checked=False, action=key: w.controls.trigger(action))
        button.setFixedSize(44 if key=="play" else 34, 36)
        button.setStyleSheet("padding:0;font-size:16px")
        button.setAccessibleName(button.toolTip())
        if key == "play":
            button.setObjectName("go")
        if key == "slower":
            row.addWidget(title,1)
            row.addWidget(position)
        if key == "faster":
            row.addWidget(speed)
        row.addWidget(button)
    expand = QPushButton("⤢", toolTip=_("Развернуть"))
    expand.setFixedSize(34,36)
    expand.setStyleSheet("padding:0;font-size:18px")
    def restore():
        d.close()
        w.showNormal() if w.isMinimized() else w.show()
        w.raise_()
        w.activateWindow()
    expand.clicked.connect(restore)
    row.addWidget(expand)
    def refresh():
        title.setText(title.fontMetrics().elidedText(w.title.text(),Qt.ElideRight,max(120,title.width())))
        title.setToolTip(w.title.text())
        t = w.wave.cursor_t if w.wave.cursor_t is not None else w._here()
        t = t or 0.
        length = w.current.duration if w.current else 0
        position.setText(f"{'−' if t<0 else ''}{int(abs(t))//60}:{int(abs(t))%60:02d}")
        speed.setText(f"{w.speed}%")
        progress.setValue(round(1000*min(1,max(0,t)/max(1,length))))
        controls["play"].setText("Ⅱ" if w.play_start is not None or w.want_play else "▶")
        controls["loop"].setEnabled(w.loop_b.isEnabled())
        controls["loop"].setCheckable(True)
        controls["loop"].setChecked(w.loop_on)
    timer = QTimer(d,interval=250,timeout=refresh)
    d.finished.connect(lambda: timer.stop())
    d.showEvent = lambda event: timer.start()
    refresh()
    d.show()
    timer.start()
