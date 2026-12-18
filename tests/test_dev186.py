from dataclasses import replace

import numpy as np
import pytest

from countin import gui, preview
from countin.core import render, stemcache
from countin.jobs import AudioWork, Job
from countin.player import Player


def test_prefix_requires_the_same_native_sample_clock(monkeypatch):
    monkeypatch.setattr(render, "_dsp_budget", lambda *_: (2, 512 << 20))
    assert preview._prefix_frames(13074768, 44100, .85, 0., 2, 6) == 13074768 // 16
    assert preview._prefix_frames(10923864, 44100, .85, 35., 2, 6) == 10923864 // 4
    # Native rounding in the binding differs by one sample for this pair.
    assert preview._prefix_frames(10923864, 44100, .90, 0., 2, 6) is None
    assert preview._prefix_frames(13074768, 44100, .85, 240., 2, 6) is None
    monkeypatch.setattr(render, "_dsp_budget", lambda *_: (1, 128 << 20))
    assert preview._prefix_frames(13074768, 44100, .85, 0., 2, 6) is None


@pytest.mark.parametrize("neutral", [False, True])
def test_continuous_playback_matches_uninterrupted_render(tmp_path, monkeypatch, neutral):
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    sr = 8000
    pcm = np.random.default_rng(77).normal(0, .05, (sr * 34, 2)).astype("f")
    cache = 0, {"guitar": pcm * .4, "bass": pcm * .2}
    track = gui.Track(tmp_path / "song.wav", key="song", duration=34., bpm=120., t0=0.)
    settings = gui.Settings("even", 1, "4/4", None, 0., speed=.85, fill=False)
    job = Job(None, work=AudioWork())

    def run(opts, **kw):
        with job.local_work("test"):
            return preview.preview_job(job, track, opts, pcm, sr, cache, False, original_only=neutral, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(render, "_dsp_budget", lambda *_: (2, 256 << 20))
        _, short, stems, *_, state = run(settings, prefix_at=0.)
        assert state.prefix and state.starter
        _, full, parts, *_, complete = run(settings)
    assert not complete.prefix and not complete.starter
    p = Player()
    p.src, p.sr = (short, stems), sr
    p.gains = {"guitar": 10 ** (-4 / 20)}
    join = len(short) - sr
    before = p._segment(short, stems, 0, join, [])
    p.pos = join
    assert p.replace_buffer(full, parts, lambda i: i, source_clock=complete, continuous=True)
    assert p.pos == join and p._fade is None
    np.testing.assert_array_equal(before, p._segment(full, parts, 0, join, []))
    np.testing.assert_array_equal(short[:len(short)], full[:len(short)])
    assert state.source_at(join / sr) == complete.source_at(join / sr)
    for key in parts.keys() - {"click"}:
        samples, offset = stems[key]
        assert offset == parts[key][1]
        np.testing.assert_array_equal(samples, parts[key][0][:len(samples)])
    assert not run(replace(settings, speed=1.), prefix_at=0.)[-1].prefix
    monkeypatch.setattr(render, "stretch_many", lambda *_a, **_kw: pytest.fail("recomputed cached mix"))
    assert not run(settings, prefix_at=0.)[-1].prefix


def test_prefix_matches_render_range_when_duration_rounds_down(tmp_path, monkeypatch):
    sr, frames = 44100, 1454384
    duration = frames / sr
    assert int(duration * sr) == frames - 1
    monkeypatch.setattr(render, "_dsp_budget", lambda *_: (2, 512 << 20))
    assert preview._prefix_frames(frames, sr, .85, 0., 2, 1)
    song = gui.Track(tmp_path / "song.wav", duration=duration, bpm=120., t0=0.)
    settings = gui.Settings("even", 1, "4/4", None, 0., speed=.85, fill=False)
    job = Job(None, work=AudioWork())
    pcm = np.random.default_rng(28).normal(0, .03, (frames, 2)).astype("f")
    with job.local_work("test"):
        _, short, *_, state = preview.preview_job(job, song, settings, pcm, sr, None, False, prefix_at=0.)
        _, full, *_, complete = preview.preview_job(job, song, settings, pcm, sr, None, False)
    assert complete.input_span == (0, frames)
    prefix = preview._prefix_frames(frames, sr, .85, 0., 2, 1)
    assert state.prefix and state.input_span == (0, prefix - round(.4 * sr))
    np.testing.assert_array_equal(short[:len(short)], full[:len(short)])


def test_late_seek_renders_only_the_cursor_neighbourhood(tmp_path, monkeypatch):
    sr = 8000
    frames = 128 * sr
    monkeypatch.setattr(render, "_dsp_budget", lambda *_: (2, 512 << 20))
    assert preview._prefix_frames(frames, sr, .8, 51., 2, 1) == 64 * sr
    track = gui.Track(tmp_path / "song.wav", duration=128., bpm=120., t0=0.)
    settings = gui.Settings("even", 1, "4/4", None, 0., speed=.8, fill=False)
    pcm = np.ones((frames, 2), np.float32) * .1
    *_, state = preview.preview_job(Job(None), track, settings, pcm, sr, None, False,
                                    starter_at=51., prefix_at=51.)
    assert state.starter and not state.prefix
    assert state.input_span == (round(45.5 * sr), 63 * sr)


def test_parallel_tempo_edit_cache_matches_one_worker(tmp_path, monkeypatch):
    from countin.core import timeline

    sr = 8000
    song = np.random.default_rng(9).normal(0, .03, (4*sr, 2)).astype("f")
    parts = {"bass": song * .3, "guitar": song * .5}
    clock = timeline.Timeline(4., .85, (timeline.Edit(1., 2., .9),))
    settings = gui.Settings("even", 1, "4/4", None, 0., speed=.85, fill=False)

    def run(workers):
        monkeypatch.setattr(render, "_dsp_budget", lambda *_: (workers, 384 << 20))
        return preview._render_to_cache(Job(None), tmp_path / f"{workers}.npy",
                                        round(clock.length * sr), song, parts, clock, sr, 0., 4., settings)

    base, stems = run(1)
    parallel, parallel_stems = run(2)
    np.testing.assert_array_equal(base, parallel)
    for name in parts:
        np.testing.assert_array_equal(stems[name], parallel_stems[name])
