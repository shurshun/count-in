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
