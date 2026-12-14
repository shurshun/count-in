from dataclasses import replace

import numpy as np
import pytest

from countin import gui
from countin.core import playback_cache, practice, render, songs, stemcache
from countin.jobs import AudioWork, Cancelled, Job


def test_stems_use_sample_identity_and_reuse_peaks(tmp_path, monkeypatch):
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    pcm = np.random.default_rng(17).integers(-500, 500, (44100, 2)).astype(np.float32) / 32768
    stems = {"bass": pcm, "guitar": -pcm}
    stemcache.save("a", stems, 44100)
    loaded = stemcache.load("a", ("guitar", "bass"), len(pcm))
    def key(parts):
        return playback_cache.entry("a", (85,), (0, parts), {}, lambda: None)
    assert key(stems) == key(loaded)
    job = Job(None)
    expected = practice.analyze(job, "stems", loaded, 44100)[1]
    with monkeypatch.context() as patch:
        patch.setattr(practice, "stem_peaks", lambda *_: pytest.fail("repeated peak scan"))
        patch.setattr(stemcache, "pcm_digest", lambda *_: pytest.fail("repeated digest"))
        again = stemcache.load("a", ("guitar", "bass"), len(pcm))
        np.testing.assert_equal(expected, practice.analyze(job, "stems", again, 44100)[1])
    stemcache.save("a", {**stems, "bass": -pcm}, 44100)
    assert key(stemcache.load("a", ("guitar", "bass"), len(pcm))) != key(loaded)


def test_reuse_speed_before_stop_and_promote_original_to_full_mix(tmp_path, monkeypatch):
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    sr = 8000
    pcm = np.random.default_rng(45).normal(0, .03, (sr * 4, 2)).astype(np.float32)
    t = gui.Track(tmp_path / "song.wav", key="song", duration=4., bpm=120., t0=0.)
    s = gui.Settings("even", 1, "4/4", None, 0., speed=.85, fill=False, count_enabled=False)
    job = Job(None, work=AudioWork())
    cache = (0, {"guitar": pcm * .25, "bass": pcm * .125})
    lead = (cache[1]["guitar"], pcm * .1)
    def preview(speed, neutral=False):
        return gui.preview_job(job, t, replace(s, speed=speed), pcm, sr, cache, False, original_only=neutral,
                               prepared_lead=None if neutral else lead)
    _, neutral, parts, *_, state = preview(.85, True)
    assert set(parts) == {"click"} and state.original_only
    np.testing.assert_allclose(neutral[:len(neutral)], render.stretch(pcm, sr, .85), atol=1e-6)
    _, full, parts, *_, state = preview(.85)
    assert set(parts) == {"click", "bass", "guitar"} and state.lead is not None
    assert state.cache_write is None
    assert state.lead_path.exists()
    left = full[:len(full)] - parts["guitar"][0] - parts["bass"][0]
    np.testing.assert_allclose(left, render.stretch(pcm - cache[1]["bass"] - cache[1]["guitar"], sr, .85), atol=1e-6)
    preview(.90)
    monkeypatch.setattr(render, "stretch_many", lambda *_a, **_kw: pytest.fail("unexpected render"))
    _, replay, parts, *_, again = preview(.85)
    np.testing.assert_array_equal(again.lead, state.lead)
    np.testing.assert_array_equal(replay[:len(replay)], full[:len(full)])


def test_cancelled_write_and_low_disk(tmp_path, monkeypatch):
    path = tmp_path / "preview.npy"
    def stop():
        raise Cancelled
    def write(put):
        put(1, np.zeros((32, 2), np.float32))
    with pytest.raises(Cancelled):
        playback_cache.store(path, (2, 32, 2), write, stop)
    assert not list(tmp_path.iterdir())
    from types import SimpleNamespace
    monkeypatch.setattr(playback_cache.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert not playback_cache.store(path, (2, 32, 2), write, stop)
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(playback_cache, "LIMIT", 1)
    assert not playback_cache.store(path, (2, 32, 2), write, stop)


def test_low_memory_windows_keep_length_and_no_gaps(monkeypatch):
    sr = 8000
    data = np.sin(2 * np.pi * 440 * np.arange(sr * 9 + 1) / sr).astype(np.float32)[:, None]
    monkeypatch.setattr(render, "_dsp_budget", lambda *_: (1, 128 * 1024))
    token = render._limited_dsp.set(True)
    try:
        y, = render.stretch_many([data], sr, .85, check_cancel=lambda: None)
    finally:
        render._limited_dsp.reset(token)
    assert len(y) == round(len(data) / .85)
    assert np.isfinite(y).all()
    assert np.max(np.abs(np.diff(y[500:-500, 0]))) < .6
    assert min(np.std(p) for p in np.array_split(y[500:-500], 90)) > .3


def test_click_grid_refresh_keeps_pending_seek():
    from types import SimpleNamespace

    requests = []
    w = SimpleNamespace(job=None, restoring=False, play_start=None, want_play=True, resume_at=None,
                        preroll=False, pending_buffer=(None, {}, 44100, 38.9, True),
                        _queue_preview=lambda separate: requests.append((w.resume_at, w.preroll)))
    gui.Window._restart_preview(w)
    assert requests == [(38.9, True)]
