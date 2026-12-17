"""Compare the packaged backend and the NumPy fallback on identical input."""
from types import SimpleNamespace

import numpy as np
import pytest
import _countin_dsp

from countin.core import tone
from countin.player import Player
from countin.take_eq import WetFilter
from countin.takes import Capture

RATE = 48000


def test_default_backend():
    assert tone.native is _countin_dsp


@pytest.mark.parametrize("frames", [128, 256])
@pytest.mark.parametrize("inputs", [0, 1, 2])
def test_device_transport(frames, inputs):
    """Call the actual PortAudio ABI including the final block and an xrun."""
    import sounddevice as sd
    ffi = sd._ffi

    def render(x, y, adc, now, dac, flags):
        assert dac-adc == pytest.approx(.015)
        assert flags == (6 if i == 0 else 0)
        if inputs:
            np.testing.assert_array_equal(x, source)
        else:
            assert x is None
        y[:] = block+i
        return i == 15

    q = _countin_dsp.DeviceCallback(frames, inputs, 2, RATE, render)
    fn, data = q.address()
    process = ffi.cast("PaStreamCallback*", fn)
    times = ffi.new("PaStreamCallbackTimeInfo*")
    times.inputBufferAdcTime, times.outputBufferDacTime = 1., 1.015
    block = np.arange(frames*2, dtype="f").reshape(frames, 2)
    out = np.empty_like(block)
    source = block[:, :inputs].copy()

    def tick(flags=0):
        return process(ffi.from_buffer(source) if inputs else ffi.NULL, ffi.from_buffer(out),
                       frames, times, flags, ffi.cast("void *", data))

    for i in range(16):
        source += 1
        assert tick(6 if i == 0 else 0) == int(i == 15)
        np.testing.assert_array_equal(out, block+i)
    calls, _, underflows, overflows, elapsed, errors = q.stats()
    assert (calls, underflows, overflows, errors) == (16, 1, 1, 0)
    assert elapsed > 0


def test_device_rejects_invalid_buffers():
    import sounddevice as sd
    ffi = sd._ffi
    for layout in ((0, 0, 2), (128, 0, 0), (128, 129, 2)):
        with pytest.raises(ValueError):
            _countin_dsp.DeviceCallback(*layout, RATE, None)
    q = _countin_dsp.DeviceCallback(128, 1, 2, RATE, None)
    fn, data = q.address()
    process = ffi.cast("PaStreamCallback*", fn)
    times = ffi.new("PaStreamCallbackTimeInfo*")
    out = ffi.new("float[]", 256)
    for frames in (128, 256):
        assert process(ffi.NULL, out, frames, times, 0, ffi.cast("void *", data)) == 2
    assert q.stats()[-1] == 2


LOW = (("peaking", 62.5, -3., 8.),)
OTHER = (("highshelf", 3100., 3., .7), ("lowpass", 15000., 0., .8))


def compare(run, tolerance=2e-6):
    saved = tone.native
    try:
        outputs = []
        for backend in (None, _countin_dsp):
            tone.native = backend
            tone.impulse.cache_clear()
            tone.transfer.cache_clear()
            outputs.append(run())
        for a, b in zip(*outputs, strict=True):
            assert np.isfinite(b).all()
            np.testing.assert_allclose(b, a, atol=tolerance, rtol=0)
    finally:
        tone.native = saved
        tone.impulse.cache_clear()
        tone.transfer.cache_clear()


@pytest.mark.parametrize("kind", tone.TYPES)
def test_curves(kind):
    curve = ((kind, 125., 4., 3.),) + OTHER
    compare(lambda: [tone.response(np.arange(24001.), curve),
                     tone.impulse(RATE, curve), tone.transfer(RATE, curve, 16384)], 2e-10)


@pytest.mark.parametrize("channels", [1, 2])
def test_stem_eq_and_moving_wet(channels):
    x = np.random.default_rng(219).normal(0., .1, (30000, channels)).astype("f")
    def run():
        result = [tone.parametric(x, RATE, LOW, i, i+128) for i in (0, 17, 10000, len(x)-128)]
        filt = WetFilter(RATE, channels, LOW, 1.)
        result.append(filt(x[::2][:257]))
        for size in (1, 127, 128, 256, 2048, 4100):
            filt = WetFilter(RATE, channels, OTHER, .85, previous=filt)
            result.append(filt(x[300:300+size]))
        return [*result, filt.history]
    compare(run)


def test_cached_monitor_mix():
    x = np.random.default_rng(219).uniform(-.4, .4, (120000, 2)).astype("f")
    hit = np.linspace(.8, -.8, 200, dtype="f")
    def run():
        p = Player()
        p.sr = RATE
        p.pans = {"guitar": 33, "bass": -100}
        p.preview_gain = .73
        stems = {"guitar": (x*.45, 15), "bass": (x*.25, -9)}
        result = []
        for solo in (set(), {"guitar"}, {"bass"}):
            p.routing = {"guitar": .6, "bass": .75}, solo
            for settings in ({}, {"mix": LOW}, {"guitar": LOW, "mix": LOW}):
                p.eq = settings
                for i in (0, 128, 60000, len(x)-128):
                    result.append(p._mix_segment(x, stems, i, i+128, [(i-16, hit)], False))
        return result
    compare(run)


@pytest.mark.parametrize("loop", [False, True])
def test_routes(loop):
    x = np.random.default_rng(219).uniform(-1.4, 1.4, (530, 2)).astype("f")
    time = SimpleNamespace(inputBufferAdcTime=0., outputBufferDacTime=.001)
    status = SimpleNamespace(input_overflow=False, output_underflow=False)
    def run():
        cap = Capture(x, RATE, 0., 1., dry=x[:, 0] if loop else None,
                      inputs=(1, 0) if loop else (1,), outputs=(3, 1, 4) if loop else (3, 1))
        cap.monitor = True
        result = []
        for i in range(6):
            if loop and i == 1:
                cap.capture_next()
            cap.with_mix = i != 2
            cap.send_gain = .3 if i < 3 else .1
            out = np.empty((128, 5), dtype="f")
            done = cap.block(x[:128], out, time, status)
            result.extend([out, cap.peaks, np.array(cap.clipped, dtype=int), int(done)])
        return [*result, cap.input]
    compare(run)


@pytest.mark.parametrize("channels", [1, 2, 6])
def test_device_peak_and_clip(channels):
    samples = np.random.default_rng(220).normal(size=(32, channels)).astype("f")
    samples[1:4, 0] = [np.nan, np.inf, -np.inf]

    def run():
        p = Player()
        p.src = samples, {}
        p.sr, p.volume = RATE, .81
        device = np.full((48, channels * 2), 42., dtype="f")
        p._fill(device[:, ::2], len(device), None, SimpleNamespace(output_underflow=False))
        assert p.done and p.bad == 1 and np.all(device[:, 1::2] == 42.)
        assert not device[32:, ::2].any() and np.max(abs(device[:, ::2])) == 1.
        return [device, p.master_peak]

    compare(run)


def test_click_tails_route_change_and_loop():
    from countin.core import render

    x = np.zeros((4096, 2), dtype="f")
    bus = render.ClickBus([(render.Click(0., True), 111), (render.Click(.1, False), 286)], RATE)
    hit = np.linspace(.2, 0., 180, dtype="f")

    def run():
        p = Player()
        p.sr, p.src = RATE, (render.Preroll(x, 100), {"click": (bus, 7)})
        p.ticks = [(95, hit)]
        p.click_pan = -37
        p.set_loop((110, 502), intro=hit)
        p.preview_gain = .6
        result = []
        for level in (.75, .75, .4, 0., 1., 1., .3):
            p.routing = {"click": level}, set()
            out = np.empty((128, 2), dtype="f")
            p._fill(out, 128, None, SimpleNamespace(output_underflow=False))
            result.extend((out, p.click_peak))
        assert p.laps and np.any(result[0])
        return result

    compare(run)


@pytest.mark.parametrize("width", [1, 2])
def test_panned_monitor_and_send(width):
    from countin.take_mix import LiveMix, TakeChannel

    x = np.random.default_rng(220).uniform(-.4, .4, (256, width)).astype("f")
    backing = np.zeros((256, 2), dtype="f")

    def run():
        channel = TakeChannel(level=.8)
        bus = LiveMix(Player(), channel, RATE, backing, {})
        cap = Capture(backing, RATE, 0., .7)
        result = []
        for pan in (-100, 80, 0):
            channel.pan = pan
            for n in (1, 128):
                audio = bus.guitar(x[:n])
                dest = np.zeros((n, 5), dtype="f")
                dest[:, 4] = .125
                cap.add_guitar(dest, (2,) if width == 1 else (3, 1), audio)
                assert np.all(dest[:, 4] == .125)
                result.extend((dest, channel.peak))
        return result

    compare(run)
