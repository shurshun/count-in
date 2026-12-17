from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
import soxr

from countin.audio_devices import OutputAdapter
from countin.core import tone
from countin.jobs import Cancelled, Job
from countin.player import Player
from countin.take_eq import WetFilter
from countin.take_mix import LiveMix, ReampScene, TakeChannel
from countin.takes import export_take


RATE = 48000
NARROW = (("peaking", 62.5, -6., 8.),)


def test_eq_windows_match_linear_convolution_at_edges_and_after_seek():
    x = np.random.default_rng(218).normal(0, .1, (145801, 2)).astype("f")
    r = tone.radius(RATE, NARROW)
    expected = tone.filtered(x, RATE, NARROW, 0, len(x))
    start = 0
    while start < len(x):
        win = tone.FilterWindow((2,), start, len(x), r, lambda a, b: x[a:b])
        assert win.end > start
        for a in (start, max(start, win.end-128), start):
            b = min(a+128, win.end)
            y = win.block(RATE, NARROW, r, a, b)
            np.testing.assert_allclose(y, expected[a:b], atol=3e-7)
            y.fill(0)  # A playback fade must not mutate the cached EQ.
        start = win.end


def test_primed_live_eq_and_preview_match_offline_at_window_change():
    x = np.random.default_rng(219).normal(0, .08, (145801, 2)).astype("f")
    source = Player()
    source.eq = {"mix": NARROW}
    bus = LiveMix(source, TakeChannel(), RATE, x, {})
    bus.prime(0, True)
    assert not bus.cursor and bus.renderer.loop == (0, len(x))
    ready = bus.renderer._ahead.result(timeout=5)
    assert NARROW in ready.outputs
    a = ready.start + 2048
    np.testing.assert_allclose(bus.backing(a, 128), tone.filtered(x, RATE, NARROW, a, a+128), atol=4e-7)
    assert bus.renderer._filter_windows["mix"] is ready
    changed = (("peaking", 64., 4., 8.),)
    bus.renderer.preview_eq({"mix": changed}, None)
    assert changed in ready.outputs and NARROW in ready.outputs
    y = bus.renderer._mix_segment(x, {}, a, a+128, (), False)
    np.testing.assert_allclose(y, tone.filtered(x, RATE, changed, a, a+128), atol=4e-7)
    bus.renderer.stop()


def test_stacked_eq_obeys_pan_mute_and_solo_after_cache_hit():
    x = np.random.default_rng(12).normal(0, .08, (105400, 2)).astype("f")
    bass = x*.4
    stems = {"bass": (bass, 0)}
    p = Player()
    p.sr = RATE
    p.eq = {"mix": NARROW, "bass": (("peaking", 65., 3., 8.),)}
    coloured = tone.filtered(bass, RATE, p.eq["bass"], 0, len(x))
    for level, pan, solo in [(1., 0, set()), (1., 100, set()), (0., 0, set()), (1., 0, {"bass"})]:
        p.routing, p.pans = ({"bass": level}, solo), {"bass": pan}
        routed = coloured * np.array([1.-pan/100, 1.], dtype="f") * level
        if not solo:
            routed += x-bass
        expected = tone.filtered(routed, RATE, NARROW, 0, len(x))
        for a in (0, 256, 59000, len(x)-128, 600):
            y = p._mix_segment(x, stems, a, a+128, (), False)
            np.testing.assert_allclose(y, expected[a:a+128], atol=4e-7)


def test_wet_change_preserves_history_and_reaches_new_curve():
    x = np.cos(np.arange(8192)*2*np.pi*62.5/RATE).astype("f")[:, None]
    new_curve = (("peaking", 62.5, 3., 4.),)
    a = WetFilter(RATE, 1, NARROW, 1.)
    a(x[:4096])
    b = WetFilter(RATE, 1, new_curve, 1., previous=a)
    out = b(x[4096:])
    old = WetFilter(RATE, 1, NARROW, 1.)(x)
    new = WetFilter(RATE, 1, new_curve, 1.)(x)
    np.testing.assert_allclose(out[0], old[4096], atol=1e-6)
    np.testing.assert_allclose(out[144:], new[4096+144:], atol=1e-6)


def test_eq_anticipates_loop_but_discards_outdated_routing():
    x = np.random.default_rng(5).normal(0, .1, (100000, 2)).astype("f")
    bass = x*.25
    stems = {"bass": (bass, 0)}
    p = Player()
    p.sr, p.src, p.loop = RATE, (x, stems), (512, 95000)
    p.eq = {"mix": NARROW}
    p._mix_segment(x, stems, 90000, 90128, (), False)
    ready = p._ahead.result(timeout=5)
    assert ready.start == 512
    p.gains = {"bass": 0.}
    y = p._mix_segment(x, stems, 512, 640, (), False)
    assert p._filter_windows["mix"] is not ready
    np.testing.assert_allclose(y, tone.filtered(x-bass, RATE, NARROW, 512, 640), atol=3e-7)
    p.stop()
    assert p._ahead is None and not p._filter_windows


@pytest.mark.parametrize("include, level", [(True, .125), (False, .25)])
def test_export_level_and_sample_count_across_blocks(tmp_path, include, level):
    sample = np.full((132300, 1), .25, "f")
    bus = LiveMix(Player(), TakeChannel(), RATE, np.zeros((3*RATE, 2), "f"), {})
    bus.scene = ReampScene(correction=.5)
    bus.export_eq = include
    path = tmp_path/"take.wav"
    export_take(Job(None), path, sample, 44100, RATE, 1., bus=bus)
    result, rate = sf.read(path)
    assert rate == RATE and result.shape == (3*RATE, 2)
    np.testing.assert_allclose(result[512:-512], level, atol=2e-6)
    original = path.read_bytes()
    job = Job(None)

    def cancel(block):
        job.cancelled.set()
        return block

    with pytest.raises(Cancelled):
        export_take(job, path, sample, 44100, RATE, 1., processor=cancel)
    assert path.read_bytes() == original and list(tmp_path.iterdir()) == [path]


def test_reamp_meters_follow_reference_and_backing():
    part = np.full((1024, 2), .2, "f")
    bus = LiveMix(Player(), TakeChannel(), RATE, part*2, {"guitar": (part, 0), "bass": (part, 0)})
    bus.scene = ReampScene(compare="both", reference=TakeChannel(.5, 100), backing=TakeChannel(.25, -100))
    bus.backing(0, 256)
    assert bus.levels()["guitar"] == pytest.approx((0., .1))
    assert bus.levels()["bass"] == pytest.approx((.05, 0.))
    bus.scene.reference.solo = True
    bus.backing(256, 256)
    assert set(bus.levels()) == {"guitar"}
    bus.scene.reference.muted = True
    assert bus.levels() == {}


def test_resampling_does_not_leak_pending_audio_after_seek():
    x = np.random.default_rng(36).normal(0, .1, (44100, 2)).astype("f")
    p = Player()
    p.src, p.sr, p.volume = (x, {}), 44100, 1.
    adapter = OutputAdapter(p, 44100, RATE, 2, (1, 3))
    timing = SimpleNamespace(currentTime=0., outputBufferDacTime=.01)
    status = SimpleNamespace(output_underflow=False)
    out = np.empty((127, 4), "f")
    adapter(out, len(out), timing, status)
    p.seek(22050, [])
    blocks = []
    for _ in range(24):
        adapter(out, len(out), timing, status)
        assert not np.any(out[:, (0, 2)])
        blocks.append(out[:, (1, 3)].copy())
    expected = soxr.resample(x[22050:], 44100, RATE, quality="LQ")
    np.testing.assert_allclose(np.concatenate(blocks), expected[:24*127], atol=5e-7)
