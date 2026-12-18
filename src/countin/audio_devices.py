"""Device and channel selection. Persist names, never transient PortAudio indices."""
import json
import logging
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass
from types import SimpleNamespace

import numpy as np
from PySide6.QtCore import QSettings

from .i18n import _
from .core import tone

KEY = "audio/routing"
BUFFERS = (0, 64, 128, 256, 512, 1024, 2048)
RATES = (44100, 48000, 88200, 96000, 176400, 192000)


def driver():
    if sys.platform == "win32":
        # sounddevice ships both DLLs. The ASIO build also provides WASAPI.
        os.environ.setdefault("SD_ENABLE_ASIO", "1")
    import sounddevice
    return sounddevice


@dataclass(frozen=True)
class Device:
    index: int
    api: str
    name: str
    inputs: int
    outputs: int
    rate: int

    @property
    def key(self):
        return f"{self.api} · {self.name}"

    @property
    def instrument(self):
        name = self.name.casefold()
        return self.inputs and not any(x in name for x in ("microphone", "микрофон", "built-in mic", "internal mic"))

    @property
    def cortex(self):
        return "quad cortex" in self.name.casefold() and min(self.inputs, self.outputs) >= 8


def devices(refresh=False):
    sd = driver()
    try:
        return _enumerate(sd, refresh)
    except sd.PortAudioError as exc:
        raise RuntimeError(str(exc)) from exc


def _enumerate(sd, refresh):
    if refresh:
        from .player import Player
        if not Player.streams:
            sd._terminate()
            sd._initialize()
    apis = sd.query_hostapis()
    return [Device(d["index"], apis[d["hostapi"]]["name"], d["name"], d["max_input_channels"],
                   d["max_output_channels"], round(d["default_samplerate"])) for d in sd.query_devices()]


def resolve(items, key, recording=False):
    matches = [d for d in items if d.key == key and (d.instrument if recording else d.outputs)]
    if len(matches) != 1:
        raise ValueError(_("Проверьте подключение и выбор интерфейса в настройках звука."))
    return matches[0]


@dataclass(frozen=True)
class Route:
    # Physical channels are one-based throughout the UI. Zero means disconnected.
    output: str = ""
    playback: tuple = (1, 2)
    input: str = ""
    di: int = 0
    wet: tuple = ()
    send: int = 0
    buffer: int = 0
    rate: int = 0
    profile: str = "balanced"

    @classmethod
    def load(cls):
        try:
            data = json.loads(QSettings().value(KEY, "{}"))
            route = cls(**data)
            if (isinstance(route.output, str) and isinstance(route.input, str)
                    and route.profile in PROFILES and route.buffer in BUFFERS and route.rate in (0, *RATES)
                    and len(route.playback) in (1, 2) and len(route.wet) <= 2
                    and all(type(c) is int and c >= 0 for c in (*route.playback, *route.wet, route.di, route.send))):
                return cls(**{**data, "playback": tuple(route.playback), "wet": tuple(route.wet)})
        except (ValueError, TypeError):
            pass
        return cls()

    def save(self):
        QSettings().setValue(KEY, json.dumps(asdict(self)))

    @classmethod
    def cortex(cls, device, swap=False):
        return cls(device.key, (1, 2), device.key, 3 if swap else 1, (1, 2) if swap else (3, 4), 5, 256)

    @property
    def record_inputs(self):
        return (self.di, *self.wet) if self.di else self.wet

    @property
    def record_label(self):
        return "DI + Wet" if self.di and self.wet else "Wet" if self.wet else "DI"

    def validate(self, items):
        out = resolve(items, self.output) if self.output else None
        if out:
            check_channels(self.playback + ((self.send,) if self.send else ()), out.outputs)
            if out.cortex and self.send and self.send < 5:
                raise ValueError(_("Для реампинга Cortex выберите USB 5–8."))
        elif self.send or self.playback != (1, 2):
            raise ValueError(_("Для выбора каналов укажите устройство вывода."))
        if self.input:
            src = resolve(items, self.input, True)
            if not self.record_inputs:
                raise ValueError(_("Сначала выберите гитарный вход в настройках звука."))
            check_channels(self.record_inputs, src.inputs)
            if not out or src.api != out.api or (src.api == "ASIO" and src != out):
                raise ValueError(_("Выберите вход и выход одного драйвера. Для ASIO нужен один интерфейс."))
            return src, out
        return None, out


def check_channels(channels, available):
    if len(set(channels)) != len(channels) or any(i < 1 or i > available for i in channels):
        raise ValueError(_("Каналы недоступны или пересекаются. Разделите DI и Wet, музыку и Reamp Send."))


def mapping(sd, device, channels, recording=False):
    """Return stream width, indices in the callback and native driver mapping."""
    width = device.inputs if recording else device.outputs
    check_channels(channels, width)
    physical = [ch-1 for ch in channels]
    logical = tuple(range(len(channels)))
    if device.api == "Core Audio":
        layout = physical
        if not recording:
            layout = [-1]*width
            for i, ch in enumerate(physical):
                layout[ch] = i
        return len(channels), logical, sd.CoreAudioSettings(channel_map=layout)
    if device.api == "ASIO":
        return len(channels), logical, sd.AsioSettings(channel_selectors=physical)
    # WASAPI and other hosts may require the full interleaved endpoint.
    return width, tuple(physical), None


def write_channels(output, channels, music):
    if tone.native is not None and output.dtype == music.dtype == np.float32 and len(channels) in (1, 2):
        tone.native.route(output, music, channels, (1., 1.), 1., None)
        return
    if len(channels) == 1:
        output[:, channels[0]] = music.mean(axis=1)
    else:
        output[:, channels[0]] = music[:, 0]
        output[:, channels[1]] = music[:, -1]


PROFILES = {"low": (128, "low"), "balanced": (256, .009), "safe": (512, .013)}


def stream_latency(route, default=None):
    # Core Audio rounds the latency hint up to a multiple of blocksize.
    # A zero hint asks for one hardware period when the user chose a size.
    if sys.platform == "darwin" and route.buffer:
        return 0.
    if default is not None:
        return default
    return "high" if route.profile == "safe" else "low"


def live_stream(stream):
    if (sys.platform in ("darwin", "win32")
            and (getattr(stream, "_ptr", None) or hasattr(stream, "native_callback"))
            and 0 < stream.blocksize <= 512):
        from .mac_audio import LiveStream
        return LiveStream(stream)
    return stream


class Monitor:
    info = ""
    device_frames = None
    cpu = 0.
    underruns = drops = 0

    def reset(self):
        self.cpu = 0.
        self.underruns = self.drops = 0

    def opened(self, stream):
        self.device_frames = None
        if sys.platform == "darwin" and getattr(stream, "_ptr", None):
            from .mac_audio import device_frames
            self.device_frames = device_frames(driver(), stream)
        if not all(hasattr(stream, name) for name in ("samplerate", "blocksize", "latency")):
            self.info = ""
            return
        latency = np.sum(stream.latency)
        period = str(stream.blocksize)
        if self.device_frames and self.device_frames != stream.blocksize:
            period += f" → {self.device_frames}"
        self.info = f"{stream.samplerate:g} Hz  ·  {period}  ·  {1000*latency:.1f} ms"

    def measure(self, started, frames, rate, status):
        elapsed = time.perf_counter() - started
        self.cpu += .05*(elapsed*rate/max(1, frames)-self.cpu)
        self.underruns += int(status.output_underflow)
        self.drops += int(getattr(status, "input_overflow", False))


monitor = Monitor()


def output_stream(sd, player, sr, channels):
    route = Route.load()
    player.output_notice = ""
    dev = None
    if route.output:
        items = devices()
        if any(d.key == route.output and d.outputs for d in items):
            dev = resolve(items, route.output)
        else:
            # Only playback may use the system output. Keep the saved DI,
            # Wet and send mapping intact for the next connection.
            default = sd.default.device[1]
            dev = next((d for d in items if d.index == default and d.outputs), None)
            if dev is None:
                raise ValueError(_("Нет доступного системного выхода. Проверьте настройки звука."))
            player.output_notice = _("{saved} недоступен. Воспроизведение через {device}.",
                                     saved=route.output, device=dev.name)
            route = Route(output=dev.key, playback=(1, 2) if dev.outputs >= 2 else (1,),
                          profile=route.profile)
    size, latency = PROFILES[route.profile]
    block = route.buffer or (size if player.low_latency or route.output or route.profile != "balanced" else 2048)
    kwargs = dict(samplerate=sr, channels=channels, dtype="float32", blocksize=block,
                  latency="low" if player.low_latency or block <= 512 else "high", callback=player._fill)
    if dev is not None:
        width, slots, extra = mapping(sd, dev, route.playback)
        rate = route.rate or dev.rate
        if rate != sr or slots != tuple(range(channels)) or width != channels:
            kwargs["callback"] = OutputAdapter(player, sr, rate, channels, slots)
            player.output_adapter = kwargs["callback"]
        kwargs.update(device=dev.index, samplerate=rate, channels=width, extra_settings=extra)
    buffered = sys.platform == "darwin" and (block <= 512 or route.profile == "safe")
    if buffered:
        kwargs["latency"] = stream_latency(route, latency)
    else:
        kwargs["latency"] = stream_latency(route, "high" if route.profile == "safe" else kwargs["latency"])
    if buffered and not native_available(sd, block):
        render = kwargs.pop("callback")
        stream = sd.OutputStream(**kwargs)
        monitor.opened(stream)
        return BufferedOutput(live_stream(stream), render, player)
    stream = device_stream(sd, **kwargs)
    monitor.opened(stream)
    return live_stream(stream)


def native_available(sd, block):
    available = (0 < block <= 8192 and hasattr(tone.native, "DeviceCallback")
                 and hasattr(sd, "_StreamBase") and hasattr(sd, "_ffi"))
    if not available and (getattr(sys, "frozen", False) or getattr(sd, "__name__", "") == "sounddevice"):
        raise RuntimeError("Count-In requires the native audio engine")
    return available


def device_stream(sd, *, channels, callback, capture=None, **config):
    """Use the same PortAudio instance, channel maps and stream lifetime as sounddevice."""
    duplex = isinstance(channels, tuple)
    if not native_available(sd, config["blocksize"]):
        factory = sd.Stream if duplex else sd.OutputStream
        return factory(channels=channels, callback=callback, **config)

    frames = config["blocksize"]
    inputs, outputs = channels if duplex else (0, channels)
    from .native_audio import Control
    if config["dtype"] != "float32":
        raise ValueError("Device callback requires float32")
    owner = tone.native.DeviceCallback(frames, inputs, outputs, config["samplerate"])
    if capture is not None:
        control = Control(owner, capture.outputs, capture=capture)
    elif isinstance(callback, OutputAdapter):
        callback.drained = True
        control = Control(owner, callback.slots, player=callback.player)
    else:
        control = Control(owner, tuple(range(outputs)), player=callback.__self__)
    address, data = owner.address()

    class DeviceStream(sd._StreamBase):
        def start(self):
            self.control.start()
            return super().start()

        def close(self, *args, **kwargs):
            try:
                return super().close(*args, **kwargs)
            finally:
                if hasattr(self, "control"):
                    self.control.close()

        def __del__(self):
            # PortAudio only borrows userdata. Even an abandoned active stream
            # must close before the owner of the Rust callback can be released.
            if hasattr(self, "native_callback") and not self.closed:
                self.close()

    stream = DeviceStream("duplex" if duplex else "output", channels=channels,
                          callback=sd._ffi.cast("PaStreamCallback*", address),
                          userdata=sd._ffi.cast("void *", data), **config)
    stream.native_callback = owner
    stream.control = control
    return stream


class BufferedOutput:
    """Core Audio consumes PortAudio's native queue without waiting for Python's GIL."""
    def __init__(self, stream, render, player):
        self.stream, self.render, self.player = stream, render, player
        self.latency = stream.latency
        self.stop_requested = threading.Event()
        self.worker = threading.Thread(target=self._feed, name="Count-In output", daemon=True)
        self.tail = 0.

    def start(self):
        self.stream.start()
        self.worker.start()

    @property
    def active(self):
        return self.worker.is_alive() and self.stream.active

    @property
    def draining(self):
        return time.monotonic() < self.tail

    def _feed(self):
        if sys.platform == "darwin" and threading.current_thread() is self.worker:
            import ctypes
            # Keep the feeder's short sleeps from being coalesced with background timers.
            ctypes.CDLL(None).pthread_set_qos_class_self_np(0x21, 0)  # QOS_CLASS_USER_INTERACTIVE
        stream = self.stream
        block, rate = stream.blocksize, stream.samplerate
        storage = np.empty((4 * block, stream.channels), np.float32)
        status = SimpleNamespace(output_underflow=False)
        timing = SimpleNamespace(currentTime=0.)
        try:
            while not self.stop_requested.is_set():
                free = stream.write_available
                if free < block:
                    if not stream.active or self.stop_requested.wait(min(.002, block/rate/3)):
                        break
                    continue
                # Catch up in one EQ pass, without waiting for a larger batch.
                n = min(len(storage), free // block * block)
                out = storage[:n]
                timing.outputBufferDacTime = max(0., self.latency - free/rate)
                if not self.player.rendered:
                    # Publish the tail before rendering can mark the source finished.
                    self.tail = time.monotonic() + timing.outputBufferDacTime + n/rate
                self.render(out, n, timing, status)
                if stream.write(out):
                    self.player.dry += 1
                    monitor.underruns += 1
        except Exception:
            logging.getLogger("countin").exception("Audio output stopped")

    def stop(self):
        self.stop_requested.set()
        self.worker.join()
        # Let the native queue drain. Aborting while Core Audio signals a
        # device-state change can deadlock AudioOutputUnitStop on macOS.
        self.stream.stop()

    def close(self):
        self.stream.close()


class OutputAdapter:
    """The player clock remains in source frames even on fixed-rate endpoints."""
    def __init__(self, player, sr, rate, channels, slots):
        self.player, self.sr, self.rate = player, sr, rate
        self.channels, self.slots = channels, slots
        self.pending = np.empty((0, channels), np.float32)
        self.scratch = self.pending
        self.converter = None
        if sr != rate:
            import soxr
            self.converter = soxr.ResampleStream(sr, rate, channels, quality="LQ")
        self.revision = player._transport_revision
        self.drained = False

    def _buffer(self, frames):
        if len(self.scratch) < frames:
            self.scratch = np.empty((max(2048, frames), self.channels), np.float32)
        return self.scratch[:frames]

    def __call__(self, out, n, timing, status):
        out.fill(0)
        if self.converter is None:
            music = self._buffer(n)
            self.player._fill(music, n, timing, status)
        else:
            revision = self.player._transport_revision
            if self.revision != revision:
                self.converter.clear()
                self.pending = self.pending[:0]
                self.revision = revision
                self.drained = False
            at = 0
            while at < n:
                if len(self.pending):
                    take = min(len(self.pending), n-at)
                    write_channels(out[at:at+take], self.slots, self.pending[:take])
                    self.pending = self.pending[take:]
                    at += take
                    continue
                if self.drained:
                    break
                count = max(128, round((n-at)*self.sr/self.rate))
                block = self._buffer(count)
                stamp = SimpleNamespace(currentTime=timing.currentTime, outputBufferDacTime=timing.outputBufferDacTime
                                        + (self.converter.delay()+at)/self.rate)
                self.player._fill(block, count, stamp, status)
                converted = self.converter.resample_chunk(block, last=self.player.done)
                self.pending = converted
                self.drained = self.player.done
            return
        write_channels(out[:len(music)], self.slots, music)
