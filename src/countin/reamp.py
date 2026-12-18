"""Three synchronized audition lanes for the selected take."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QVBoxLayout, QPushButton, QLabel,
                               QComboBox, QSizePolicy)

from .editor_controls import Fader, GainLabel
from .i18n import _
from .practice_view import Pan
from .take_mix import ReampScene
from .theme import is_dark


class RouteLabel(QLabel):
    """Keep the device name readable even when the take list is open."""
    def __init__(self):
        super().__init__(objectName="secondary", alignment=Qt.AlignRight | Qt.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.summary = ""

    def describe(self, device, channels):
        self.summary = f"{device}  ·  {channels}"
        self.setToolTip(self.summary)
        self.fit()

    def fit(self):
        self.setText(self.fontMetrics().elidedText(self.summary, Qt.ElideRight, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()


class ReampDeck(QFrame):
    changed = Signal()

    def __init__(self, channel, strip, volume):
        super().__init__()
        self.scene = ReampScene()
        self.mine = channel
        self.mine_controls = []
        self.has_reference = False
        self.pans = []
        self.saved_pan = None
        self.direct = False
        self.stereo = True
        self.buttons = []
        self.gains = []
        self.previous = [0, 0]
        self.names = []
        top = QHBoxLayout(self)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)
        self.compare = {}
        for key, label in (("original", _("Оригинал")), ("mine", _("Моя гитара")), ("both", _("Обе"))):
            button = QPushButton(label, checkable=True)
            self.compare[key] = button
            button.clicked.connect(lambda on, k=key: self.choose(k))
            top.addWidget(button)
        self.spread = QPushButton("↔ " + _("Разнести"), checkable=True)
        self.spread.toggled.connect(self.set_spread)
        swap = _("Поменять гитары местами")
        self.swap = QPushButton("⇄", accessibleName=swap, toolTip=swap, clicked=self.swap_sides)
        top.addStretch()
        self.background = QComboBox(accessibleName=_("Сопровождение"))
        for key, label in (("mix", _("Микс")), ("minus", _("Без оригинала")),
                           ("click", _("Метроном")), ("none", _("Без фона"))):
            self.background.addItem(label, key)
        self.background.activated.connect(lambda index: self.accompany(self.background.itemData(index)))
        self.background.setItemData(self.background.findData("click"),
            _("Только клик. Выберите гитару, чтобы добавить её к метроному."), Qt.ToolTipRole)
        top.addWidget(self.background)
        top.addSpacing(8)
        top.addWidget(self.spread)
        top.addWidget(self.swap)
        self.controls = QFrame()
        self.controls.setFixedWidth(188)
        self.pan_strip = QFrame()
        self.pan_strip.setFixedWidth(46)
        dials = QVBoxLayout(self.pan_strip)
        dials.setContentsMargins(0, 23, 0, 5)
        dials.setSpacing(0)
        stack = QVBoxLayout(self.controls)
        stack.setContentsMargins(0, 23, 0, 5)
        stack.setSpacing(0)
        dark = is_dark(QApplication.instance())
        for i, (name, color, ch) in enumerate((
                (_("Минусовка"), "#68b9f0" if dark else "#0862aa", self.scene.backing),
                (_("Оригинал"), "#c39bff" if dark else "#7740bd", self.scene.reference),
                (_("Моя гитара"), "#4fdcc2" if dark else "#007662", channel))):
            lane = QFrame(objectName="channel")
            stack.addWidget(lane, 1)
            col = QVBoxLayout(lane)
            col.setContentsMargins(6, 1, 6, 1)
            col.setSpacing(0)
            title = QLabel(name)
            title.setStyleSheet(f"color:{color};font-weight:650;font-size:12px")
            self.names.append(title)
            line = QHBoxLayout()
            line.setSpacing(4)
            col.addLayout(line)
            line.addWidget(title, 1)
            mute, solo = (QPushButton(t, checkable=True, objectName=kind, accessibleName=label+" · "+name,
                                      toolTip=label+" · "+name)
                          for t, kind, label in (("M","mute",_("Заглушить")), ("S","solo",_("Соло"))))
            gain = Fader(name, volume.minimum(), volume.maximum())
            gain.unmute.connect(lambda button=mute: button.setChecked(False))
            gain.setStyleSheet(f"QSlider::sub-page:horizontal {{background:{color};border-radius:2px}}")
            gain.setValue(0)
            gain.setAccessibleName(_("Громкость") + " · " + name)
            gain.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            db = GainLabel(gain, 59)
            db.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.gains.append((gain, db))
            pan = Pan(name)
            self.pans.append(pan)
            dials.addWidget(pan, 1, Qt.AlignCenter)
            for b in (mute, solo):
                b.setFixedSize(24, 24)
                line.addWidget(b, 0, Qt.AlignVCenter)
            level = QHBoxLayout()
            level.setSpacing(4)
            level.addWidget(gain, 1)
            level.addWidget(db)
            col.addLayout(level)
            self.buttons.append((mute,solo))
            mute.toggled.connect(lambda on, j=i: self.toggle(j, 0, on))
            solo.toggled.connect(lambda on, j=i: self.toggle(j, 1, on))
            if i == 2:
                self.mine_controls = [gain, pan]
                for new, old in zip((mute,solo,pan,gain), (*strip.controls, volume)):
                    if new in (mute,solo):
                        new.toggled.connect(old.setChecked)
                        old.toggled.connect(new.setChecked)
                    else:
                        new.valueChanged.connect(old.setValue)
                        old.valueChanged.connect(new.setValue)
            else:
                pan.valueChanged.connect(lambda value, c=ch: setattr(c, "pan", value))
            gain.valueChanged.connect(lambda value, j=i, c=ch: self.level(j, c, value))
            self.level(i, ch, gain.value())
        self.sync()

    def monitoring(self, direct, stereo):
        self.direct, self.stereo = direct, stereo
        self.sync_spread()
        self.show_gain(2, self.mine)
        self.pans[2].setEnabled(not direct)
        self.names[2].parentWidget().setToolTip(
            _("Громкость и панорама Wet доступны при мониторинге через Count-In.") if direct else "")

    def sync_spread(self):
        if not self.stereo:
            reason = _("Для разнесения гитар выберите стереовыход.")
        elif not self.has_reference or self.scene.compare != "both" or not all(self.active[1:]):
            reason = _("Выберите «Обе» и включите обе гитары.")
        elif self.direct:
            reason = _("Отключите прямой мониторинг на устройстве и выберите Count-In для Wet.")
        else:
            reason = ""
        if reason:
            self.spread.setChecked(False)
        self.spread.setEnabled(not reason)
        self.spread.setToolTip(reason or _("Разнести гитары на 70%. Повторное нажатие вернёт прежнюю панораму."))
        self.swap.setEnabled(self.spread.isChecked())

    def set_spread(self, enabled):
        original, mine = self.pans[1:]
        if enabled:
            self.saved_pan = original.value(), mine.value()
            left, right = -70, 70
        else:
            left, right = self.saved_pan
            self.saved_pan = None
        original.setValue(left)
        mine.setValue(right)
        self.swap.setEnabled(enabled)

    def swap_sides(self):
        original, mine = self.pans[1:]
        previous = original.value()
        original.setValue(mine.value())
        mine.setValue(previous)

    def level(self, row, channel, value):
        # My guitar already follows the mixer strip, including mute at the bottom.
        if channel is not self.mine:
            bottom = value == self.gains[row][0].minimum()
            channel.level = 0. if bottom else 10**(value/20)
            if not bottom:
                self.previous[row] = value
            self.buttons[row][0].setChecked(bottom)
        self.show_gain(row, channel)

    def show_gain(self, row, channel):
        slider, db = self.gains[row]
        slider.show_level(channel.muted, db, editable=not (channel is self.mine and self.direct))

    def available(self, ready):
        if ready != self.has_reference:
            if ready and self.scene.compare == "mine" and self.scene.accompaniment == "mix":
                self.scene.accompaniment = "minus"
            if not ready:
                self.buttons[1][1].setChecked(False)
                if self.scene.compare in ("original", "both"):
                    self.scene.compare = "mine"
        self.has_reference = ready
        self.background.model().item(self.background.findData("minus")).setEnabled(ready)
        self.pans[1].setEnabled(ready)
        for b in (self.compare["original"], self.compare["both"]):
            b.setEnabled(ready)
            b.setToolTip("" if ready else _("Сначала подготовьте дорожки в микшере."))
        self.names[1].parentWidget().setEnabled(ready)
        if not ready and self.scene.accompaniment == "minus":
            self.scene.accompaniment = "mix"
        self.sync()

    def toggle(self, row, index, on):
        if on:
            self.buttons[row][1-index].setChecked(False)
        c = (self.scene.backing, self.scene.reference, self.mine)[row]
        c.muted, c.solo = (b.isChecked() for b in self.buttons[row])
        gain, _ = self.gains[row]
        if c is not self.mine and not c.muted and gain.value() == gain.minimum():
            gain.setValue(self.previous[row])
        self.show_gain(row, c)
        self.sync()

    def choose(self, key):
        self.scene.compare = key
        if self.scene.accompaniment in ("minus", "mix"):
            self.scene.accompaniment = "minus" if key=="mine" and self.has_reference else "mix"
        for i, (mute, solo) in enumerate(self.buttons):
            solo.setChecked(False)
            if i:
                mute.setChecked(False)
        self.sync()

    def accompany(self, key):
        self.scene.accompaniment = key
        self.buttons[0][0].setChecked(False)
        if key == "click":
            self.choose("none")
        else:
            self.choose("both" if key == "mix" and self.has_reference else "mine")

    def sync(self):
        active = [self.scene.audible(i, self.mine) for i in range(3)]
        self.active = active
        self.sync_spread()
        for i, title in enumerate(self.names):
            title.setEnabled(active[i])
        self.background.setCurrentIndex(self.background.findData(self.scene.accompaniment))
        for key, button in self.compare.items():
            button.setChecked(key == self.scene.compare and any(active[1:]))
        self.changed.emit()
