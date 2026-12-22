import numpy as np
import pytest

from countin import stage
from countin.jobs import Job
from countin.session import Settings, Track


def test_set_gapless(tmp_path):
    sr = 44100
    settings = Settings("even", 1, "4/4", None, 0, count_enabled=False, fill=False)
    t = Track(tmp_path/"clip.wav", t0=0., duration=1., bpm=120)
    paths = [stage.prepare(Job(None),t,np.full((sr,2),x,np.float32),sr,settings,{},sr,tmp_path,[],{},[]) for x in (.125,.25)]
    queue = stage.Set(paths,sr)
    queue.jump = sr-7
    data = queue.read(1024)
    assert np.allclose(data[:7,:2],.125) and np.allclose(data[7:,:2],.25)
    assert queue.location()[0] == 1
    queue.loop = (0, sr)
    queue.jump = sr-1
    assert np.allclose(queue.read(17)[:,:2], .125)
    assert queue.audible(32) == sr-16
    with pytest.raises(ValueError):
        stage.Set(paths,48000)


def test_buses_and_lyrics():
    dev = stage.audio.Device(1,"ASIO","test",0,8,48000)
    ports = [1,2,3,4,7,8]
    assert stage.routes(ports, dev, 5) == ports
    with pytest.raises(ValueError):
        stage.routes(ports,dev,3)
    x = np.zeros((10,4),np.float32)
    x[:,2:] = .25
    y = stage.output(x, ports,8,(0,1,2,3,6,7),1.)
    assert not y[:,:2].any() and not y[:,4:6].any() and np.all(y[:,6:] == .25)
    assert stage.lyrics("[00:03.50][02:15.00]Test") == [(3.5,"Test"), (135,"Test")]


def test_live_midi_omits_cut_pulses(tmp_path):
    from countin.core.timeline import Edit
    from countin.core.zones import Bar
    sr = 44100
    t = Track(tmp_path/"clip.wav", t0=0., duration=2., bpm=120)
    t.bars = [Bar(0., 2., [0., .5, 1., 1.5], pulse=.5)]
    t.edits = (Edit(.5, 1.),)
    settings = Settings("even", 1, "4/4", None, 0, count_enabled=False, fill=False)
    path = stage.prepare(Job(None), t, np.zeros((2*sr,2),np.float32), sr, settings, {}, sr, tmp_path, [], {}, [])
    beats = stage.Set([path],sr).meta[0]["beats"]
    np.testing.assert_allclose(beats, [[0.,0], [.5,24], [1.,48], [1.5,72]])
