"""Offline analysis contracts shared by the editor and the CLI."""

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from countin.core import analyze as an, assets, lead_guitar, practice, songs, tone


def opening():
    beats = np.arange(.25, 16., .5)
    return an.Analysis(beats, beats[::4], 120., .25, .2, .7, .6, 4)


def test_disagreement_keeps_the_grid_and_roundtrips_an_alternative(tmp_path, monkeypatch):
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    a = opening()
    b = replace(a, confidence=.82, first_downbeat=2.25, bpm=121.)
    checked = an._compare_openings(a, b)
    assert checked.reviewed and checked.alt_downbeat == b.first_downbeat
    assert (checked.bpm, checked.first_downbeat, checked.confidence) == (120., .25, .2)
    assert checked.beats is a.beats and not a.notes and a.alt_downbeat is None
    assert an._compare_openings(replace(a, alt_downbeat=1.25), b).alt_downbeat == 1.25
    songs.save_analysis("test", 44100, 44100*16, checked, (0, False, .2))
    reloaded, _ = songs.load_analysis("test", 44100, 44100*16)
    assert reloaded.reviewed and reloaded.alt_downbeat == 2.25
    assert reloaded.notes == checked.notes


def test_review_keeps_uncertainty_and_flags_half_time():
    a = opening()
    b = replace(a, confidence=.81, first_downbeat=.26)
    assert an._compare_openings(a, replace(b, bpm=60.)).notes == ["first beat agrees, check tempo and meter"]
    assert an._compare_openings(a, replace(b, beats_per_bar=3)).alt_downbeat is None
    assert an._compare_openings(a, b).notes == ["second detector confirms the first beat"]
    weak = an._compare_openings(a, replace(b, first_downbeat=2.3, confidence=.39))
    assert weak.reviewed and not weak.notes and weak.alt_downbeat is None


def test_review_skips_confident_manual_and_checked_songs(monkeypatch):
    def no_load(*args):
        pytest.fail("unexpected checkpoint lookup")

    monkeypatch.setattr(assets, "path", no_load)
    for a in (replace(opening(), manual=True), replace(opening(), confidence=.4), replace(opening(), reviewed=True)):
        assert an.review_first(None, 44100, a) is a


def test_missing_review_model_keeps_primary(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "search_dirs", lambda: [tmp_path])
    monkeypatch.setattr(assets, "data_dir", lambda: tmp_path)
    a = opening()
    assert an.review_first(None, 44100, a) is a
    (tmp_path / assets.REVIEW).write_bytes(b"partial")
    assert an.review_first(None, 44100, a) is a


native_only = pytest.mark.skipif(not hasattr(tone.native, "detect_key"), reason="build the Rust extension")


@native_only
@pytest.mark.parametrize("sr", [8000, 11025, 44100, 48000, 96000])
def test_native_song_matches_numpy(sr, monkeypatch):
    t = np.arange(sr * 3 + 37) / sr
    x = np.zeros((len(t), 2), np.float32)
    for f in (220, 261.626, 329.628):
        x += (.15 * np.sin(2 * np.pi * f * t))[:, None].astype(np.float32)
    x[:, 1] += .05 * np.sin(2 * np.pi * 1700 * t)
    x[:sr//3] = 0
    x[-sr//3:] = 0
    x = x[:, ::-1]
    original = x.copy()
    job = SimpleNamespace(check_cancel=lambda: None)

    def outputs():
        return (an.detect_key(x, sr), practice.chords(job, x, sr),
                lead_guitar.estimate_lead(x, sr, job.check_cancel))

    native_key, native_chords, native_lead = outputs()
    monkeypatch.setattr(tone, "native", None)
    key, chords, lead = outputs()
    assert native_key[:2] == key[:2] and native_key[2] == pytest.approx(key[2], abs=2e-6)
    assert native_chords == chords
    np.testing.assert_allclose(native_lead, lead, atol=1e-6, rtol=1e-5)
    np.testing.assert_array_equal(x, original)


@native_only
@pytest.mark.parametrize("frames", [0, 1, 511, 512, 513, 2048, 65537])
def test_native_lead_edges(frames, monkeypatch):
    x = np.random.default_rng(42).normal(0, .1, size=(frames, 2)).astype(np.float32)
    result = lead_guitar.estimate_lead(x, 44100, lambda: None)
    assert result.shape == x.shape
    monkeypatch.setattr(tone, "native", None)
    np.testing.assert_allclose(result, lead_guitar.estimate_lead(x, 44100, lambda: None), atol=1e-6)


@native_only
@pytest.mark.parametrize("kind", ["lead", "chords"])
def test_native_analysis_can_cancel_between_batches(kind):
    calls = 0
    def cancel():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise InterruptedError

    x = np.zeros((44100*4, 2), np.float32)
    with pytest.raises(InterruptedError):
        if kind == "lead":
            lead_guitar.estimate_lead(x, 44100, cancel)
        else:
            practice.chords(SimpleNamespace(check_cancel=cancel), x, 44100)
