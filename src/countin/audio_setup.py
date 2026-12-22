"""Shared audio routing page for preferences and the recording window."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QFrame, QGridLayout, QLabel, QPushButton,
                               QVBoxLayout)

from . import audio_devices as audio
from .i18n import _


def channel_options(n):
    return [(i,) for i in range(1, n+1)] + [(i, i+1) for i in range(1, n)]


def label(channels):
    return " / ".join(map(str, channels))


class AudioSetup(QFrame):
    def __init__(self, window):
        super().__init__(objectName="well")
        self.owner = window
        self.items = []
        self.loaded = self.busy = False
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self.profile = QPushButton("Quad Cortex mini", clicked=self.cortex, autoDefault=False)
        self.swap = QPushButton("Dry/Wet Swap", checkable=True, clicked=self.cortex, autoDefault=False)
        self.refresh = QPushButton(_("Обновить"), clicked=self.scan, autoDefault=False)
        from .studio import row
        row(layout, self.profile, self.swap, None, self.refresh)
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setVerticalSpacing(8)
        layout.addLayout(grid)

        def field(text):
            index = grid.rowCount()
            box = QComboBox()
            box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(10)
            box.setAccessibleName(text)
            grid.addWidget(QLabel(text), index, 0)
            grid.addWidget(box, index, 1)
            return box

        self.output = field(_("Устройство вывода"))
        self.playback = field(_("Воспроизведение"))
        self.input = field(_("Гитарный вход"))
        self.di = field("DI · Mono")
        self.wet = field("Wet · Return")
        self.send = field("Reamp · Send")
        self.rate = field(_("Частота дискретизации"))
        self.mode = field(_("Профиль"))
        for name, key in zip((_("Низкая задержка"), _("Баланс"), _("Надёжный")), audio.PROFILES):
            self.mode.addItem(name, key)
        self.mode.setToolTip(_("При ручном выборе буфера его размер сохраняется."))
        self.buffer = field(_("Буфер"))
        for n in audio.BUFFERS:
            self.buffer.addItem(str(n) if n else _("Авто"), n)
        self.output.currentIndexChanged.connect(self.changed)
        self.input.currentIndexChanged.connect(self.changed)
        self.status = QLabel(wordWrap=True, objectName="field")
        layout.addWidget(self.status)
        for box in (self.di, self.wet, self.send, self.buffer, self.mode, self.playback, self.rate):
            box.activated.connect(self.pending)
        self.apply = QPushButton(_("Применить"), objectName="go", autoDefault=False, clicked=self.commit)
        row(layout, QPushButton(_("Диагностика"), clicked=self.diagnostics, autoDefault=False), None, self.apply)

    def diagnostics(self):
        from PySide6.QtCore import QSettings, QThreadPool, QTimer
        from PySide6.QtWidgets import QMessageBox
        from . import audio_probe
        from .player import Player
        from .jobs import Job
        from .studio import panel, row, close_button
        route = self.selected()
        dialog, layout = panel(self, _("Диагностика"), 580)
        layout.addWidget(QLabel(route.output or _("Системный выход"), wordWrap=True))
        stats = QLabel()
        layout.addWidget(stats)
        message = QLabel(wordWrap=True)
        layout.addWidget(message)
        calibrate = QPushButton(_("Калибровка Wet"))
        check = QPushButton(_("Тест выхода"))
        reset = QPushButton(_("Сбросить"))
        row(layout, close_button(dialog), None, reset, check, calibrate)
        monitor = audio.monitor

        from . import reliability
        chart = reliability.graph(dialog)
        layout.insertWidget(2, chart)
        log = QLabel(wordWrap=True)
        layout.insertWidget(3, log)
        tune = QPushButton(_("Подобрать буфер выхода"))
        layout.insertWidget(4, tune)

        def show():
            chart.update()
            log.setText("\n".join(f"{sec//60:.0f}:{sec%60:05.2f}   IN +{i}   OUT +{o}"
                                  for sec, i, o in list(reliability.events)[-4:]))
            stats.setText((monitor.info or "—") + f"   ·   CPU {monitor.cpu:.1%}\n" +
                          _("Пропуски на выходе {a}  ·  Потери входа {b}", a=monitor.underruns, b=monitor.drops))

        def clear():
            monitor.reset()
            reliability.events.clear()
            reliability.history.clear()
            reliability.previous = None
            for dev in self.items:
                if dev.key == route.output:
                    QSettings().remove(audio_probe.key(route, route.rate or dev.rate))
            message.clear()
            show()

        def run(loopback, auto=False):
            if Player.streams:
                message.setText(_("Остановите воспроизведение перед тестом."))
                return
            if loopback:
                prompt = _("Подключите Send {send} к обработке и верните звук на Wet {wet}. "
                           "Убавьте громкость. Отправить тихий сигнал для замера?", send=route.send, wet=label(route.wet))
                if QMessageBox.question(dialog, calibrate.text(), prompt, QMessageBox.Yes | QMessageBox.No,
                                        QMessageBox.No) != QMessageBox.Yes:
                    return
            from PySide6.QtCore import QEventLoop
            task = Job(audio_probe.choose_buffer if auto else audio_probe.test, route, loopback)
            loop = QEventLoop()
            result, errors = [], []
            task.signals.done.connect(result.append)
            task.signals.failed.connect(errors.append)
            task.signals.done.connect(loop.quit, Qt.QueuedConnection)
            task.signals.failed.connect(loop.quit, Qt.QueuedConnection)
            dialog.setEnabled(False)
            Player.streams += 1
            try:
                QThreadPool.globalInstance().start(task)
                loop.exec(QEventLoop.ExcludeUserInputEvents)
            finally:
                Player.streams -= 1
                dialog.setEnabled(True)
            if errors:
                message.setText(errors[0])
            elif auto and result:
                self.buffer.setCurrentIndex(self.buffer.findData(result[0]))
                self.pending()
                message.setText(_("Проверено без сигнала. Буфер {n}. Нажмите «Применить».", n=result[0]))
            elif result and result[0]:
                rate, total, extra = result[0]
                QSettings().setValue(audio_probe.key(route, rate), extra)
                message.setText(f"Round trip {total:.2f} ms  ·  Wet {extra:+.2f} ms")
            else:
                message.setText(_("Тест завершён"))

        for dev in self.items:
            if dev.key == route.output:
                ms = audio_probe.correction(route, route.rate or dev.rate)
                message.setText(f"Wet {ms:+.2f} ms")
        reset.setToolTip(_("Сбросить счётчики и поправку Wet этого маршрута"))
        reset.clicked.connect(clear)
        tune.clicked.connect(lambda: run(False, True))
        check.clicked.connect(lambda: run(False))
        calibrate.setEnabled(bool(route.input and route.wet and route.send))
        calibrate.clicked.connect(lambda: run(True))
        timer = QTimer(dialog, interval=400, timeout=show)
        show()
        timer.start()
        dialog.exec()
        timer.stop()
        dialog.deleteLater()

    def load(self):
        if not self.loaded:
            self.scan()

    def scan(self):
        self.busy = True
        self.apply.setEnabled(False)
        self.profile.setEnabled(False)
        self.swap.setEnabled(False)
        try:
            self.items = audio.devices(refresh=True)
        except (ImportError, OSError, RuntimeError, ValueError) as e:
            self.status.setText(str(e))
            self.busy = False
            return
        self.loaded = True
        self.output.clear()
        self.input.clear()
        self.output.addItem(_("Системный выход"), "")
        self.input.addItem(_("Запись отключена"), "")
        for dev in self.items:
            if dev.outputs:
                self.output.addItem(f"{dev.name} · {dev.api} · {dev.outputs} out", dev.key)
            if dev.instrument:
                self.input.addItem(f"{dev.name} · {dev.api} · {dev.inputs} in", dev.key)
        self.cortex_device = next((d for d in sorted(self.items, key=lambda d:d.api != "ASIO") if d.cortex), None)
        for button in (self.profile, self.swap):
            button.setVisible(bool(self.cortex_device))
            button.setEnabled(bool(self.cortex_device))
        self.apply.setEnabled(True)
        self.set_route(audio.Route.load())

    def cortex(self):
        self.set_route(audio.Route.cortex(self.cortex_device, self.swap.isChecked()))

    def set_route(self, route):
        self.busy = True
        for box, key in ((self.output, route.output), (self.input, route.input)):
            if box.findData(key) < 0:
                box.addItem(_("Не подключено · {name}", name=key), key)
            box.setCurrentIndex(box.findData(key))
        self.mode.setCurrentIndex(self.mode.findData(route.profile))
        self.buffer.setCurrentIndex(self.buffer.findData(route.buffer))
        self.busy = False
        self.populate(route)
        self.swap.setChecked(bool(self.cortex_device and route.input == self.cortex_device.key
                                  and route.di == 3 and route.wet == (1, 2)))

    def changed(self):
        if not self.busy:
            self.swap.setChecked(False)
            current = self.selected()
            if self.sender() == self.output:
                self.populate(audio.Route(input=current.input, di=current.di, wet=current.wet))
            else:
                self.populate(audio.Route(output=current.output, playback=current.playback, send=current.send,
                                          rate=current.rate))

    def pending(self):
        if self.sender() in (self.di, self.wet):
            self.swap.setChecked(bool(self.cortex_device and self.input.currentData() == self.cortex_device.key
                                      and self.selected().di == 3 and self.selected().wet == (1, 2)))
        self.status.setText(_("Вход открывается только для записи или реампинга."))

    def populate(self, route):
        out = next((d for d in self.items if d.key == self.output.currentData()), None)
        src = next((d for d in self.items if d.key == self.input.currentData()), None)

        def choices(box, options, value, optional=False):
            box.clear()
            if optional:
                box.addItem(_("Отключено"), None)
            for v in options:
                box.addItem(label(v) if isinstance(v, tuple) else str(v), v)
            if value in options:
                box.setCurrentIndex(options.index(value) + int(optional))
            box.setEnabled(bool(options))

        choices(self.playback, channel_options(out.outputs) if out else [], route.playback)
        choices(self.di, list(range(1, src.inputs+1)) if src else [], route.di or (0 if route.wet else 1), True)
        choices(self.wet, channel_options(src.inputs) if src else [], route.wet, True)
        choices(self.send, list(range(5 if out.cortex else 1, out.outputs+1)) if out else [], route.send, True)
        self.rate.clear()
        self.rate.addItem(f"{_('Авто')} · {out.rate} Hz" if out else _("Авто"), 0)
        if out and not out.cortex:
            for hz in audio.RATES:
                self.rate.addItem(f"{hz} Hz", hz)
            self.rate.setCurrentIndex(max(0, self.rate.findData(route.rate)))
        self.rate.setEnabled(self.rate.count() > 1)
        missing = (self.output.currentData() and not out) or (self.input.currentData() and not src)
        self.apply.setEnabled(not missing)
        if missing:
            self.status.setText(_("Проверьте подключение и выбор интерфейса в настройках звука."))
        else:
            self.status.setText(_("Вход открывается только для записи или реампинга."))

    def selected(self):
        return audio.Route(self.output.currentData(), tuple(self.playback.currentData() or (1, 2)),
                           self.input.currentData(), self.di.currentData() or 0,
                           tuple(self.wet.currentData() or ()), self.send.currentData() or 0,
                           self.buffer.currentData(), self.rate.currentData() or 0, self.mode.currentData())

    def commit(self):
        try:
            route = self.selected()
            route.validate(self.items)
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        if route != audio.Route.load():
            self.owner._stop()
            route.save()
        self.status.setText(_("Маршрутизация сохранена."))


def configure(window, owner):
    from .studio import close_button, panel
    dialog, layout = panel(owner, _("Звук"), 570)
    setup = AudioSetup(window)
    layout.addWidget(setup)
    layout.addWidget(close_button(dialog), 0, Qt.AlignLeft)
    setup.load()
    dialog.exec()
