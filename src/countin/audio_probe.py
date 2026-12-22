"""Opt-in loopback measurement. Never monitor or store the return."""
import hashlib
import json
import time
from dataclasses import asdict

import numpy as np
from PySide6.QtCore import QSettings

from . import audio_devices as audio
from .i18n import _


def key(route, rate):
    data = json.dumps([asdict(route), rate], sort_keys=True)
    return "audio/loopback/" + hashlib.sha256(data.encode()).hexdigest()


def correction(route, rate):
    try:
        value = float(QSettings().value(key(route, rate), 0))
        return value if abs(value) <= 500 else 0.
    except (TypeError, ValueError):
        return 0.


def probe(rate):
    t = np.arange(round(rate*.09))/rate
    return (.003*np.sin(2*np.pi*(280*t + 17500*t*t))*np.hanning(len(t))).astype("float32")


def delay(signal, received, rate):
    error = ValueError(_("Нет чёткого возврата Wet. Проверьте маршрут и гейт."))
    if not np.isfinite(received).all() or np.max(np.abs(received)) >= .99:
        raise error
    n = 1 << (len(received)+len(signal)-1).bit_length()
    template = np.fft.rfft(signal, n).conj()
    norm = np.linalg.norm(signal)
    best = (0., 0)
    for channel in received.T:
        score = np.abs(np.fft.irfft(np.fft.rfft(channel, n)*template, n)[:len(channel)-len(signal)+1])
        i = int(score.argmax())
        level = np.linalg.norm(channel[i:i+len(signal)])
        if level > .0001 and score[i] > 8*np.median(score):
            best = max(best, (score[i]/(norm*level), i))
    if best[0] < .30:
        raise error
    return 1000*best[1]/rate


def choose_buffer(job, route, loopback=False):
    from dataclasses import replace
    for frames in (64, 128, 256, 512, 1024, 2048):
        candidate = replace(route, buffer=frames)
        try:
            for _pass in range(2):
                job.check_cancel()
                test(job, candidate, False, silent=True)
            return frames
        except (ValueError, RuntimeError, OSError, audio.driver().PortAudioError):
            continue
    raise ValueError(_("Аудиопоток остановлен. Проверьте интерфейс."))


def test(job, route, loopback, *, silent=False):
    sd = audio.driver()
    src, out = route.validate(audio.devices())
    if not out or (loopback and not (src and src.instrument and route.send and route.wet)):
        raise ValueError(_("Выберите интерфейс и каналы для проверки."))
    rate = route.rate or out.rate
    width, slots, dest = audio.mapping(sd, out, (route.send,) if loopback else route.playback)
    opts = dict(samplerate=rate, dtype="float32", blocksize=route.buffer or audio.PROFILES[route.profile][0],
                latency=audio.stream_latency(route))
    impulse = probe(rate)
    output = np.zeros((rate, width), np.float32)
    start = rate//5
    if not silent:
        for c in slots:
            output[start:start+len(impulse), c] = impulse
    if loopback:
        channels, inputs, source = audio.mapping(sd, src, route.wet, True)
        captured = np.zeros((rate, len(inputs)), np.float32)
    cursor = 0
    stamps = []
    dropped = False

    def callback(x, y, frames, timing, status):
        nonlocal cursor, dropped
        y.fill(0)
        count = min(rate-cursor, frames)
        y[:count] = output[cursor:cursor+count]
        if loopback:
            captured[cursor:cursor+count] = x[:count, inputs]
            stamps.append(timing.outputBufferDacTime-timing.inputBufferAdcTime)
        dropped |= bool(status.input_overflow or status.output_underflow)
        audio.monitor.underruns += int(status.output_underflow)
        audio.monitor.drops += int(status.input_overflow)
        cursor += count
        if cursor >= rate:
            raise sd.CallbackStop

    if audio.native_available(sd, opts["blocksize"]):
        from .takes import Capture
        cap = Capture(output[:, slots], rate, 0, 1., inputs=inputs if loopback else (), outputs=slots)
        cap.input = captured if loopback else None
        opts["capture"] = cap
    if loopback:
        stream = audio.device_stream(sd, device=(src.index, out.index), channels=(channels, width),
                                     extra_settings=(source, dest), callback=callback, **opts)
    else:
        stream = audio.device_stream(sd, device=out.index, channels=width, extra_settings=dest,
                                     callback=lambda *args: callback(None, *args), **opts)
    with stream:
        audio.monitor.opened(stream)
        deadline = time.monotonic()+3
        while stream.active and time.monotonic() < deadline:
            time.sleep(.02)
    if "capture" in opts:
        cursor, dropped = cap.pos, cap.overrun
        if cap.delay is not None:
            stamps.append(cap.delay/rate)
    if dropped or cursor < rate:
        raise ValueError(_("Аудиопоток остановлен. Проверьте интерфейс."))
    if not loopback:
        return None
    measured = delay(impulse, captured[start:], rate)
    extra = measured - 1000*float(np.median(stamps))
    if not 0 < measured <= 500 or not abs(extra) <= 500:
        raise ValueError(_("Нет чёткого возврата Wet. Проверьте маршрут и гейт."))
    return rate, measured, extra
