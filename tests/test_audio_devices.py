from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from countin import audio_devices as audio
from countin.player import Player
from countin.takes import Capture, save_take

QC = audio.Device(3, "Core Audio", "Quad Cortex mini", 8, 8, 48000)
STATUS = SimpleNamespace(output_underflow=False, input_overflow=False)
TIME = SimpleNamespace(inputBufferAdcTime=0., currentTime=0., outputBufferDacTime=2/48000)


@pytest.mark.parametrize("profile", list(audio.PROFILES))
def test_explicit_core_audio_period_wins_over_profile(monkeypatch, profile):
    route = audio.Route(buffer=128, profile=profile)
    monkeypatch.setattr(audio.sys, "platform", "darwin")
    for frames in (128, 256):
        fixed = replace(route, buffer=frames)
        assert audio.stream_latency(fixed) == audio.stream_latency(fixed, .009) == 0.
    assert audio.stream_latency(replace(route, buffer=0), .009) == .009
    monkeypatch.setattr(audio.sys, "platform", "win32")
    assert audio.stream_latency(route) == ("high" if profile == "safe" else "low")


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_live_stream_restores_runtime_after_last_close(monkeypatch, platform):
    import gc
    import sys
    from countin import mac_audio
    events = []
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(mac_audio, "_activity", lambda: lambda: events.append("end"))
    before = sys.getswitchinterval(), gc.get_threshold()
    a = audio.live_stream(SimpleNamespace(_ptr=1, blocksize=128, close=lambda: events.append("a")))
    b = audio.live_stream(SimpleNamespace(_ptr=2, blocksize=256, close=lambda: events.append("b")))
    try:
        a.close()
        a.close()
        assert events == ["a"]
        assert sys.getswitchinterval() <= .00075
        assert gc.get_threshold()[:2] == before[1][:2]
        assert gc.get_threshold()[2] == 2**31-1
    finally:
        b.close()
    assert events == (["a", "b", "end"] if platform == "darwin" else ["a", "b"])
    assert (sys.getswitchinterval(), gc.get_threshold()) == before


def test_native_stream_leaves_python_runtime_alone(monkeypatch):
    import gc
    import sys
    from countin import mac_audio
    monkeypatch.setattr(mac_audio, "_activity", lambda: None)
    before = sys.getswitchinterval(), gc.get_threshold()
    stream = audio.live_stream(SimpleNamespace(native_callback=object(), blocksize=128, close=lambda: None))
    try:
        assert (sys.getswitchinterval(), gc.get_threshold()) == before
    finally:
        stream.close()
    assert (sys.getswitchinterval(), gc.get_threshold()) == before


def test_record_and_reamp_speed_and_trim(tmp_path):
    from countin import takes, take_editor as editor
    w = SimpleNamespace(settings=lambda: SimpleNamespace(speed=.9), loop=(2., 11.), loop_on=True, loop_rate=.8)
    assert takes.recording_speed(w, w.loop) == 80
    pct = takes.recording_speed(w, (0., 9.))
    assert pct == 90
    sr, out = 44100, 48000
    music = np.zeros((9*sr, 2), dtype='f')
    music[::sr] = .2
    slow = takes.stretch_mix(music, sr, pct)
    assert len(slow) == 10*sr
    assert np.argmax(abs(slow[4*sr:5*sr, 0]))/sr == pytest.approx(4/.9-4, abs=.02)
    di = np.zeros(out*10, dtype='f')
    di[3*out:7*out] = .125
    lo, hi = editor.padded(editor.signal_span(di, out), len(di), out, 1)
    assert lo == out*2 and out*8 <= hi <= out*8+480
    backing = takes.mix_slice(slow, sr, 0., lo, hi, out)
    loop = Capture(takes.resample(backing, sr, out), out, 0, 1., inputs=(0,), outputs=(0,1,2),
                   dry=di[lo:hi], send_db=0)
    assert len(loop.backing) == len(loop.dry)
    loop.capture_next()
    output = np.zeros((hi-lo+2, 3), 'f')
    assert loop.block(output[:, :1].copy(), output, TIME, STATUS)
    np.testing.assert_array_equal(output[:-2, 2], di[lo:hi])
    np.testing.assert_allclose(output[:-2, :2], loop.backing)
    wav = save_take(tmp_path, loop, out, hi-lo, speed=pct, offset=lo/out)
    assert editor.timing(wav) == (90, 2.)
    np.testing.assert_array_equal(takes.mix_slice(slow, sr, editor.timing(wav)[1], 0, hi-lo, out), backing)
    assert editor.timing(tmp_path/'take-old.wav') == (100, 0.)


def test_take_edits_preserve_wav_and_do_not_overwrite(tmp_path):
    from countin import take_editor as editor
    path = tmp_path/'take-demo.wav'
    data = np.zeros(48000, 'f')
    assert editor.signal_span(data, 48000) == (0, len(data))
    sf.write(path, data, 48000)
    before = path.read_bytes()
    editor.commit(path, (12, 34000))
    removed = editor.move_take(path)
    assert not list(tmp_path.glob('*.wav'))
    path.write_bytes(b'other')
    with pytest.raises(OSError):
        editor.move_take(removed, restore=True)
    assert path.read_bytes() == b'other'
    path.unlink()
    editor.move_take(removed, restore=True)
    assert path.read_bytes() == before
    assert editor.bounds(path, len(data)) == (12, 34000)
    assert editor.bounds(path, 1000) == (0, 1000)


def test_take_preview_preserves_transients_and_empty_space(tmp_path):
    from countin.jobs import Job
    from countin.take_editor import thumbnail
    audio_data = np.zeros((48001, 3), dtype="f")
    audio_data[:, 0] = .5
    audio_data[-1, -1] = -.25
    path = tmp_path / "reamp-take.wav"
    sf.write(path, audio_data, 48000)
    peaks = thumbnail(Job(thumbnail), path)
    assert 0 < len(peaks) <= 256
    assert not peaks[:-1].any() and peaks[-1] == 1.
    sf.write(path, audio_data[:, 1], 48000)
    assert not thumbnail(Job(thumbnail), path).any()


def test_buffered_output_drains_last_sample_before_finishing():
    import time
    player = Player()
    signal = np.zeros((260, 2), dtype="f")
    signal[-1] = .25
    player.src, player.sr = (signal, {}), 48000
    class Sink:
        samplerate, blocksize, channels = 48000, 256, 2
        latency, write_available, active = .1, 256, True
        blocks = []

        def write(self, data):
            self.blocks.append(data.copy())
            if len(self.blocks) == 2:
                self.active = False
                self.write_available = 0
            return len(self.blocks) == 1

    sink = Sink()
    player.stream = audio.BufferedOutput(sink, player._fill, player)
    player.stream._feed()
    assert player.rendered and not player.finished
    assert player.dry == 1
    out = np.concatenate(sink.blocks)
    np.testing.assert_array_equal(out[:len(signal)], signal)
    assert not out[len(signal):].any()
    player.stream.tail = time.monotonic() - .1
    assert player.finished


def test_buffered_output_catches_up_without_waiting_or_skipping():
    signal = np.arange(7 * 64 * 2, dtype="f").reshape(-1, 2) / 1024
    player = Player()
    player.src, player.sr = (signal, {}), 48000
    chunks = []
    def write(data):
        chunks.append(data.copy())
        sink.write_available -= len(data)
        return False

    sink = SimpleNamespace(samplerate=48000, blocksize=64, channels=2, latency=.1,
                           write_available=len(signal)+12, active=False, write=write)
    audio.BufferedOutput(sink, player._fill, player)._feed()
    assert [len(c) for c in chunks] == [256, 192]
    np.testing.assert_array_equal(np.concatenate(chunks), signal)
    assert player.rendered and not player.dry


def test_playback_uses_system_output_until_cortex_returns(monkeypatch):
    saved = replace(audio.Route.cortex(QC), playback=(3, 4), rate=48000, buffer=128)
    phones = audio.Device(7, "Core Audio", "Headphones", 0, 2, 44100)
    items = [replace(phones, index=4, name="Speakers"), phones]
    sd = SimpleNamespace(default=SimpleNamespace(device=(-1, 7)), CoreAudioSettings=dict)
    monkeypatch.setattr(audio.Route, "load", staticmethod(lambda: saved))
    monkeypatch.setattr(audio, "devices", lambda: items)
    monkeypatch.setattr(audio, "native_available", lambda *args: True)
    def opened_stream(sd, **kwargs):
        # PortAudio accepts a latency hint but reports seconds on the opened stream.
        kwargs["latency"] = kwargs["blocksize"] / kwargs["samplerate"]
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(audio, "device_stream", opened_stream)
    player = Player()
    stream = audio.output_stream(sd, player, 48000, 2)
    assert stream.device == phones.index and stream.samplerate == phones.rate
    assert stream.extra_settings["channel_map"] == [0, 1]
    assert isinstance(stream.callback, audio.OutputAdapter)
    assert phones.name in player.output_notice and QC.name in player.output_notice
    with pytest.raises(ValueError):
        saved.validate(items)
    items.clear()
    with pytest.raises(ValueError):
        audio.output_stream(sd, player, 48000, 2)
    items.extend([phones, replace(QC, index=9)])
    stream = audio.output_stream(sd, player, 48000, 2)
    assert stream.device == 9 and stream.blocksize == 128
    assert stream.extra_settings["channel_map"] == [-1, -1, 0, 1, -1, -1, -1, -1]
    assert not player.output_notice


def test_cortex_reconnect_and_swap():
    new = replace(QC, index=12)
    normal = audio.Route.cortex(QC)
    assert normal.validate([new]) == (new, new)
    assert (normal.di, normal.wet, normal.send) == (1, (3, 4), 5)
    swap = audio.Route.cortex(QC, True)
    assert swap.validate([new]) == (new, new)
    assert (swap.di, swap.wet, swap.send) == (3, (1, 2), 5)
    mic = replace(QC, name="MacBook Pro Microphone")
    assert not mic.instrument
    for devices in ([mic], [QC, new], []):
        with pytest.raises(ValueError):
            normal.validate(devices)
    with pytest.raises(ValueError):
        replace(normal, input=mic.key).validate([QC, mic])
    assert audio.Route().validate([]) == (None, None)


@pytest.mark.parametrize("change", [dict(di=3), dict(wet=(4, 9)), dict(send=3),
                                    dict(playback=(4, 5)), dict(output=""), dict(di=0, wet=())])
def test_invalid_channels(change):
    with pytest.raises(ValueError):
        replace(audio.Route.cortex(QC), **change).validate([QC])


def test_di_capture_no_monitor_and_float_wav(tmp_path):
    music = np.full((6, 2), .25, dtype=np.float32)
    c = Capture(music, 48000, 0, .5, inputs=(2,), outputs=(1, 3))
    x = np.arange(24, dtype=np.float32).reshape(8, 3) / 32
    x[5, 1] = 1.04
    out = np.empty((8, 5), np.float32)
    assert c.block(x, out, TIME, STATUS)
    assert c.clipped == [False, False, False]
    assert c.delay == 2 and c.recorded == 6
    assert np.all(out[:, [0, 2, 4]] == 0)
    assert np.all(out[:6, [1, 3]] == .125) and not out[6:].any()
    path = save_take(tmp_path, c, 48000, c.recorded)
    data, rate = sf.read(path)
    assert rate == 48000
    np.testing.assert_array_equal(data, x[2:, 2])


def test_output_only_reamp_continues_across_monitor_changes():
    dry = np.arange(1, 8, dtype=np.float32)/16
    c = Capture(np.ones((7, 2), np.float32), 48000, 0, .2,
                inputs=(), outputs=(0, 1, 4), dry=dry)
    out = np.empty((28, 8), np.float32)
    for i in range(0, 28, 4):
        c.with_mix = i < 4 or i >= 16
        c.capture_next()
        assert not c.block(None, out[i:i+4], None, STATUS)
    assert c.input is None and c.recorded == 0 and c.origin is None
    np.testing.assert_allclose(out[:, 4], np.tile(dry, 4)*10**(-12/20))
    assert not out[8:16, :2].any() and np.all(out[20:, :2] == .2)


def test_reamp_arms_next_full_loop_and_drains_return(tmp_path):
    dry = np.arange(1, 8, dtype=np.float32)/16
    c = Capture(np.zeros((7, 2), np.float32), 48000, 0, 1.,
                inputs=(2, 3), outputs=(0, 1, 4), dry=dry)
    x = np.arange(64, dtype=np.float32).reshape(16, 4)/128
    out = np.empty((16, 8), np.float32)
    for p in range(0, 16, 4):
        if p == 4:
            assert c.input is None
            c.capture_next()
        assert c.block(x[p:p+4], out[p:p+4], TIME, STATUS) == (p == 12)
    assert c.origin == 7 and c.recorded == 7
    assert not np.delete(out, 4, axis=1).any()
    np.testing.assert_allclose(out[:14, 4], np.tile(dry, 2)*10**(-12/20))
    assert not out[14:].any()
    data, rate = sf.read(save_take(tmp_path, c, 48000, 7))
    np.testing.assert_array_equal(data, np.column_stack((dry, x[9:, 2:])))


def test_reamp_switch_keeps_clock_clean_send_and_raw_return():
    dry = np.linspace(.1, .8, 8, dtype=np.float32)
    c = Capture(np.zeros((8, 2), np.float32), 48000, 0, .5,
                inputs=(2, 3), outputs=(0, 1, 4), dry=dry, send_db=0)
    x = np.full((4, 4), .3, np.float32)
    out = np.empty((4, 5), np.float32)
    c.wet = False
    c.capture_next()
    assert c.input is None and not c.block(x, out, TIME, STATUS)
    np.testing.assert_allclose(out[:, 0], dry[:4]*.5)
    assert not out[:, 4].any()
    c.wet = c.monitor = True
    c.processor = lambda data: data*.25
    target = np.zeros((4, 2), np.float32)
    c.probe = 4, target
    assert not c.block(x, out, TIME, STATUS)
    np.testing.assert_allclose(out[:, 4], dry[4:])
    np.testing.assert_allclose(out[:, :2], .3*.25*.5)
    assert not c.block(x, out, TIME, STATUS)
    np.testing.assert_allclose(target, .3)
    c.repeat = False
    assert c.block(x, out, TIME, STATUS)
    assert not out[:, 4].any()


def test_reamp_one_shot_drains_without_restarting():
    c = Capture(np.zeros((7, 2), np.float32), 48000, 0, 1., inputs=(0,),
                outputs=(0, 1, 4), dry=np.ones(7, np.float32))
    c.repeat = False
    out = np.empty((10, 5), np.float32)
    assert c.block(np.zeros((10, 1), np.float32), out, TIME, STATUS)
    assert out[:7, 4].all() and not out[7:].any()


def test_clock_conversion_and_seek_clears_previous_playback():
    p = Player()
    p.sr = 44100
    signal = np.sin(np.arange(44100) * (2*np.pi*440/44100)).astype('f')*.25
    p.src = np.column_stack((signal, signal)), {}
    convert = audio.OutputAdapter(p, 44100, 48000, 2, (2, 4))
    out = np.empty((24000, 6), np.float32)
    for start in range(0, len(out), 240):
        convert(out[start:start+240], 240, TIME, STATUS)
    assert not out[:, [0, 1, 3, 5]].any()
    np.testing.assert_array_equal(out[:, 2], out[:, 4])
    assert np.argmax(abs(np.fft.rfft(out[:, 2]))) == 220
    p.src = np.zeros((44100, 2), np.float32), {}
    p._transport_revision += 1
    convert(out[:240], 240, TIME, STATUS)
    assert not out[:240].any()


def test_rate_conversion_drains_the_last_note():
    p = Player()
    p.sr = 44100
    data = np.zeros((4410, 2), np.float32)
    data[-48:] = .25
    p.src = data, {}
    convert = p.output_adapter = audio.OutputAdapter(p, 44100, 48000, 2, (0, 1))
    out = np.zeros((6144, 2), np.float32)
    for start in range(0, len(out), 256):
        convert(out[start:start+256], 256, TIME, STATUS)
        if p.finished:
            break
    assert p.finished and out[4780, 0] > .2 and not out[-256:].any()


@pytest.mark.parametrize("source,device", [(44100, 48000), (96000, 44100), (48000, 44100)])
def test_studio_pages_match_soxr_and_native_window(source, device):
    import soxr
    from countin.core import render, tone
    from countin import preview

    if tone.native is None:
        pytest.skip("native mixer")
    n = 4*source + 311
    x = np.random.default_rng(180).uniform(-.1, .1, (n, 2)).astype("f")
    song, parts = preview.stretch_preview(x, {"guitar": x*.25}, None, source, 0.,
                                          n/source, .9, 0., urgent=True, stream_at=0., device_rate=device)
    assert isinstance(song, render.StreamTrack)
    y, layers = render.studio_convert(song, parts, source, device, None)
    for lane, original in [(y, song), (layers["guitar"], parts["guitar"])]:
        expected = soxr.resample(original[:], source, device)
        np.testing.assert_allclose(lane[:], expected, atol=1e-6)
        region = lane.window(slice(123, -99)).window(slice(40, 20040))
        np.testing.assert_array_equal(region[:], lane[163:20163])
        plan = tone.native.MixPlan(len(region), 0, (1., 1.), (0., 0.))
        plan.add("music", region.clip(), 0, (1., 1.))
        out = tone.native.Offline(plan, 2, False, .98, 1.).read(len(region))
        np.testing.assert_allclose(out, expected[163:20163], atol=1e-6)


def test_incomplete_conversion_cancels_without_blocking_reader():
    from countin.core import tone

    if tone.native is None:
        pytest.skip("native mixer")
    batch, sink = tone.native.Stretch.converted(2, 48000, 8192, 2)
    block = np.ones((4096, 2), "f")
    sink.push(0, block)
    assert batch.ready == 0
    sink.push(1, block)
    assert batch.ready == 4096
    with pytest.raises(ValueError):
        batch.clip(0, 0, 8193)
    del sink
    with pytest.raises(RuntimeError):
        batch.wait(8192)
    batch, sink = tone.native.Stretch.converted(2, 48000, 8192, 2)
    clip = batch.clip(0)
    del batch
    assert not sink.cancelled
    del clip
    assert sink.cancelled


@pytest.mark.parametrize("enabled", [True, False])
def test_studio_count_in_matches_full_audio_without_silent_tail(tmp_path, enabled):
    from countin import take_mix, take_playback as cue
    from countin.session import Track, Settings
    from countin.core import render, tone

    if tone.native is None:
        pytest.skip("native mixer")
    x = np.zeros((44100*5, 2), "f")
    x[100:200] = .4
    music, parts = render.studio_convert(x, {}, 44100, 48000, None)
    t = Track(tmp_path / "count.wav", duration=5., bpm=120., t0=0.)
    s = Settings("even", 1, "4/4", None, 0., count_enabled=enabled, fill=False)
    clock = cue.mapping(t.duration, 100, {})
    reference, pad = cue.monitor(music[:], 48000, t, s, clock, 0., 1.)
    clicks, intro = cue.monitor(music, 48000, t, s, clock, 0., 1.)
    assert pad == intro and len(clicks) <= pad
    base = render.Preroll(music, pad)
    bus = take_mix.LiveMix(Player(), take_mix.TakeChannel(), 48000, base,
                           {"click": (clicks, 0)}, intro=pad)
    bus.prime(0, False)
    rendered = np.concatenate([bus.backing(i, min(4096, len(base)-i)) for i in range(0, len(base), 4096)])
    np.testing.assert_allclose(rendered, reference, atol=1.e-6)


@pytest.mark.parametrize("sr,rate,workers", [(44100, 48000, 1), (96000, 44100, 3), (44100, 44100, 2)])
def test_studio_queue_preserves_stems_and_timing(monkeypatch, sr, rate, workers):
    import soxr
    from countin import preview
    from countin.core import render, tone

    if tone.native is None:
        pytest.skip("native mixer")
    n = sr * 4 + 311
    x = np.random.default_rng(181).uniform(-.2, .2, (n, 2)).astype("f")
    layers = {"bass": x*.1, "guitar": x*.3}
    original, parts = preview.stretch_preview(x, layers, None, sr, 0., n/sr, .9, 0.,
                                               urgent=True, stream_at=0., device_rate=rate)
    monkeypatch.setattr(render, "_dsp_budget", lambda *_: (workers, 192 << 20))
    actual, stems = render.studio_stream(x, layers, sr, rate, 0., [(0, n, .9, round(n/.9), 0, 0)], None)
    for before, after in [(original, actual)] + [(parts[k], stems[k]) for k in layers]:
        target = soxr.resample(before[:], sr, rate) if sr != rate else before[:]
        np.testing.assert_allclose(after[:], target, atol=1e-6)


def test_studio_queue_stops_workers_on_error_or_cancel():
    from countin.core import tone

    if tone.native is None:
        pytest.skip("native mixer")
    n = 44100 * 5
    pcm = np.zeros((n, 2), "f")
    batch, sink = tone.native.Stretch.converted(2, 44100, n, 3)

    def fail(*_):
        raise ValueError("conversion failed")

    regions = [(0, n, 1., n, 0, 0)]
    with pytest.raises(ValueError, match="invalid stretch plan"):
        sink.pump([pcm, pcm, pcm[1:]], 44100, 0., regions, 1, fail)
    with pytest.raises(ValueError, match="conversion failed"):
        sink.pump([pcm]*3, 44100, 0., regions, 1, fail)
    del batch
    assert sink.cancelled
    sink.pump([pcm]*3, 44100, 0., regions, 1, fail)
