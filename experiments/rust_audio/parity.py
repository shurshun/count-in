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

    q = _countin_dsp.DeviceCallback(frames, inputs, 2, RATE)
    fn, data = q.address()
    process = ffi.cast("PaStreamCallback*", fn)
    times = ffi.new("PaStreamCallbackTimeInfo*")
    times.inputBufferAdcTime, times.outputBufferDacTime = 1., 1.015
    block = np.arange(frames*2, dtype="f").reshape(frames, 2)/(frames*64)
    length = 16*frames
    plan = _countin_dsp.MixPlan(length, 0, (1., 1.), (1., 1.))
    samples = np.concatenate([block+i/32 for i in range(16)])
    plan.add("music", _countin_dsp.Clip(samples), 0, (1., 1.))
    tape = _countin_dsp.Tape(length, inputs) if inputs else None
    q.publish(plan, length, RATE, [0, 1], 1., finish=True, ins=list(range(inputs)), tape=tape,
              trim=-15.)
    out = np.empty_like(block)
    source = block[:, :inputs].copy()

    def tick(flags=0):
        return process(ffi.from_buffer(source) if inputs else ffi.NULL, ffi.from_buffer(out),
                       frames, times, flags, ffi.cast("void *", data))

    for i in range(16):
        source += 1
        assert tick(6 if i == 0 else 0) == int(i == 15)
        np.testing.assert_array_equal(out, block+i/32)
    if inputs:
        captured = np.empty((length, inputs), "f")
        assert tape.read(0, captured) == length
        np.testing.assert_allclose(captured, np.concatenate([block[:, :inputs]+i+1 for i in range(16)]), atol=2e-6)
    calls, _, underflows, overflows, elapsed, errors = q.stats()
    assert (calls, underflows, overflows, errors) == (16, 1, 1, 0)
    assert elapsed > 0


def test_master_eq_from_aligned_seek_across_single_partition_hops():
    import sounddevice as sd

    ffi = sd._ffi
    x = np.random.default_rng(182).uniform(-.25, .25, (8192, 2)).astype("f")
    h = np.hanning(129)
    h /= h.sum()
    plan = _countin_dsp.MixPlan(len(x), 0, (.5, .75), (1., 1.))
    plan.add("music", _countin_dsp.Clip(x), 0, (1., 1.))
    plan.master(h)
    device = _countin_dsp.DeviceCallback(128, 0, 2, RATE)
    device.publish(plan, len(x), RATE, [0, 1], 1., transport=(1, 1024, 0, 0, False))
    fn, data = device.address()
    callback = ffi.cast("PaStreamCallback*", fn)
    times = ffi.new("PaStreamCallbackTimeInfo*")
    result = np.empty((6144, 2), "f")
    for block in np.split(result, 48):
        assert callback(ffi.NULL, ffi.from_buffer(block), 128, times, 0, ffi.cast("void *", data)) == 0
    reference = np.stack([np.convolve(lane, h, "same") for lane in x.T], axis=1)
    np.testing.assert_allclose(result, reference[1024:7168] * [.5, .75], atol=1e-7)


def test_device_rejects_invalid_buffers():
    import sounddevice as sd
    ffi = sd._ffi
    for layout in ((0, 0, 2), (128, 0, 0), (128, 129, 2)):
        with pytest.raises(ValueError):
            _countin_dsp.DeviceCallback(*layout, RATE)
    q = _countin_dsp.DeviceCallback(128, 1, 2, RATE)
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

class Port:
    """Drive PortAudio directly. No event loop, Qt timer or Python feeder."""
    def __init__(self, frames, inputs, outputs, **control):
        import sounddevice as sd
        from countin.native_audio import Control
        self.ffi = sd._ffi
        self.time = self.ffi.new("PaStreamCallbackTimeInfo*")
        self.frames = frames
        self.out = np.empty((frames, outputs), "f")
        self.owner = _countin_dsp.DeviceCallback(frames, inputs, outputs, RATE)
        self.control = Control(self.owner, (0, 1), **control)
        self.control.start()
        address, data = self.owner.address()
        self.callback = self.ffi.cast("PaStreamCallback*", address)
        self.data = self.ffi.cast("void *", data)

    def read(self, x=None, *, final=False):
        ffi = self.ffi
        self.time.outputBufferDacTime += self.frames/RATE
        self.time.inputBufferAdcTime += self.frames/RATE
        assert self.callback(ffi.NULL if x is None else ffi.from_buffer(x), ffi.from_buffer(self.out),
                             self.frames, self.time, 0, self.data) == int(final)
        return self.out.copy()


def test_device_gap_is_not_an_underflow(caplog):
    import time

    p = Player()
    p.sr, p.src = RATE, (np.full((2048, 2), .1, "f"), {})
    port = Port(128, 0, 2, player=p)
    try:
        port.read()
        assert port.owner.intervals() == (0, 0)
        time.sleep(.018)
        port.read()
        gaps, maximum = port.owner.intervals()
        assert gaps == 1 and maximum >= 10_000_000
        assert port.owner.stats()[2:4] == (0, 0)
    finally:
        with caplog.at_level("INFO", logger="countin"):
            port.control.close()
    assert "gap_2x=1 max_interval_ms=" in caplog.text


def test_six_lane_speed_switch_matches_offline():
    from countin.preview import stretch_preview

    x = np.random.default_rng(182).normal(0., .05, (5 * RATE + 31, 2)).astype("f")
    parts = {str(i): x * (.025 * i) for i in range(1, 6)}
    mix, lanes = stretch_preview(x, parts, None, RATE, 0., len(x)/RATE, .9, 0.,
                                 urgent=True, stream_at=1.75)
    assert mix.batch.ready >= round(1.75 * RATE) + RATE // 3
    expected, offline = stretch_preview(x, parts, None, RATE, 0., len(x)/RATE, .9, 0.)
    np.testing.assert_array_equal(mix[:], expected)
    for name, lane in lanes.items():
        np.testing.assert_array_equal(lane[:], offline[name])


@pytest.mark.parametrize("frames", [128, 256])
def test_independent_clock_and_clicks(frames):
    from countin.core import render
    rng = np.random.default_rng(223)
    x = rng.normal(0, .03, (2300, 2)).astype("f")
    hit = np.linspace(.12, 0., 69, dtype="f")
    bus = render.ClickBus([(render.Click(0., True), 212), (render.Click(.1, False), 549)], RATE)
    def player():
        p = Player()
        p.sr, p.src = RATE, (render.Preroll(x, 100), {"click": (bus, 7)})
        p.volume, p.click_pan = .3, -27
        p.ticks = [(127, hit)]
        p.periodic = (176., 201.5, hit)
        p.set_loop((101, 869), intro=hit)
        return p

    reference, p = player(), player()
    port = Port(frames, 0, 2, player=p)
    for i in range(27):
        out = np.empty_like(port.out)
        reference._fill(out, frames, None, SimpleNamespace(output_underflow=False))
        np.testing.assert_allclose(port.read(), out, atol=3e-6)
    port.control.poll()
    assert (p.pos, p.frames_played, p.laps) == (reference.pos, 27*frames, reference.laps)
    p.seek(305, [])
    port.read()
    assert p.pos == 305+frames
    port.control.close()


@pytest.mark.parametrize("sr", [44100, 96000])
@pytest.mark.parametrize("with_click", [False, True])
def test_device_sinc_window_across_loop_and_seek(sr, with_click):
    """Compare overlapping windows with a fresh, zero-padded convolution."""
    x = np.random.default_rng(174).uniform(-.2, .2, (173, 2)).astype("f")
    p = Player()
    p.sr, p.src = sr, (x, {})
    p.set_loop((0, len(x)))
    first = x.copy()
    if with_click:
        hit = np.linspace(.1, 0., 24, dtype="f")
        p.ticks = [(10, hit)]
        first[10:34] += hit[:, None]
    port = Port(128, 0, 2, player=p)
    padded = np.pad(x, ((15, 16), (0, 0)))
    source = np.pad(first, ((15, 16), (0, 0)))
    step = sr / RATE
    cutoff = .96 / max(1., step)
    pos = 0.
    for block in range(6):
        if block == 3:
            p.seek(5, [])
            pos = 5.
        expected = []
        for _ in range(port.frames):
            i = int(pos)
            phase = int((pos-i)*512 + .5) / 512
            t = np.arange(32) - 15 - phase
            h = np.sinc(t*cutoff) * (.5 + .5*np.cos(np.pi*t/16))
            expected.append((h / h.sum()) @ source[i:i+32])
            pos += step
            if pos >= len(x):
                source = padded
                pos -= len(x)
        np.testing.assert_allclose(port.read(), expected, atol=3e-7)
    port.control.close()


@pytest.mark.parametrize("solo", [set(), {"guitar"}, {"bass"}])
def test_native_mixer_matches_offline(solo):
    x = np.random.default_rng(219).uniform(-.2, .2, (30000, 2)).astype("f")
    p = Player()
    p.sr = RATE
    p.src = x, {"guitar": (x*.45, 15), "bass": (x*.25, -9)}
    p.pans = {"guitar": 33, "bass": -100}
    p.routing = {"guitar": .6, "bass": .75}, solo
    p.eq = {"guitar": LOW, "mix": OTHER}
    port = Port(128, 0, 2, player=p)
    expected = p._mix_segment(*p.src, 0, 128*100, (), False)
    actual = np.concatenate([port.read() for _ in range(100)])
    np.testing.assert_allclose(actual, expected, atol=3e-6)
    tap = np.empty((8192, 2), 'f')
    port.owner.spectrum(tap)
    p.eq.pop("mix")
    dry = p._mix_segment(*p.src, 0, len(actual), (), False)
    np.testing.assert_allclose(tap, dry[-len(tap):], atol=3e-6)
    port.control.close()


@pytest.mark.parametrize("frames", [128, 256])
def test_native_reamp_monitor_and_capture(frames):
    x = np.random.default_rng(225).uniform(-.25, .25, (frames*8, 3)).astype("f")
    cap = Capture(x[:, :2], RATE, 0, .75, dry=x[:, 2], inputs=(2, 1), outputs=(3, 1, 4))
    cap.monitor = True
    cap.processor = WetFilter(RATE, 2, OTHER, 1.)
    cap.di_processor = WetFilter(RATE, 1, LOW, 1.)
    cap.probe = 0, np.zeros((len(x), 2), "f")
    port = Port(frames, 3, 5, capture=cap)
    out = np.concatenate([port.read(part) for part in np.split(x, 8)])
    expected = .75*(x[:, :2] + WetFilter(RATE, 2, OTHER, 1.)(x[:, [2, 1]]))
    np.testing.assert_allclose(out[:, [3, 1]], expected, atol=3e-6)
    send = WetFilter(RATE, 1, LOW, 1.)(x[:, 2:])
    np.testing.assert_allclose(out[:, 4], send[:, 0]*cap.send_gain, atol=3e-6)
    assert not out[:, [0, 2]].any()
    port.control.poll()
    np.testing.assert_array_equal(cap.probe[1], x[:, [2, 1]])
    cap.capture_next()
    port.control.publish()
    for i, part in enumerate(np.split(x, 8)):
        port.read(part, final=i == 7)
    port.control.close()
    assert cap.origin == len(x) and cap.recorded == len(x)
    np.testing.assert_array_equal(cap.input[:len(x)], x[:, [2, 1]])

@pytest.mark.parametrize("block", [128, 256])
def test_duplex_without_ui_polling(block):
    # The whole performance, including the return tail, must survive even
    # when the main thread cannot update a single meter between start/stop.
    rng = np.random.default_rng(227)
    length = block*65 - 30
    mix = rng.normal(0, .05, (length, 2)).astype("f")
    x = rng.normal(0, .04, (block*66, 5)).astype("f")
    cap = Capture(mix, RATE, 0, .5, inputs=(0, 2, 3), outputs=(1, 4))
    port = Port(block, 5, 5, capture=cap)
    port.time.outputBufferDacTime = 80/RATE
    output = np.concatenate([port.read(part, final=i == 65) for i, part in enumerate(np.split(x, 66))])
    port.control.close()
    assert cap.delay == 80 and cap.recorded == length
    np.testing.assert_array_equal(cap.input[:len(x)], x[:, [0, 2, 3]])
    np.testing.assert_array_equal(output[:length, [1, 4]], mix*.5)
    assert not output[:, [0, 2, 3]].any() and not output[length:].any()


def test_latest_snapshot_and_continuous_extension():
    p = Player()
    samples = np.arange(12000, dtype="f").reshape(-1, 2)/16000
    p.sr, p.src = RATE, (samples[:2400], {})
    port = Port(128, 0, 2, player=p)
    port.read()
    p.seek(30, [])
    p.seek(701, [])
    np.testing.assert_array_equal(port.read(), samples[701:829])
    assert p.replace_buffer(samples, {}, lambda i: i, continuous=True)
    np.testing.assert_array_equal(port.read(), samples[829:957])
    assert p.pos == 957
    port.control.close()


def test_native_loop_clamp_and_count_in():
    p = Player()
    tone = np.arange(4096, dtype="f").reshape(2048, 2)/8000
    p.sr, p.src = RATE, (tone, {})
    port = Port(128, 0, 2, player=p)
    port.read()
    p.set_loop((700, 1000), clamp_position=True)
    np.testing.assert_array_equal(port.read(), tone[700:828])
    intro = np.full(32, .07, "f")
    p.set_loop((700, 1000), intro, start_intro=True)
    out = port.read()
    np.testing.assert_array_equal(out[:32, 0], intro)
    np.testing.assert_array_equal(out[32:], tone[700:796])
    assert p.pos == 796
    port.control.close()


@pytest.mark.parametrize("speed, semis, sr", [(.85, 0., 44100), (.9, 0., RATE), (.95, 0., RATE), (1.1, 3., RATE)])
def test_streaming_signalsmith_pitch_and_length(speed, semis, sr):
    from countin.core import render

    t = np.arange(2 * sr + 31) / sr
    x = (.15 * np.sin(2 * np.pi * 440 * t)).astype("f")[:, None]
    old = render._reference_stretch(x, sr, speed, semis)
    new = render.stretch(x, sr, speed, semis)
    assert new.shape == old.shape == (round(len(x) / speed), 1)
    assert abs(np.linalg.norm(new) / np.linalg.norm(old) - 1.) < .01
    peaks = []
    for samples in (old, new):
        spectrum = np.abs(np.fft.rfft(samples[:, 0] * np.hanning(len(samples))))
        peak = np.argmax(spectrum) * sr / len(samples)
        peaks.append(peak)
        assert abs(1200 * np.log2(peak / 440) - 100 * semis) < 5.
    assert abs(peaks[0] - peaks[1]) <= sr / len(new)


@pytest.mark.parametrize("block", [128, 256])
@pytest.mark.parametrize("limited", [False, True])
def test_progressive_mixer_before_all_pages_are_consumed(block, limited):
    from countin.core import render
    from countin.preview import stretch_preview

    x = np.random.default_rng(229).normal(0., .03, (RATE * 4, 2)).astype("f")
    parts = {"bass": x * .5, "guitar": x * .25}
    token = render._limited_dsp.set(limited)
    try:
        mix, stems = stretch_preview(x, parts, None, RATE, 0., 4., .95, 0., urgent=True, stream_at=.3)
    finally:
        render._limited_dsp.reset(token)
    cursor = round(.3 * RATE)
    lead = RATE * 7 // 4 if limited else RATE // 3
    assert isinstance(mix, render.StreamTrack) and mix.batch.ready >= cursor + lead
    assert all(v.batch is mix.batch for v in stems.values())
    player = Player()
    player.sr = RATE
    player.src = (render.Preroll(mix, 43), {k: (v, 43) for k, v in stems.items()})
    player.routing = ({"guitar": 0.}, set())
    port = Port(block, 0, 2, player=player)
    try:
        # Consume the guaranteed lead from the requested position without sleeping.
        player.seek(cursor + 43, [])
        result = np.concatenate([port.read() for _ in range(lead // block)])
        assert port.owner.stats()[1:4] == (0, 0, 0)
    finally:
        port.control.close()
    expected, offline = stretch_preview(x, parts, None, RATE, 0., 4., .95, 0.)
    np.testing.assert_array_equal(mix[:], expected)
    np.testing.assert_array_equal(stems["guitar"][:], offline["guitar"])
    target = np.pad(expected - offline["guitar"], ((43, 0), (0, 0)))
    np.testing.assert_allclose(result, target[cursor+43:cursor+43+len(result)], atol=2e-7)


def test_native_pages_span_cuts_and_tempo_edits():
    from countin.core import render, timeline

    clock = timeline.Timeline(3., .9, (timeline.Edit(.413, .737, None), timeline.Edit(1., 2., 1.)))
    tracks = [np.random.default_rng(i).normal(0., .03, (RATE * 3, 2)).astype("f") for i in range(3)]
    regions = list(clock.stretch_regions(RATE, 0., 3.))
    batch = _countin_dsp.Stretch(tracks, RATE, 0., regions, 1)
    n = round(RATE * clock.length)
    render._wait_stretch(batch, n, None)
    for lane, offline in enumerate(clock.audio(tracks, RATE, 0., 3., 0.)):
        np.testing.assert_allclose(batch.read(lane, 0, n), offline, atol=1e-7)
    with pytest.raises(ValueError):
        batch.read(0, 0, n + 1)
    with pytest.raises(ValueError):
        _countin_dsp.Stretch([tracks[0], tracks[1][1:]], RATE, 0., regions, 1)
