"""Exercise the packaged transport with a disconnected interface, even on headless runners."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import numpy as np
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest

from . import audio_devices as audio
from .core import analyze, tempo
from .session import Track


class Output:
    """In-memory PortAudio endpoint. Drive the real callback through its C ABI."""
    active = closed = False
    latency = 0.

    def __init__(self, kind, *, device, channels, blocksize, samplerate, callback, userdata, **kwargs):
        if (kind, device, channels, samplerate) != ("output", 1, 2, 48000):
            raise RuntimeError("Incorrect playback route")
        self.blocksize, self.samplerate = blocksize, samplerate
        self.callback, self.userdata = callback, userdata

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        self.closed = True

    def read(self):
        ffi = audio.driver()._ffi
        timing = ffi.new("PaStreamCallbackTimeInfo*")
        block = np.zeros((self.blocksize, 2), "f")
        if not self.active or self.callback(ffi.NULL, ffi.from_buffer(block), self.blocksize,
                                            timing, 0, self.userdata):
            raise RuntimeError("Playback interrupted")
        return block


def run(app):
    from .gui import Window, apply_icon, style_sheet
    from .core import cloud
    from . import update
    if cloud.AVAILABLE != (update.app_name(update.current_version()) == "Count-In Dev"):
        raise RuntimeError("Incorrect cloud access for this build")
    with TemporaryDirectory() as directory:
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, directory)
        app.setOrganizationName("Count-In tests")
        app.setApplicationName("Playback")
        apply_icon(app)
        app.setStyleSheet(style_sheet(app))
        if app.windowIcon().isNull():
            raise RuntimeError("Missing application icon")
        w = Window()
        try:
            exercise(app, w, Path(directory))
            _local_panels(app, w)
        finally:
            w.close()
    return 0


def _local_panels(app, w):
    from PySide6.QtCore import QTimer
    from . import fx_rack, midi_out, remote
    w._set_mode("play")
    visited = []
    def dismiss():
        modal = app.activeModalWidget()
        if modal:
            visited.append(modal.windowTitle())
            modal.reject()

    for trigger in (w.gap_b.click, lambda: midi_out.edit(w), lambda: fx_rack.edit(w), w.live_button.click):
        QTimer.singleShot(70, w, dismiss)
        trigger()
        app.processEvents()
    if len(visited) != 4:
        raise RuntimeError(f"Unavailable practice panels: {visited}")
    remote.open_panel(w)
    w.remote_panel.close()


@contextmanager
def test_output():
    driver = audio.driver

    class ExclusiveOutput(Output):
        current = None

        def start(self):
            previous = ExclusiveOutput.current
            if previous is not None and (previous.active or not previous.closed):
                raise RuntimeError("Two live output streams")
            super().start()
            ExclusiveOutput.current = self

    endpoint = SimpleNamespace(_ffi=driver()._ffi, _StreamBase=ExclusiveOutput, _initialize=lambda: None,
        _terminate=lambda: None, default=SimpleNamespace(device=(-1, 1)),
        query_hostapis=lambda: [{"name": "Test"}],
        query_devices=lambda: [dict(index=1, hostapi=0, name="System", max_input_channels=0,
                                     max_output_channels=2, default_samplerate=48000)])
    audio.driver = lambda: endpoint
    try:
        yield ExclusiveOutput
    finally:
        ExclusiveOutput.current = None
        audio.driver = driver


def exercise(app, w, directory):
    with test_output():
        return _play_stop(app, w, directory)


def _play_stop(app, w, directory):
    route = audio.Route(output="Test · Unplugged", input="Test · Unplugged", di=1, send=5)
    route.save()
    w.show()
    w.stack.setCurrentIndex(1)
    beats = np.arange(0., 8., .5)
    analysis = analyze.Analysis(beats, beats[::4], 120., 0., 1., 1., 1., 4)
    w.current = Track(directory / "tone.wav", analysis, duration=8.,
                      sections=[tempo.Section(0., 120., "4/4", 0.)])
    w.sr = 44100
    tone = .1 * np.sin(2 * np.pi * 440 * np.arange(8*w.sr) / w.sr)
    w.pcm = np.column_stack((tone, tone)).astype("f")
    w.wave.set_env(np.ones(8000), 8.)
    w._regrid()
    w._enable()
    app.processEvents()
    for switch in (w.count_enabled, w.click_all, w.fill):
        if switch.isChecked():
            QTest.mouseClick(switch, Qt.LeftButton)
    if not w.play_b.isVisible() or not w.play_b.isEnabled():
        raise RuntimeError("Play unavailable")
    pressed = time.monotonic()
    QTest.mouseClick(w.play_b, Qt.LeftButton)
    deadline = pressed + 20
    while w.player.stream is None and w.want_play and time.monotonic() < deadline:
        QTest.qWait(15)
    stream = w.player.stream
    if stream is None or not w.play_timer.isActive() or not w.player.output_notice:
        raise RuntimeError("Play failed: " + w.status.text())
    start = w.lcd_time.text()
    blocks = []
    first_signal = None
    for _ in range(48):
        blocks.append(stream.read())
        if first_signal is None and np.max(np.abs(blocks[-1])) > .001:
            first_signal = time.monotonic() - pressed
        QTest.qWait(6)
    samples = np.concatenate(blocks)[:, 0]
    crossings = np.count_nonzero((samples[:-1] < 0) & (samples[1:] >= 0))
    if (not np.all(np.isfinite(samples)) or np.max(np.abs(samples)) < .001
            or abs(crossings - 440 * len(samples) / stream.samplerate) > 5
            or w.player.pos <= 0 or w.lcd_time.text() == start):
        raise RuntimeError("Missing test tone or stalled playback clock")
    _switch(app, w, directory, stream)
    stream = w.player.stream
    QTest.mouseClick(w.play_b, Qt.LeftButton)
    if (stream.active or not stream.closed or w.player.stream is not None
            or w.play_timer.isActive() or audio.Route.load() != route):
        raise RuntimeError("Stop failed or playback changed the saved interface")
    return first_signal


def _switch(app, w, directory, song):
    import soundfile as sf
    from PySide6.QtWidgets import QPushButton
    from .core import songs

    def until(predicate):
        end = time.monotonic() + 10
        while not predicate():
            if time.monotonic() > end or app.activeModalWidget() is not None:
                raise RuntimeError("Transport switch stalled: " + w.status.text())
            QTest.qWait(10)

    w.current.key = "switch"
    folder = directory / "takes" / w.current.key / f"{w.sr}-0-{len(w.pcm)}"
    folder.mkdir(parents=True, exist_ok=True)
    sf.write(folder / "take-test.wav", .1*np.sin(2*np.pi*880*np.arange(96000)/48000), 48000)
    previous = songs.folder
    songs.folder = lambda: directory / "songs"
    try:
        QTest.mouseClick(w.mode_buttons.group.button(1), Qt.LeftButton)
        panel = w.take_panel
        until(panel.can_play)
        for button in (w.mix_shortcut, w.mix_shortcut, w.mode_buttons.group.button(2),
                       w.mode_buttons.group.button(0), w.mode_buttons.group.button(1)):
            QTest.mouseClick(button, Qt.LeftButton)
            app.processEvents()
            if not song.active or w.player.stream is not song or not np.any(song.read()):
                raise RuntimeError("Mode switch interrupted playback")
        if not panel.isVisible() or w._take_mode != "record":
            raise RuntimeError("Record did not reopen")
        QTest.mouseClick(panel.findChild(QPushButton, "go"), Qt.LeftButton)
        until(panel.busy)
        take = audio.driver()._StreamBase.current
        if not song.closed or w.player.stream is not None or take is song:
            raise RuntimeError("Song still playing over the take")
        blocks = np.concatenate([take.read() for _ in range(40)])[:, 0]
        spectrum = np.abs(np.fft.rfft(blocks))
        if not np.isfinite(spectrum).all() or spectrum[round(880*len(blocks)/48000)] < .001*len(blocks):
            raise RuntimeError("Missing take tone")
        QTest.mouseClick(w.play_b, Qt.LeftButton)
        until(lambda: w.player.stream is not None)
        if panel.busy() or not take.closed or not np.any(w.player.stream.read()):
            raise RuntimeError("Take still playing over the song")
    finally:
        songs.folder = previous
