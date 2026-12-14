from types import SimpleNamespace

import numpy as np
import pytest

from countin import gui
from countin.core import playback_cache, practice, render, songs, stemcache, stems, zones
from countin.diagnostics import Metrics
from countin.jobs import Cancelled, Job
from countin.waveform import Wave, peaks_per_ms


@pytest.mark.parametrize("sr,tail", [(44100, 1), (48000, 137), (22050, 0)])
def test_block_mix_keeps_last_bin_and_pause_levels(sr, tail):
    pcm = np.random.default_rng(7).normal(size=(4 * sr + tail, 2)).astype(np.float32)
    parts = {"guitar": pcm * .6}
    levels = {"guitar": -9}
    pans = {"guitar": -45}
    bars = [zones.Bar(i, i + 1, [i, i + .5]) for i in range(4)]
    memo = {}
    job = Job(None)
    env = gui.mix_job(job, 0, pcm, sr, parts, levels, (bars, -18, levels, False, -6), memo, pans)[2]
    np.testing.assert_array_equal(env, peaks_per_ms(stems.attenuate(pcm, parts, levels, pans), sr))
    assert memo["pauses"][3] == zones.pause_levels(stems.attenuate(pcm, parts, levels), sr, bars, -6)
    job.cancelled.set()
    with pytest.raises(Cancelled):
        gui.mix_job(job, 1, pcm, sr, parts, levels, None, memo)


def test_silent_prefix_mixes_across_downbeat_without_song_copy():
    song = np.full((2**21, 2), .3, np.float32)
    sr = 44100
    clicks = [render.Click(-.5, True)]
    a, bus, offset, _ = render.preview_mix(song, sr, clicks, lazy=True)
    assert a.song is song and a.shape == (len(song) + int(offset * sr), 2)
    player = gui.Player()
    player.sr = sr
    for first in (0, a.pad - 17, a.pad + 3):
        ref = np.pad(song[:sr], ((a.pad, 0), (0, 0)))
        for solo in (set(), {"click"}):
            player.solo = solo
            def mix(base):
                return player._mix_segment(base, {"click": (bus, 0)}, first, first + 512, [], False)
            np.testing.assert_array_equal(mix(a), mix(ref))


def test_generation_reused_then_changed_on_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    audio = np.ones((800, 2), np.float32)
    def entry():
        parts = stemcache.load("song", ("guitar", "bass"), len(audio), parallel=False)
        return playback_cache.entry("song", (), (0, parts), {}, lambda: None)
    stemcache.save("song", {"guitar": audio, "bass": audio}, 8000)
    before = entry()
    assert before == entry()
    stemcache.save("song", {"guitar": -audio, "bass": audio}, 8000)
    assert before != entry()


@pytest.mark.parametrize("kind", ["tuning", "chords", "colour"])
def test_practice_disk_hit_and_corrupt_cache_recovery(kind, tmp_path, monkeypatch):
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    pcm = np.random.default_rng(8).normal(size=(44100, 2)).astype(np.float32)
    args = Job(None), kind, pcm, 44100, "song"
    first = practice.analyze(*args)[1]
    with monkeypatch.context() as patch:
        def unexpected(*args):
            pytest.fail("analysis repeated")
        patch.setattr(practice, "spectra", unexpected)
        np.testing.assert_equal(first, practice.analyze(*args)[1])
    path, = songs._analysis_path("song").parent.glob("practice-*.json")
    path.write_text("{", encoding="utf-8")
    np.testing.assert_equal(first, practice.analyze(*args)[1])
    assert playback_cache.inspect_cache("analysis") > 0
    playback_cache.inspect_cache("analysis", clear=True)
    assert not path.exists()


def test_bar_lookup_and_gaps():
    bars = [zones.Bar(1, 2, [1]), zones.Bar(2, 3, [2]), zones.Bar(4, 5, [4])]
    assert [Wave._bar_at(SimpleNamespace(bars=bars), t) for t in (0, 1, 2, 3, 4, 5)] == [None, 0, 1, None, 2, None]


def test_priority_preserves_deferred_cache_and_metrics():
    pending = Job(None, "file", None, {})
    practice_job = Job(None)
    w = SimpleNamespace(practice_task=practice_job, playback_cache_job=pending,
                        playback_cache_pending=None, lead_job=None)
    gui.Window._prioritize_play(w)
    assert pending.cancelled.is_set() and practice_job.cancelled.is_set()
    assert w.playback_cache_pending is pending.args
    metrics = Metrics()
    metrics.enable(True)
    for i in range(30):
        metrics.tick(1 + i / 100)
    metrics.tick(2)
    assert metrics.gaps == 1 and metrics._p95() == pytest.approx(.01)
    assert "underruns 3" in metrics.summary(3)


def test_resource_budget_on_dual_core(monkeypatch):
    import os
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    assert render._dsp_budget(True, False)[0] == 1
