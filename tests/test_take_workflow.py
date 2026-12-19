from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from countin import audio_devices as audio, audio_probe, take_compare, take_editor, takes
from countin.jobs import Job
from countin.equalizer import analyse

RATE = 48000


@pytest.mark.parametrize("lo", [0, 13214, 108000])
def test_trimmed_backing_uses_absolute_sample_grid(lo):
    from countin.take_playback import mapping
    sr = 44100
    clock = mapping(247., 85, {"edits": [
        {"start": 4.3, "end": 5.2, "speed": .9},
        {"start": 6., "end": 7.2, "speed": None}]})
    passage = (sr*3+71, 247*sr)
    offset, hi = .345681, 9*RATE
    (left, right), cut = takes.mix_window(clock, passage, sr, offset, lo, hi, RATE)
    assert passage[0] <= left < right < 15*sr
    origin = round(clock.output_at(passage[0]/sr)*sr)
    assert round(clock.output_at(left/sr)*sr) + cut.start == origin + round((offset+lo/RATE)*sr)
    assert cut.stop-cut.start == round((hi-lo)*sr/RATE)
    assert round(clock.output_at(right/sr)*sr) >= round(clock.output_at(left/sr)*sr) + cut.stop


def test_waveform_peaks_follow_speed_and_skip_cuts():
    from countin.take_playback import mapping
    clock = mapping(4., 100, {"edits": [
        {"start": 0., "end": 1., "speed": .5},
        {"start": 1., "end": 2., "speed": None}]})
    samples = np.zeros((4*RATE, 2), "f")
    samples[RATE+100, 0] = 1.
    samples[3*RATE, 1] = -.4
    peaks = take_editor._mapped_peaks(samples, clock, RATE, 0, len(samples))
    assert np.flatnonzero(peaks).tolist() == [12000]


def test_wet_match_at_90_percent_wrap_and_streaming_filter():
    from countin import take_eq, take_playback
    from countin.core import tone
    x = np.random.default_rng(2).normal(0, .05, (RATE*2, 2)).astype(np.float32)
    clock = take_playback.mapping(2., 90, {})
    ref = clock.audio([x[:43200]], RATE, 0., .9, 0)[0]
    wet = tone.apply_curve(ref, RATE, (("peaking", 1000., -6., 1.),), lambda: None)
    start = RATE//4
    args = RATE, x, RATE, clock, (0, 43200), 0, 0, start, RATE
    with pytest.raises(ValueError):
        take_eq.match_passage(Job(None), np.zeros_like(wet), *args)
    moves, levels = take_eq.match_passage(Job(None), np.roll(wet, -start, axis=0), *args)
    assert any(700 < f < 1500 and g > 1 for kind, f, g, q, on in moves)
    bands = tuple(tuple(b[:4]) for b in moves)
    process = take_eq.WetFilter(RATE, 2, bands, 1., levels)
    expected = process(wet)
    process = take_eq.WetFilter(RATE, 2, bands, 1., levels)
    chunks = np.concatenate([process(wet[i:i+256]) for i in range(0, RATE, 256)])
    np.testing.assert_allclose(chunks, expected, atol=1e-6)
    assert not np.allclose(chunks, wet)


def test_probe_round_trip_and_route_identity():
    signal = audio_probe.probe(RATE)
    wet = np.zeros((RATE, 2), dtype="float32")
    with pytest.raises(ValueError):
        audio_probe.delay(signal, wet, RATE)
    wet[720:720+len(signal), 1] = -signal*.2
    assert audio_probe.delay(signal, wet, RATE) == pytest.approx(15.)
    route = audio.Route(input="in", output="out", wet=(3,4), send=5)
    variants = (route, replace(route, send=6), replace(route, wet=(1,2)), replace(route, buffer=512))
    assert len({audio_probe.key(r, sr) for r in variants for sr in (44100, 48000)}) == 8


def test_continuous_di_split_after_driver_delay(tmp_path):
    samples = np.arange(3002, dtype="float32")/4096
    cap = takes.Capture(np.zeros((3000, 2), "f"), RATE, 0, 1)
    assert cap.block(samples[:, None], np.empty((3002,2), "f"),
                     SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=2/RATE),
                     SimpleNamespace(input_overflow=False, output_underflow=False))
    parts = [takes.save_take(tmp_path, cap, RATE, 1000, speed=90, first=i) for i in (0,1000,2000)]
    actual = np.concatenate([sf.read(p)[0] for p in parts])
    np.testing.assert_array_equal(actual, samples[2:])


def test_passage_shift_trash_and_stereo_peaks(tmp_path):
    folder = tmp_path/"44100-44100-88200"
    folder.mkdir()
    path = folder/"reamp-v2-100-0-test.wav"
    wet = np.zeros((RATE,3), "f")
    wet[1000, 1] = .25
    sf.write(path, wet, RATE, subtype="FLOAT")
    raw = path.read_bytes()
    take_editor.save_notes(path, shift=10, star=True, name="Riff")
    take_editor.move_take(take_editor.move_take(path), True)
    assert take_editor.notes(path)["star"] and raw == path.read_bytes()
    data, *_, lanes, grid, span = take_editor.read_clip(Job(None), path, np.zeros((RATE*2,2)), RATE, [1.,1.5])
    assert data[1480,1] == .25 and lanes[-1][2].max() == 1
    assert span == (RATE, RATE*2) and grid == [0, RATE//2]


def test_comparison_common_time_and_level(tmp_path):
    folder = tmp_path/f"{RATE}-0-{RATE}"
    folder.mkdir()
    ref = np.random.default_rng(6).normal(0,.03,(RATE,2)).astype("f")
    for i in range(4):
        start = i*4800
        path = folder/f"reamp-v2-100-{i*100000}-test.wav"
        sf.write(path, np.column_stack((ref[start:,0], ref[start:]*(i+1))), RATE, subtype="FLOAT")
        take_editor.save_notes(path, source="other.wav" if i==1 else "riff.wav")
    files = take_compare.variants(path)
    assert len(files) == 3 and files[0] == path
    clips, matches = take_compare.prepare(Job(None), files, ref, RATE)
    assert len(matches) == 3 and len(clips[0]) == 33600
    for clip in clips[1:]:
        np.testing.assert_allclose(clip, clips[0], atol=1e-5)


def test_auto_gain_leaves_silence_and_compensates_boost():
    sine = np.sin(2*np.pi*np.arange(8192)*1000/RATE)[:,None]
    eq = (("peaking", 1000, 6., 1.),)
    assert analyse(None, "mix", [sine], RATE, eq)[-1] == pytest.approx(.501, abs=.002)
    assert analyse(None, "mix", [sine*0], RATE, eq)[-1] == 1.


def test_wasapi_lane_mapping_and_asio_selectors():
    device = audio.Device(2,"Windows WASAPI","USB",8,8,RATE)
    assert audio.mapping(None, device, (5,7)) == (8,(4,6),None)
    from countin.audio_devices import driver
    if hasattr(driver(), "AsioSettings"):
        width, slots, _ = audio.mapping(driver(), replace(device, api="ASIO"), (5,7))
        assert (width, slots) == (2,(0,1))


@pytest.mark.parametrize("repeat", [True, False])
def test_record_count_passes_only_write_di(tmp_path, repeat):
    from countin import take_playback as cue

    lead = 100
    monitor = np.full((lead+1000, 2), 1.3, dtype="f")
    music, starts, length = cue.passes(cue.headroom(monitor), lead, 2, repeat)
    assert starts == (100, 1200 if repeat else 1100)
    cap = takes.Capture(music, RATE, 0, 1.)
    samples = np.arange(len(music)+7, dtype="f") / 4096
    output = np.empty((len(samples), 2), dtype="f")
    assert cap.block(samples[:, None], output,
                     SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=7/RATE),
                     SimpleNamespace(input_overflow=False, output_underflow=False))
    assert output.max() == pytest.approx(.89) and not any(cap.clipped)
    for at in starts:
        path = takes.save_take(tmp_path, cap, RATE, length, speed=90, first=at)
        np.testing.assert_array_equal(sf.read(path)[0], samples[at+7:at+7+1000])


@pytest.mark.parametrize("channels", [1, 2])
def test_wet_only_keeps_audio_and_timing_without_di(tmp_path, channels):
    from countin.take_mix import TakePlayer

    cap = takes.Capture(np.full((4800, 2), .04, "f"), RATE, 0, 1., inputs=tuple(range(channels)))
    cap.wet_only = True
    source = np.full((4800, channels), .125, "f")
    if channels == 2:
        source[:, 1] = -.25
    out = np.zeros((4800, 2), "f")
    cap.block(source, out, SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=0),
              SimpleNamespace(input_overflow=False, output_underflow=False))
    assert cap.peaks[:2] == (0., .125*channels)
    np.testing.assert_allclose(out, .04)
    path = takes.save_take(tmp_path/"48000-0-48000", cap, RATE, len(source), speed=90)
    data, rate, speed, _, _, _, lanes, *_ = take_editor.read_clip(
        Job(None), path, np.zeros((RATE, 2), "f"), RATE, [])
    assert rate == RATE and speed == 90 and take_editor.wet_only(path)
    assert [lane[0] for lane in lanes[1:]] == ["Wet"]
    player = TakePlayer()
    player.wet_only = True
    np.testing.assert_array_equal(player.signal(data, True), source)


def test_record_callback_log(caplog):
    cap = takes.Capture(np.zeros((16, 2), "f"), RATE, 0, 1.)
    native = SimpleNamespace(stats=lambda: (77, 3, 2, 1, 7250000, 0))
    with caplog.at_level("INFO", logger="countin"):
        takes.log_session(cap, SimpleNamespace(native_callback=native), 256)
    assert "Record audio engine=Rust rate=48000 frames=256 inputs=1 calls=77" in caplog.text
    assert "input_overflows=1 output_underflows=2 late=3 max_ms=7.250 errors=0" in caplog.text


def test_clip_releases_after_quiet_input():
    cap = takes.Capture(np.zeros((3000, 2), "f"), 1000, 0, 1.)
    data = np.ones((100, 1), "f")
    for step in range(13):
        cap.block(data, np.empty((100, 2), "f"), SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=0),
                  SimpleNamespace(input_overflow=False, output_underflow=False))
        assert cap.clipped == [step <= 10, False, False]
        data.fill(0)


@pytest.mark.parametrize("style", ["even", "buildup", "midi"])
def test_record_monitor_matches_song_clock_and_click_pan(tmp_path, style):
    import mido
    from countin import take_playback as cue
    from countin.core import tempo, zones
    from countin.session import Settings, Track

    pattern = tmp_path/"count.mid"
    mid = mido.MidiFile(ticks_per_beat=480)
    mid.tracks.append(mido.MidiTrack([mido.Message("note_on", note=37, velocity=90, time=t)
                                     for t in [0, 480, 480, 480]]))
    mid.save(pattern)
    bars = [zones.Bar(a, a+2, [a, a+.5, a+1, a+1.5], "4/4", pulse=.5) for a in (0., 2., 4.)]
    track = Track(tmp_path/"test.wav", duration=6., bars=bars, zones=[zones.Zone(1, 1, count_in=True)],
                  sections=[tempo.Section(0., 120., "4/4", 0.)])
    settings = Settings(style, 1, "4/4", pattern, 0, click_all=True, speed=.9)
    clock = cue.mapping(6., 90, cue.snapshot(track, settings))
    start = 1.
    data = np.zeros((round(5*RATE/.9), 2), dtype="f")
    result, lead = cue.monitor(data.copy(), RATE, track, settings, clock, start, np.array([1., 0.]))
    assert lead == round(2*RATE/.9)
    assert not result[:, 1].any()
    for beat in (-2., -1., 0., 1., 2., 3., 4.):
        i = lead + round(beat*RATE/.9)
        assert np.any(result[i:i+RATE//20, 0])
    silent, _ = cue.monitor(data.copy(), RATE, track, settings, clock, start, None)
    assert not silent.any()
    _, lead = cue.monitor(data.copy(), RATE, track, replace(settings, count_enabled=False), clock, start, 1.)
    assert lead == 0
    pulse = cue.pulse(data, RATE, track, replace(settings, click_all=False), clock, start/.9)
    for beat in (0., 1., 2., 3., 4.):
        i = round(beat*RATE/.9)
        assert np.any(pulse[i:i+RATE//20])
    assert not pulse[RATE//3:RATE//2].any()


def test_reamp_reference_backing_and_usb_return():
    from countin.player import Player
    from countin.take_mix import LiveMix, TakeChannel, ReampScene

    drums = np.full((4096, 2), .2, "f")
    guitar, pulse = drums/2, drums/4
    source, mine, scene = Player(), TakeChannel(), ReampScene()
    mix = LiveMix(source, mine, RATE, drums+guitar,
                  {"drums": (drums, 0), "guitar": (guitar, 0), "pulse": (pulse, 0)})
    mix.scene = scene
    dry = np.full(len(drums), .04, "f")
    cap = takes.Capture(drums+guitar, RATE, 0, 1., inputs=(0, 1), outputs=(0, 1, 2), dry=dry, send_db=0)
    cap.mix = mix
    cap.headroom = 1.
    output = np.empty((512, 3), "f")
    wet = np.full((len(output), 2), .07, "f")
    timing = SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=0)
    status = SimpleNamespace(input_overflow=False, output_underflow=False)

    def expect(left, right, send):
        cap.block(wet, output, timing, status)
        np.testing.assert_allclose(output[-1], [left, right, send], atol=1e-6)

    expect(.2, .2, .04)
    scene.compare = "original"
    expect(.3, .3, 0.)
    scene.compare = "both"
    cap.monitor = True
    expect(.37, .37, .04)
    scene.reference.pan, mine.pan = -70, 70
    expect(.321, .30, .04)
    scene.reference.pan, mine.pan = 70, -70
    expect(.30, .321, .04)
    np.testing.assert_allclose(output[0], [.321, .30, .04], atol=1e-6)
    scene.reference.pan, mine.pan = 0, 0
    expect(.37, .37, .04)
    scene.reference.solo = True
    scene.reference.pan = -100
    expect(.1, 0., 0.)
    scene.reference.solo = False
    scene.accompaniment, scene.compare = "click", "none"
    expect(.05, .05, 0.)
    scene.compare = "mine"
    expect(.12, .12, .04)
    scene.accompaniment = "none"
    cap.di_processor = lambda x: x*.5
    expect(.07, .07, .02)
    mine.muted = True
    expect(0., 0., 0.)
    assert not source.solo and not source.gains
    np.testing.assert_allclose(dry, .04)


def test_live_di_peaks_match_saved_scale():
    samples = np.array([.01, -.2, 0, .02, -.8, 0, .04, -.05], "f")
    lane = SimpleNamespace(width=lambda: 4, height=lambda: 100, update=lambda *args: None)
    take_editor.TakeWave.start_recording(lane, 8, RATE)
    for n in (1, 2, 5, 8):
        take_editor.TakeWave.monitor(lane, samples[:n])
    np.testing.assert_allclose(lane.live[2], [.2, .02, .8, .05])
    assert lane.live[2].max() == take_editor.envelope(samples, normalize=False).max()
    take_editor.TakeWave.start_recording(lane, 8, RATE, "DI + Wet")
    both = np.column_stack((samples, samples*.5, samples*.75))
    for n in (1, 2, 5, 8):
        take_editor.TakeWave.monitor(lane, both[:n])
    assert [name for name, _ in lane.live_lanes] == ["DI", "Wet"]
    np.testing.assert_allclose(lane.live_lanes[1][1], [.15, .015, .6, .0375])


def test_live_take_mixer_follows_song_mutes_and_take_pan_during_playback():
    from countin.player import Player
    from countin.take_mix import LiveMix, TakeChannel, TakePlayer

    song, channel, player = Player(), TakeChannel(), TakePlayer()
    drums = np.full((2560, 2), .2, "f")
    guitar = drums / 2
    base = drums + guitar
    mix = LiveMix(song, channel, RATE, base, {"drums": (drums, 0), "guitar": (guitar, 0)})
    channels = {"studio": (mix, np.full((len(base), 1), .05, "f"))}

    def output(start):
        # Allow the crossfade to settle before checking the two output channels.
        return player._segment(base, channels, start, start+512, ())[-1]

    np.testing.assert_allclose(output(0), [.35, .35], atol=1e-6)
    song.gains = {"drums": 0.}
    np.testing.assert_allclose(output(512), [.15, .15], atol=1e-6)
    song.gains = {"drums": 0., "guitar": 0.}
    np.testing.assert_allclose(output(1024), [.05, .05], atol=1e-6)
    song.gains = {}
    channel.solo, channel.pan = True, -100
    np.testing.assert_allclose(output(1536), [.05, 0.], atol=1e-6)
    channel.solo, channel.muted = False, True
    song.solo = {"drums"}
    np.testing.assert_allclose(output(2048), [.2, .2], atol=1e-6)


@pytest.mark.parametrize("repeat", [True, False])
def test_take_mixer_count_in_and_click_solo_across_loop(repeat):
    from countin.player import Player
    from countin.take_mix import LiveMix, TakeChannel

    song = Player()
    click = np.zeros((1536, 2), "f")
    click[:512] = .2
    guitar = np.full((1024, 2), .1, "f")
    base = click.copy()
    base[512:] += guitar
    mix = LiveMix(song, TakeChannel(), RATE, base, {"click": (click, 0), "guitar": (guitar, 512)},
                  intro=512, repeat_count=repeat)
    np.testing.assert_allclose(mix.backing(0, 512), .2)
    boundary = mix.backing(1280, 768)
    np.testing.assert_allclose(boundary[:256], .1)
    np.testing.assert_allclose(boundary[256:], .2 if repeat else .1)
    song.solo = {"click"}
    np.testing.assert_allclose(mix.backing(0, len(base)), click)


def test_record_spread_fallback_balances_only_the_guitars():
    from countin.player import Player
    from countin.take_mix import LiveMix, TakeChannel
    song = Player()
    song.pans = {"guitar": 15}
    channel = TakeChannel(pan=-20)
    guitar = np.full((2048, 2), .2, "f")
    wet = np.full((512, 2), .06, "f")
    mix = LiveMix(song, channel, RATE, guitar+.1, {"guitar": (guitar, 0)})
    for i, (value, expected) in enumerate([(70, [.318, .22]), (-70, [.22, .318]), (0, [.33, .348])]):
        channel.spread = value
        combined = mix.backing(512*i, 512) + mix.guitar(wet)
        np.testing.assert_allclose(combined[-1], expected, atol=1e-6)
    assert song.pans == {"guitar": 15} and channel.pan == -20
