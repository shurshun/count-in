import numpy as np
import soundfile as sf

from countin import export, preview
from countin.core import io
from countin.jobs import Job
from countin.session import Track, Settings


def test_print_is_audible_in_play_and_export(tmp_path):
    sr = 44100
    raw = np.zeros((sr*2,2), np.float32)
    printed = raw.copy()
    printed[13000:14000] = .125
    path = tmp_path/"original.wav"
    sf.write(path, raw, sr, subtype="FLOAT")
    t = Track(path, t0=0., duration=2., fx=(printed, {}))
    t.info, t.source_revision = io.probe(path), export.source_revision(path)
    s = Settings("even", 1, "4/4", None, 0, count_enabled=False, fill=False, output_bits=24, fmt="wav")
    job = Job(None)
    out = preview.preview_job(job,t,s,raw,sr,None,False)[1]
    np.testing.assert_allclose(out.copy(), printed)
    dest = tmp_path/"printed.wav"
    export.save_job(job, t, s, None, destination=dest, source=raw)
    np.testing.assert_allclose(sf.read(dest)[0], printed, atol=2e-6)
    assert not sf.read(path)[0].any()
