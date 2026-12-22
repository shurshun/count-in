import numpy as np
import soundfile as sf
import pytest

from countin import take_tools, take_editor
from countin.jobs import Job


def test_comp_and_double(tmp_path):
    a, b = [tmp_path/f"take-v2-90-0-{k}.wav" for k in ("a", "b")]
    for p, value in [(a, .25), (b, -.75)]:
        sf.write(p, np.full((24000,3), value), 48000, subtype="FLOAT")
    job = Job(lambda j: None)
    merged = take_tools.compose(job, a, b, (2000, 5000))
    x, rate = sf.read(merged)
    assert np.all(x[:2000]==.25) and np.all(x[5000:]==.25)
    assert np.all(x[2240:4760]==-.75)
    assert np.max(abs(np.diff(x[:,0]))) < .005
    double = take_tools.compose(job, a, b, (0,24000), True)
    stereo, rate = sf.read(double)
    assert take_editor.wet_only(double)
    assert np.all(stereo[:,0]==.25) and np.all(stereo[:,1]==-.75)
    assert np.all(sf.read(a)[0]==.25)
    with pytest.raises(ValueError):
        take_tools.compose(job, a, a, (0, 12000))


def test_take_alignment_before_comp(tmp_path):
    path = tmp_path/"take-v2-100-0-dry.wav"
    samples = np.zeros((1000, 2), np.float32)
    samples[400] = .5
    sf.write(path, samples, 48000, subtype="FLOAT")
    for shift in (-5, 5):
        take_editor.save_notes(path, shift=shift)
        data, rate = take_tools.read_aligned(path)
        assert np.argmax(data[:, 0]) == 400+shift*48
    np.testing.assert_array_equal(sf.read(path)[0], samples)
