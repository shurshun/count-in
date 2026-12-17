from types import SimpleNamespace

import numpy as np
import pytest

from countin.core import eqmatch, tone, timeline
from countin.loop_audio import edit_clock
from countin.player import Player
from countin.session import Settings, Track
from countin.takes import Capture, aligned, combined


def test_practice_eq_boundaries_and_bypass():
    sr = 44100
    x = np.random.default_rng(19).normal(0, .04, (133700, 2)).astype('f')
    base = x * .7
    player = Player()
    player.sr = sr
    player.eq = {"guitar": (-3,5,-2)}
    st = {"guitar":(x,0)}
    exported, tracks = tone.mix_eq(base, {"guitar":x}, sr, player.eq, lambda: None)
    y = np.vstack([player._mix_segment(base,st,i,min(i+511,len(x)),[],False)
                   for i in range(0,len(x),511)])
    np.testing.assert_allclose(y, exported, atol=1e-6)
    np.testing.assert_array_equal(player._mix_segment(base,st,0,len(x),[],True),base)
    player.solo = {"guitar"}
    np.testing.assert_allclose(player._mix_segment(base,st,0,len(x),[],False),tracks["guitar"],atol=1e-6)
    player.solo.clear()
    player.gains = {"guitar":0}
    np.testing.assert_array_equal(player._mix_segment(base,st,0,len(x),[],False),base-x)


def test_solo_mute_matrix_with_residual_and_click():
    from itertools import product
    from countin.separation import PARTS, backing_mix
    from countin.core import render
    sr = 44100
    parts = {k:np.full((1024, 2), (i+1)*.02, np.float32) for i,(k,*_) in enumerate(PARTS)}
    base = sum(parts.values()) + .08
    _, bus, *_ = render.preview_mix(base, sr, [render.Click(0., True)])
    st = {k:(v,0) for k,v in parts.items()}
    st["click"] = (bus,0)
    click = np.zeros_like(base)
    bus.mix(click, 0, 1.)
    assert click.any()
    p = Player()
    for switches in product("MS-", repeat=len(st)):
        muted = {k for k,x in zip(st,switches) if x == "M"}
        solo = {k for k,x in zip(st,switches) if x == "S"}
        p.routing = {k:0. if k in muted else .5 for k in st}, solo
        levels = {k:-np.inf if k in muted else 20*np.log10(.5) for k in parts}
        exported = backing_mix(base, parts, levels)
        expected = np.zeros_like(base)
        if solo and not parts.keys() <= solo:
            for k in solo - {"click"}:
                expected += parts[k] * .5
        else:
            if not parts.keys() <= muted:
                expected += .08
            for k in parts.keys() - muted:
                expected += parts[k] * .5
            np.testing.assert_allclose(exported, expected, atol=1e-6)
        if "click" not in muted and (not solo or "click" in solo):
            expected += click * .5
        actual = p._mix_segment(base,st,0,len(base),[],False)
        np.testing.assert_allclose(actual, expected, atol=1e-6, err_msg=str(switches))


def test_live_mute_ramp_does_not_rewind():
    p = Player()
    p.sr = 44100
    guitar = np.full((2048, 2), .4, np.float32)
    p.src = guitar, {"guitar":(guitar,0)}
    out = np.empty((512,2),np.float32)
    for level in (1.,0.,1.):
        p.gains = {"guitar":level}
        p._fill(out, len(out), None, SimpleNamespace(output_underflow=False))
        assert np.abs(np.diff(out[:,0])).max() < .002
        assert out[-1,0] == pytest.approx(.4*level)
    assert p.pos == 1536


def test_graphic_eq_limits_and_room():
    ref = np.zeros_like(eqmatch.CENTERS)
    backing = ref.copy()
    backing[10:15] += 20
    for n, freqs in eqmatch.GRAPHIC.items():
        result = eqmatch.graphic(None,ref,backing,44100,freqs,2)
        assert len(result.moves)==n
        assert [m.freq for m in result.moves]==list(freqs)
        assert 0 < max(m.gain_db for m in result.moves) <= 2
        match = eqmatch.graphic(ref-5,ref,ref,44100,freqs,6)
        assert match.level_db==5 and all(m.gain_db==0 for m in match.moves)
    with pytest.raises(ValueError):
        eqmatch.graphic(None,ref,backing,44100,(80,160,160,320,640),2)
    with pytest.raises(ValueError):
        eqmatch.graphic(ref-200,ref,backing,44100,freqs,6)


def test_training_target_and_cuts(tmp_path):
    track = Track(tmp_path/"demo.wav",duration=20,edits=(timeline.Edit(6,7,None),))
    s = Settings("even",1,"4/4",None,0,practice=timeline.Edit(3,10,.95),
                 training=(3,10,3),train_step=4,train_limit=105)
    clock = edit_clock(track,s)
    assert clock.rate_at(0)==1 and clock.rate_at(5)==pytest.approx(1.05)
    assert not clock.contains(6.5)
    assert clock.rate_at(12)==1


def test_recording_duplex_alignment():
    timing = SimpleNamespace(outputBufferDacTime=10.02,inputBufferAdcTime=10)
    status = SimpleNamespace(input_overflow=False, output_underflow=False)
    backing = np.ones((80,2),np.float32)*.2
    c = Capture(backing,1000,5,.5)
    data = np.zeros((128,1),np.float32)
    data[25] = .8
    output = np.empty((128,2),np.float32)
    assert c.block(data,output,timing,status)
    assert np.all(output[:80]==.1) and not output[80:].any()
    y = aligned(c.input,c.delay,80)
    assert y[0]==pytest.approx(.8) and not y[1:].any()
    assert combined(backing,y,0)[0,0]==1
    assert aligned(y,-1,80)[1]==y[0]


def test_retry_take_after_failed_save(tmp_path):
    import soundfile as sf
    from countin.takes import save_take

    capture = Capture(np.zeros((8, 2), np.float32), 44100, 0, 1)
    capture.pos, capture.delay = 10, 2
    capture.input[3] = .75
    folder = tmp_path / "takes"
    folder.touch()
    with pytest.raises(OSError):
        save_take(folder, capture, 44100, 8)
    folder.unlink()
    path = save_take(folder, capture, 44100, 8)
    data, rate = sf.read(path)
    assert rate == 44100 and list(folder.iterdir()) == [path]
    np.testing.assert_array_equal(data, capture.input[2:10])


def test_silent_backing_and_exact_loop_end():
    ref = np.zeros_like(eqmatch.CENTERS)
    with pytest.raises(ValueError):
        eqmatch.graphic(None, ref, ref-200, 44100, eqmatch.GRAPHIC[5], 2)
    player = Player()
    player.single_lap = True
    player.src = (np.full((32,2),.75,np.float32),{})
    player.loop = (2,9)
    out = np.empty((16,2),np.float32)
    player._fill(out,16,None,SimpleNamespace(output_underflow=False))
    assert player.done and player.laps == 1 and player.pos == 9
    assert np.all(out[:9] == .75) and not out[9:].any()


def test_full_mix_after_routing_before_click():
    from countin.core.render import Preroll
    player = Player()
    player.sr = sr = 44100
    x = np.random.default_rng(31).normal(0, .05, (67789, 2)).astype("f")
    pad = 300
    base = Preroll(x, pad)
    stems = {"guitar": (x, pad)}
    master = (("peaking", 125, -3., 1.), ("peaking", 4000, 2., 2.))
    guitar = (("peaking", 850, 2., 1.),)
    player.eq = {"mix": master, "guitar": guitar}
    player.gains = {"guitar": .5}
    routed = np.pad(.5*tone.filtered(x, sr, guitar, 0, len(x)), ((pad, 0), (0, 0)))
    expected = tone.apply_curve(routed, sr, master, lambda: None)
    ticks = [(2200, np.ones(250, dtype="f")*.3)]
    expected[2200:2450] += .3
    live = np.concatenate([player._mix_segment(base, stems, i, min(i+1024, len(base)), ticks, False)
                           for i in range(0, len(base), 1024)])
    np.testing.assert_allclose(live, expected, atol=1e-6)
    np.testing.assert_array_equal(player._mix_segment(base, stems, 300, 900, [], True), x[:600])
    listen = (("bandpass", 900, 0, 3),)
    player.eq_preview = {"mix": listen, "guitar": guitar}, "mix"
    np.testing.assert_allclose(player._mix_segment(base, stems, 1800, 3000, ticks, False),
                               tone.filtered(routed, sr, listen, 1800, 3000), atol=1e-6)


def test_parametric_eq_export_and_audition():
    import json
    from countin.equalizer import presets, initial
    rate = 44100
    signal = np.random.default_rng(24).normal(0, .04, (68111, 2)).astype("f")
    player = Player()
    player.sr = rate
    stems = {"guitar": (signal, 0)}
    assert tone.active(initial(())["A"]) == ()
    for bands in presets().values():
        curve = tone.active(dict(on=True, bands=bands))
        player.eq = {"guitar": curve} if curve else {}
        assert tone.restore(json.loads(json.dumps(player.eq)), stems) == player.eq
        expected, _ = tone.mix_eq(signal, {"guitar": signal}, rate, player.eq, lambda: None)
        live = np.concatenate([player._mix_segment(signal, stems, i, min(i+2048, len(signal)), [], False)
                               for i in range(0, len(signal), 2048)])
        np.testing.assert_allclose(live, expected, atol=1e-6)
    player.routing = {"guitar": 0.}, {"drums"}
    listen = (("bandpass", 850, 0, 6),)
    player.eq_preview = {"guitar": listen}, "guitar"
    audition = player._mix_segment(signal, stems, 0, 4096, [], False)
    np.testing.assert_array_equal(audition, tone.filtered(signal, rate, listen, 0, 4096))
    assert player.routing == ({"guitar": 0.}, {"drums"}) and player.eq["guitar"] != listen
    assert tone.restore({"guitar": [["peaking", 200, float("nan"), 1]]}, stems) == {}
    assert tone.restore({"guitar": [["notch", 20, 0, 0]]}, stems) == {}
