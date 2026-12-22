"""Grid, splice and codec-delay checks on synthetic signals with a known tempo and downbeat."""

from pathlib import Path
import numpy as np
import soundfile as sf
import pytest

from countin.core import io, render as rd
from countin.core.analyze import Analysis, analyze, beat_period, fit_grid, snap_onset
from countin.verify import find_onset

SR = 44100


@pytest.mark.parametrize("channels", [1, 2])
def test_analysis_mono_matches_frame_mean_without_mutating_source(channels):
    from countin.core.analyze import _analysis_mono

    pcm = np.random.default_rng(42).standard_normal((8193, channels), dtype=np.float32)
    pcm.setflags(write=False)
    for view in (pcm, pcm[::2, ::-1], pcm[:0]):
        actual = _analysis_mono(view)
        np.testing.assert_array_equal(actual, view.mean(axis=1))
        assert actual.dtype == np.float32 and not np.shares_memory(actual, pcm)


def impulse_song(t0: float, period: float, seconds: float, lead_silence: float = 0.0) -> np.ndarray:
    """Stereo song: optional silence, then a quiet pad, with a loud burst on every beat from t0."""
    n = int(seconds * SR)
    x = np.zeros((n, 2), np.float32)
    x[int(lead_silence * SR):] = 0.01
    for k in range(int((seconds - t0) / period)):
        s = int(round((t0 + k * period) * SR))
        x[s : s + 200] = 0.5
    return x


# --- grid ---

@pytest.mark.parametrize("meter,clicks", [("4/4", 4), ("3/4", 3), ("6/8", 6)])
def test_grid_ends_one_click_before_downbeat(meter, clicks):
    t0, period = 3.0, 0.5
    g = rd.click_grid(t0, period, bars=2, meter=meter)
    step = period / rd.METERS[meter][1]
    assert len(g) == 2 * clicks
    assert g[-1].time == pytest.approx(t0 - step)
    assert np.allclose(np.diff([c.time for c in g]), step)
    assert [c.accent for c in g] == [k % clicks == 0 for k in range(2 * clicks)]


def test_count_in_length_matches_formula():
    bpm, bars = 137.0, 2
    g = rd.click_grid(10.0, 60 / bpm, bars, "4/4")
    assert 10.0 - g[0].time == pytest.approx(bars * 4 * 60 / bpm)


def test_fit_grid_recovers_subframe_phase():
    rng = np.random.default_rng(0)
    t0, period = 1.2345, 60 / 141
    beats = t0 + np.arange(16) * period + rng.uniform(-0.01, 0.01, 16)  # 20 ms frame quantization
    p, phase, *_ = fit_grid(beats, 0)
    assert abs(phase - t0) < 0.004
    assert abs(60 / p - 141) < 1.5


def test_fit_grid_handles_half_time_intro():
    period = 0.32
    slots = [0, 2, 4, 6, *range(7, 20)]  # intro hits every other beat
    beats = 6.0 + np.array(slots) * period
    p, phase, _, share = fit_grid(beats, 0)
    assert p == pytest.approx(period) and phase == pytest.approx(6.0) and share == 1


@pytest.mark.parametrize("width", [3, 4])
def test_opening_pulse_rejects_subdivisions(width):
    from countin.core import analyze as an

    period, first = .44, 1.5
    # After the first two bars the detector starts reporting eighths too.
    pulses = np.arange(40)
    extra = np.arange(2 * width, 38) + .5
    peaks = first + np.sort(np.r_[pulses, extra]) * period
    downs = first + np.arange(9) * width * period
    result = an._opening_grid(peaks, downs, period)
    assert result is not None
    p, t0, _, _, grouping, agreement = result
    assert grouping == width and agreement == 1
    assert p == pytest.approx(period) and t0 == pytest.approx(first)


def test_duplicate_bar_labels_cost_confidence_without_halving_the_bar():
    first, period = .3, .63
    beats = first + np.arange(40) * period
    # A second label one pulse late on the first two bars, then half bars.
    downs = beats[[0, 1, 4, 5, 8, 12, 14, 16, 18]]
    pcm = impulse_song(first, period, 12)
    prob = np.ones(50 * 28)
    # Small performance variation makes the long fit less reliable.
    beats = beats + np.tile([0., -.014, 0., .014], 10)
    a = analyze(pcm, SR, (beats, downs, prob))
    assert a.beats_per_bar == 4
    assert a.bar_agreement == pytest.approx(4 / 7)
    assert a.first_downbeat == pytest.approx(first, abs=.001)
    assert a.alt_downbeat is None


def test_dense_intro_needs_four_matching_bars_to_use_half_time():
    first, period = .25, .36
    peaks = first + np.arange(64) * period / 2
    pcm = impulse_song(first, period, 12)
    prob = np.full(12 * 50, .3)
    a = analyze(pcm, SR, (peaks, peaks[::8], prob))
    assert a.period == pytest.approx(period)
    assert a.beats_per_bar == 4
    assert a.confidence <= prob.max()
    short = analyze(pcm, SR, (peaks, peaks[:24:8], prob))
    assert short.period == pytest.approx(period / 2)


def test_short_intro_cannot_override_conflicting_later_phase():
    from countin.core import analyze as an

    beats = .4 + np.arange(40) * .5
    assert an._opening_grid(beats, beats[[0, 4, 8, 13, 17, 21]], .5) is None
    assert an._opening_grid(beats, beats[[0, 4, 8, 12]], .5) is None
    moved = beats.copy()
    moved[8:] += .25
    assert an._opening_grid(moved, beats[::4], .5) is None


def test_local_fit_survives_a_missed_beat_and_a_late_fill(monkeypatch):
    from countin.core import analyze as an, tone

    first, period = 1.5, .435
    beats = first + np.arange(36) * period
    downs = beats[::4]
    # The opening pickup belongs before the first full bar.
    peaks = np.sort(np.r_[first - period, np.delete(beats, [1, 13, 15]), beats[13] + .5 * period,
                          beats[15] + .5 * period])
    song = impulse_song(first - period, period, 12, lead_silence=first-period)
    raw = peaks, downs, np.ones(50 * 20)
    native = an.analyze(song, SR, raw)
    monkeypatch.setattr(tone, "native", None)
    fallback = an.analyze(song, SR, raw)
    assert native.first_downbeat == pytest.approx(first, abs=.001)
    assert native.period == pytest.approx(period)
    assert native.pickup_start == pytest.approx(first - period, abs=.001)
    assert native.confidence == pytest.approx(fallback.confidence)
    assert native.first_downbeat == pytest.approx(fallback.first_downbeat)


def test_quiet_entry_requires_both_predictions_and_preserves_weak_warning():
    from countin.core import analyze as an

    first, period = .25, .66
    beats = first + np.arange(32) * period
    beats[1:] -= .045
    pcm = np.zeros((SR * 2, 2), np.float32)
    pcm[SR // 4:] = .002
    raw = beats, beats[::4], np.full(1200, .2)
    a = analyze(pcm, SR, raw)
    assert a.first_downbeat == pytest.approx(first, abs=.001)
    assert a.confidence < an.LOW_CONFIDENCE
    other = analyze(pcm, SR, (beats, beats[::4] + .04, raw[2]))
    assert other.first_downbeat < first - .01


@pytest.mark.parametrize("false_first", [False, True])
def test_pickup_does_not_move_the_first_full_bar(false_first):
    pickup, first_bar, period = 0.5, 1.5, 0.5
    beats = np.arange(pickup, 12, period)
    downbeats = np.arange(first_bar, 12, 4 * period)
    if false_first:
        downbeats = np.r_[pickup, downbeats]
    song = impulse_song(pickup, period, 12, lead_silence=pickup)
    a = analyze(song, SR, (beats, downbeats, np.ones(12 * 50)))
    assert a.first_downbeat == pytest.approx(first_bar, abs=0.003)
    assert a.pickup_start == pytest.approx(pickup)
    assert a.bpm == pytest.approx(120)
    clicks = rd.before_pickup(rd.click_grid(a.first_downbeat, a.period, 1, "4/4"),
                              a.pickup_start, 4 * a.period)
    assert [c.time for c in clicks] == pytest.approx([-0.5, 0], abs=0.003)
    assert [c.accent for c in clicks] == [True, False]


def test_pattern_grid_stretches_midi(tmp_path):
    import mido

    mid = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    for i, tick in enumerate([0, 480, 480, 480, 240]):  # beats 0, 1, 2, 3, 3.5
        tr.append(mido.Message("note_on", note=37, velocity=100, time=tick if i else 0))
    f = tmp_path / "p.mid"
    mid.save(f)

    g = rd.pattern_grid(f, first_downbeat=5.0, period=0.5, meter="4/4")
    assert [c.time for c in g] == pytest.approx([3.0, 3.5, 4.0, 4.5, 4.75])
    assert [c.accent for c in g] == [True, False, False, False, False]


def test_pattern_grid_quantizes_a_played_midi_onto_the_song_grid():
    # tests/data/count-in-played-96bpm.mid: an empty bar, then two bars played in by hand at 96 BPM, up to 30
    # ticks off the grid, kick and hi-hat together on each "1"
    f = Path(__file__).parent / "data" / "count-in-played-96bpm.mid"
    g = rd.pattern_grid(f, first_downbeat=10.0, period=0.5, meter="4/4")  # the song runs at 120 BPM
    assert [c.time for c in g] == pytest.approx([6.0, 7.0, 8.0, 8.5, 9.0, 9.25, 9.5, 9.75])
    assert [c.accent for c in g] == [True, False, True, False, False, False, False, False]
    assert g[-1].time < 10.0  # the pattern ends before the downbeat


# --- splice ---

def test_keep_pads_when_downbeat_is_too_early():
    t0, period = 0.3, 0.5
    song = impulse_song(t0, period, 4.0)
    clicks = rd.click_grid(t0, period, 1, "4/4")
    r = rd.render(song, SR, clicks, t0, "keep")
    expected = [int(round(c.time * SR)) + int(round(r.offset * SR)) for c in clicks]
    assert r.click_samples == expected
    assert r.click_samples[0] >= 0
    assert len(r.pcm) == len(song) + int(round(r.offset * SR))

    # The song stays untouched behind the pad, and its downbeat sits one click after the last click.
    downbeat = int(round((t0 + r.offset) * SR))
    assert downbeat - r.click_samples[-1] == pytest.approx(period * SR, abs=1)


def test_keep_overlays_without_pad_when_intro_is_long():
    t0, period = 5.0, 0.5
    song = impulse_song(t0, period, 8.0)
    r = rd.render(song, SR, rd.click_grid(t0, period, 1, "4/4"), t0, "keep")
    assert r.offset == 0 and len(r.pcm) == len(song)
    assert r.click_samples[0] == int(round(3.0 * SR))


def test_trim_cuts_only_leading_silence():
    t0, period = 4.0, 0.5
    song = impulse_song(t0, period, 7.0, lead_silence=3.5)
    r = rd.render(song, SR, rd.click_grid(t0, period, 1, "4/4"), t0, "trim")

    # 3.5 s of silence gone, count-in needs 2 s but only 0.5 s of audio is left, so 1.5 s gets padded.
    assert r.offset == pytest.approx(-2.0, abs=1 / SR)
    assert r.click_samples[0] == 0


def test_click_positions_round_independently():
    t0, period = 7.0, 60 / 133.3  # non-integer samples per beat
    clicks = rd.click_grid(t0, period, 2, "4/4")
    r = rd.render(impulse_song(t0, period, 9.0), SR, clicks, t0)
    assert r.click_samples == [int(round(c.time * SR)) for c in clicks]


# --- codec delay ---

def _click_track(sr: int, at: list[float], seconds: float) -> tuple[np.ndarray, np.ndarray]:
    _, lo = rd.load_samples(sr)
    x = np.zeros((int(seconds * sr), 2), np.float32)
    for t in at:
        s = int(round(t * sr))
        x[s : s + len(lo)] += lo[:, None] * 0.7
    return x, lo


def test_mp3_roundtrip_keeps_sample_position(tmp_path):
    at = [0.5, 1.0, 2.2222]
    x, lo = _click_track(SR, at, 3.0)
    f = tmp_path / "c.mp3"
    io.encode(x, io.AudioInfo(SR, 2), f)

    y, info = io.decode(f)
    assert abs(len(y) - len(x)) <= 1
    for t in at:
        found = find_onset(y.mean(axis=1), lo * 0.7, int(round(t * SR)), 3000)
        assert abs(found - round(t * SR)) <= 2, (t, found - round(t * SR))


def test_snap_onset_finds_attack_sample():
    x = np.full((SR, 2), 0.001, np.float32)
    x[int(0.5 * SR) + 37 :] = 0.4  # attack 37 samples after 0.5 s
    assert snap_onset(x, SR, 0.505) == pytest.approx(0.5 + 37 / SR, abs=1 / SR)


def test_snap_onset_ignores_sustained_audio():
    x = np.full((SR, 2), 0.3, np.float32)
    assert snap_onset(x, SR, 0.5) is None


# --- guitar ---

@pytest.mark.parametrize("db,left", [(-6.0, 10 ** (-6 / 20)), (float("-inf"), 0.0), (0.0, 1.0)])
def test_attenuate_scales_only_the_guitar(db, left):
    from countin.core.stems import attenuate

    rng = np.random.default_rng(1)
    guitar = rng.standard_normal((1000, 2)).astype(np.float32) * 0.2
    rest = rng.standard_normal((1000, 2)).astype(np.float32) * 0.2
    vocals = rng.standard_normal((1000, 2)).astype(np.float32) * 0.2
    out = attenuate(rest + guitar + vocals, {"guitar": guitar, "vocals": vocals}, {"guitar": db, "vocals": -6.0})
    assert np.allclose(out, rest + left * guitar + 10 ** (-6 / 20) * vocals, atol=1e-6)


@pytest.mark.slow
def test_stems_sum_back_to_the_mix_without_shift():
    """Over a chunk boundary and through resampling, the stems must add up to the input in place."""
    from countin.core.stems import separate

    sr = 48000  # forces the resample path
    rng = np.random.default_rng(0)
    x = np.zeros((sr * 12, 2), np.float32)  # longer than one 9.3 s chunk
    for t in (1.0, 9.0, 10.5):
        x[int(t * sr) : int(t * sr) + 2000] = rng.standard_normal((2000, 2)) * 0.3
    y = sum(separate(x, sr).values())
    assert y.shape == x.shape
    for t in (1.0, 9.0, 10.5):
        s0 = int(t * sr)
        seg_x, seg_y = x[s0 - 200 : s0 + 2200, 0], y[s0 - 200 : s0 + 2200, 0]
        lag = int(np.argmax(np.correlate(seg_y, seg_x[200:2200], "valid"))) - 200
        assert lag == 0, (t, lag)


def test_stereo_mask_planes_preserve_channels_phase_and_length():
    from types import SimpleNamespace
    import torch
    from countin.core import accel

    model = SimpleNamespace(stft_kwargs=dict(n_fft=256, hop_length=64), stft_window_fn=lambda: torch.hann_window(256))
    x = torch.randn((1, 2, 4096), generator=torch.Generator().manual_seed(175))
    spec = accel.stft_in(model, x).numpy()
    # Two distinct complex gains per stem, with a non-contiguous last axis.
    rng = np.random.default_rng(175)
    mask = rng.normal(size=(1, 6, *spec.shape[1:-1], 4)).astype(np.float32)[..., ::2]
    actual = accel.stft_out(model, spec, mask)
    assert actual.shape == (6, 2, 4096)
    for channel in range(2):
        orig = torch.stft(x[0, channel], **model.stft_kwargs, window=model.stft_window_fn(), return_complex=True)
        gain = torch.view_as_complex(torch.from_numpy(mask[0, :, channel::2].copy()))
        expected = torch.istft(orig * gain, **model.stft_kwargs, window=model.stft_window_fn())
        torch.testing.assert_close(actual[:, channel], expected, atol=2e-6, rtol=1e-5)


@pytest.mark.slow
def test_mac_fp32_separator_matches_torch_cpu(monkeypatch):
    import sys
    if sys.platform != "darwin":
        pytest.skip("Core ML requires macOS")
    import torch
    from countin.core import accel, stems

    backend = accel.load()
    if backend is None or not backend.name.startswith("Core ML"):
        pytest.skip("Core ML unavailable")
    model, names, chunk = stems._model()
    audio = np.random.default_rng(42).normal(0, .08, size=(chunk, 2)).astype(np.float32)
    with torch.no_grad():
        ref = model.float().cpu()(torch.from_numpy(audio.T.copy())[None])[0].numpy().transpose(0, 2, 1)

    def check():
        parts = stems.separate(audio, stems.MODEL_SR)
        result = np.stack([parts[name] for name in names])
        assert np.linalg.norm(result - ref) < 1e-4 * np.linalg.norm(ref)

    check()
    assert stems.last[1] == backend.name
    if stems._device() == "mps":
        monkeypatch.setattr(accel, "load", lambda precision: None)
        try:
            check()
            assert all(t.dtype == torch.float32 for t in model.parameters())
        finally:
            model.cpu()


def test_chunks_cover_the_track():
    from countin.core.stems import _chunk_starts

    for n in (5, 100, 1000, 1001):
        starts = _chunk_starts(n, 100, 50)
        assert starts[0] == 0 and starts[-1] + 100 >= n and all(b - a <= 50 for a, b in zip(starts, starts[1:]))


# --- formats ---

@pytest.mark.parametrize("ext,bits", [(".flac", 16), (".flac", 24), (".m4a", 16), (".m4a", 24), (".wav", 16), (".wav", 24)])
def test_lossless_roundtrip_is_sample_exact(tmp_path, ext, bits):
    x, lo = _click_track(SR, [0.5, 1.2345], 2.0)
    f = tmp_path / f"c{ext}"
    io.encode(x, io.AudioInfo(SR, 2, codec="flac", bits=bits), f)

    y, info = io.decode(f)
    assert info.lossless and info.bits == bits
    assert len(y) == len(x)
    assert np.max(np.abs(y - x)) < 2 / 2 ** (bits - 1)


def test_default_format_follows_source():
    assert io.AudioInfo(SR, 2, codec="mp3").format == "mp3"
    assert io.AudioInfo(SR, 2, codec="alac", bits=16).format == "alac"
    assert io.AudioInfo(SR, 2, codec="pcm_s24le", bits=24).format == "flac"


def test_snap_onset_prefers_attack_nearest_the_grid():
    x = np.zeros((SR, 2), dtype=np.float32)
    x[int(0.482 * SR):, :] = 0.05  # quiet pick noise 18 ms early
    x[int(0.500 * SR):, :] = 0.8
    assert snap_onset(x, SR, 0.501) == pytest.approx(0.5, abs=2 / SR)


def test_snap_onset_works_at_file_start():
    x = np.zeros((SR, 2), dtype=np.float32)
    x[int(0.010 * SR):, :] = 0.5
    assert snap_onset(x, SR, 0.012) == pytest.approx(0.010, abs=2 / SR)


@pytest.mark.parametrize("bpb, meter_beats, factor", [(6, 2, 3), (8, 4, 2), (2, 4, 0.5), (4, 4, 1), (5, 4, 1)])
def test_beat_period_rescales_from_bar_length(bpb, meter_beats, factor):
    a = Analysis(beats=np.array([]), downbeats=np.array([]), bpm=120, first_downbeat=0, confidence=1,
                 activation=1, regularity=1, beats_per_bar=bpb)
    assert beat_period(a, meter_beats)[0] == pytest.approx(0.5 * factor)


def test_render_rejects_downbeat_past_end():
    x = np.zeros((SR, 2), dtype=np.float32)
    with pytest.raises(ValueError):
        rd.render(x, SR, rd.click_grid(1.5, 0.5, 1, "4/4"), 1.5)


def test_samples_start_at_their_attack(tmp_path):
    hit = np.r_[np.zeros(441), np.ones(100)].astype(np.float32)
    for name in ("stick_hi.wav", "stick_lo.wav"):
        sf.write(tmp_path / name, hit, SR, subtype="FLOAT")
    hi, lo = rd.load_samples(SR, tmp_path)
    assert hi[0] == lo[0] == 1.0


def test_buildup_matches_the_live_count_in():
    """2 bars of 4/4: quarters up to the middle of the last bar, eighths over its second half, getting louder."""
    b = rd.buildup_grid(10.0, 0.5, 2, "4/4")
    beats = [(x.time - 10.0) / 0.5 for x in b]
    assert beats == pytest.approx([-8, -7, -6, -5, -4, -3, -2, -1.5, -1, -0.5])
    assert [x.accent for x in b] == [True, False, False, False, True] + [False] * 5
    gains = [x.gain for x in b]
    assert gains == sorted(gains) and gains[-1] == pytest.approx(rd.BUILDUP_TO)


@pytest.mark.parametrize("meter", list(rd.METERS))
def test_buildup_ends_half_a_click_before_downbeat(meter):
    beats, sub = rd.METERS[meter]
    for bars in (1, 2):
        b = rd.buildup_grid(5.0, 0.6, bars, meter)
        assert b[-1].time == pytest.approx(5.0 - 0.3 / sub)
        assert b[0].time == pytest.approx(5.0 - bars * beats * 0.6)


def test_output_name_tells_the_backing_levels():
    song = Path("/m/Song.flac")
    assert io.output_path(song, "mp3", {}).name == "Song_countin.mp3"
    assert io.output_path(song, "flac", {"guitar": float("-inf"), "vocals": -6.0}).name == \
        "Song_backing_guitar-off_vocals-6dB.flac"


def test_update_check_offers_only_newer_releases():
    from countin import update

    base = f"https://github.com/{update.REPO}/releases/download/v0.2.0/"
    rel = {"tag_name": "v0.2.0",
           "assets": [{"name": "Count-In-windows-x64.zip", "browser_download_url": base + "Count-In-windows-x64.zip"},
                      {"name": "Count-In-macos-arm64.zip", "browser_download_url": base + "Count-In-macos-arm64.zip"}]}
    found = update.newer_release(rel, "0.1.0")
    assert found.version == "0.2.0" and found.url == base + f"Count-In-{update.asset_suffix()}"
    assert not found.installer
    for name in ("Count-In-windows-x64.exe", "Count-In-macos-arm64.dmg"):
        rel["assets"].append({"name": name, "state": "uploaded", "browser_download_url": base + name})
    manual = update.newer_release(rel, "0.1.0")
    assert manual.url == found.url and manual.installer == found.url[:-4] + (".exe" if "windows" in found.url else ".dmg")
    assert update.newer_release(rel, "0.2.0") is None
    assert update.newer_release(rel, "0.10.0") is None
    assert update.newer_release(rel, "0.2.0rc1").version == "0.2.0"
    assert update.newer_release({"tag_name": "v1.2.0"}, "1.2") is None

    # Links outside the repository fall back to its release page.
    evil = {"tag_name": "v9.0.0", "assets": [{"name": f"x-{update.asset_suffix()}",
                                             "browser_download_url": "https://evil.example/app.zip"}]}
    assert update.newer_release(evil, "0.1.0").url == f"https://github.com/{update.REPO}/releases/latest"

    # The asset's sha256 digest enables self-update; any other digest leaves it off.
    asset = {"name": f"Count-In-{update.asset_suffix()}", "browser_download_url": base + "x.zip"}
    def sha(**extra):
        return update.newer_release({"tag_name": "v0.2.0", "assets": [{**asset, **extra}]}, "0.1.0").sha256
    assert sha(digest="sha256:ab12") == "ab12" and sha(digest="md5:ab12") == "" and sha() == ""


def test_update_helper_swaps_the_bundle_after_the_app_exits(tmp_path):
    """The real helper updates a custom install name and leaves the neighboring stable app alone."""
    import subprocess
    import sys
    import time

    from countin import update

    suffix = "" if sys.platform == "win32" else ".app"
    stable = tmp_path / f"Count-In{suffix}"
    stable.mkdir()
    (stable / "version").write_text("stable")
    root = tmp_path / f"My Dev Copy{suffix}"
    (root / "lib").mkdir(parents=True)
    (root / "lib" / "v").write_text("old")
    stage = tmp_path / ".staged-with-a-space here"
    new = stage / "new" / f"Count-In Dev{suffix}"
    (new / "lib").mkdir(parents=True)
    (new / "lib" / "v").write_text("new")

    app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    update.install_on_exit(root, new, relaunch=False, pid=app.pid)
    time.sleep(0.5)
    assert (root / "lib" / "v").read_text() == "old"  # still waiting for the app
    app.wait()
    for _ in range(100):
        # The helper renames root twice before deleting the staging directory.
        if not stage.exists() and (root / "lib" / "v").is_file() and (root / "lib" / "v").read_text() == "new":
            break
        time.sleep(0.2)
    log = update.HELPER_LOG.read_text(errors="replace") if update.HELPER_LOG.exists() else ""
    assert (root / "lib" / "v").read_text() == "new", log[-3000:]
    assert not stage.exists() and not root.with_name(root.name + ".old").exists()
    assert (stable / "version").read_text() == "stable"


def test_dev_update_uses_the_newest_platform_archive_and_verifies_it(tmp_path):
    import hashlib
    import sys
    import zipfile

    from countin import update

    suffix = update.asset_suffix()
    name = f"Count-In-dev-0.11.1.dev132-{suffix}"
    archive = tmp_path / name
    entry = "Count-In Dev/Count-In.exe" if sys.platform == "win32" else "Count-In Dev.app/Contents/MacOS/Count-In"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(entry, "new dev build")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    page = f"https://github.com/{update.REPO}/releases/download/{update.DEV_RELEASE_TAG}/"
    release = {"tag_name": update.DEV_RELEASE_TAG, "prerelease": True, "assets": [
        {"name": f"Count-In-dev-0.11.1.dev131-{suffix}", "state": "uploaded"},
        {"name": name, "state": "uploaded", "browser_download_url": page + name, "digest": f"sha256:{digest}"},
        {"name": f"Count-In-dev-0.11.1.dev133-{suffix}", "state": "starter"},
        {"name": "Count-In-dev-0.11.1.dev133-windows-x64.exe", "state": "uploaded"},
        {"name": "Count-In-dev-0.11.1.dev133-macos-arm64.dmg", "state": "uploaded"},
    ]}
    installer = name.removesuffix(".zip") + (".exe" if sys.platform == "win32" else ".dmg")
    assert not update.newer_dev_release(release, "0.11.1.dev131").installer
    candidate = {"name": installer, "state": "starter", "browser_download_url": page + installer}
    release["assets"].append(candidate)
    assert not update.newer_dev_release(release, "0.11.1.dev131").installer
    candidate.update(state="uploaded", browser_download_url=page + installer.replace("dev132", "dev131"))
    assert not update.newer_dev_release(release, "0.11.1.dev131").installer
    candidate["browser_download_url"] = page + installer
    found = update.newer_dev_release(release, "0.11.1.dev131")
    assert found.installer == page + installer
    assert update.newer_dev_release(release, "0.11.1.dev131+local.164").version == found.version
    assert (found.version, found.url, found.sha256) == ("0.11.1.dev132", page + name, digest)
    assert update.newer_dev_release(release, found.version) is None

    found.url = archive.as_uri()
    root = tmp_path / "Custom Dev"
    new = update.download(found, root)
    assert (new.parent / entry).read_text() == "new dev build"
    found.sha256 = "0" * 64
    with pytest.raises(ValueError, match="does not match its sha256"):
        update.download(found, root)
    assert list(tmp_path.glob(".Custom Dev.update-*")) == [new.parent.parent]

def test_icon_choice_is_light_or_dark_and_defaults_to_light(tmp_path):
    from PySide6.QtCore import QCoreApplication, QSettings

    from countin import gui
    from countin.core.io import resource

    QCoreApplication.setOrganizationName("CountInTest")
    QCoreApplication.setApplicationName("CountInTest")
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))

    assert gui.icon_choice() == "light"
    for saved, used in (("dark", "dark"), ("light", "light"), ("system", "light"), ("neon", "light")):
        QSettings().setValue(gui.ICON_KEY, saved)
        assert gui.icon_choice() == used
    for v in ("light", "dark"):
        assert resource("assets", "icons", v, "png", "Count-In-256.png").exists()

def test_organized_dir_levels_and_unsafe_names():
    tags = {"artist": "AC/DC", "album": "Back in Black", "date": "1980-07-25"}
    root = Path("/out")
    assert io.organized_dir(root, tags, True, True, True) == root / "AC_DC" / "1980 - Back in Black"
    assert io.organized_dir(root, tags, True, False, True) == root / "AC_DC" / "Back in Black"
    assert io.organized_dir(root, tags, False, True, False) == root / "1980"
    assert io.organized_dir(root, {}, True, True, True) == root / "Неизвестный исполнитель" / "Без альбома"
    assert io.output_path(Path("/m/Song.mp3"), "flac", {}, root / "x").as_posix() == "/out/x/Song_countin.flac"
    assert io.safe_name('Live: "Best"?. ') == "Live_ _Best__"


def test_describe_lossy_and_lossless():
    mp3 = io.AudioInfo(sr=44100, channels=2, codec="mp3", bitrate=320000)
    flac = io.AudioInfo(sr=96000, channels=2, codec="flac", bits=24, bitrate=2304000)
    assert io.describe(mp3) == "MP3 · 320 kbps · 44.1 кГц · стерео"
    assert io.describe(flac) == "FLAC · 24 бит · 96 кГц · стерео · сжатие до 50%"


def test_every_ui_string_has_an_english_version():
    """Every literal passed to _() in the app has an English entry, so the English UI shows no Russian."""
    import ast

    from countin import i18n

    root = Path(__file__).resolve().parents[1] / "src" / "countin"
    missing = []
    for f in (*root.glob("*.py"), root / "core" / "io.py"):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_" and node.args
                    and isinstance(node.args[0], ast.Constant) and node.args[0].value not in i18n.EN):
                missing.append(f"{f.name}:{node.lineno} {node.args[0].value!r}")

    # Constants translated where they are shown.
    from countin import gui
    parts = [t for _n, label, _i, tip in gui.PARTS for t in (label, tip)]
    for text in (*gui.ICON_CHOICES.values(), *gui.OUT_LEVELS.values(), gui.FORMAT_NAMES[None], i18n.LANGUAGES["system"],
                 *parts, *gui.JOB_WHY.values(), *gui.BUSY_WHY.values(), *gui.PHRASES, *gui.TIPS,
                 *(text for title, lines in gui.HELP for text in (title, *lines))):
        if text not in i18n.EN:
            missing.append(text)
    assert not missing, missing


def test_language_switch_changes_text():
    from countin import i18n

    info = io.AudioInfo(sr=48000, channels=1, codec="flac", bits=16, bitrate=500000)
    try:
        i18n.set_language("en")
        assert io.describe(info) == "FLAC · 16-bit · 48 kHz · mono · compressed to 65%"
        assert i18n._("Сохранено: {name}", name="a.mp3") == "Saved: a.mp3"
        i18n.set_language("ru")
        assert io.describe(info) == "FLAC · 16 бит · 48 кГц · моно · сжатие до 65%"
    finally:
        i18n.set_language("ru")


def test_mute_button_toggles_and_restores_level():
    from PySide6.QtWidgets import QApplication, QSlider
    from countin.gui import MUTE, MuteButton

    _app = QApplication.instance() or QApplication([])
    s = QSlider(minimum=MUTE, maximum=0, value=-6)
    b = MuteButton(s, "")
    b.click()
    assert s.value() == MUTE and b.isChecked()
    b.click()
    assert s.value() == -6 and not b.isChecked()
    s.setValue(MUTE)
    assert b.isChecked()


def test_pause_bars_and_hi_hat_only_inside_the_song():
    from countin.core import zones as zn

    # Two 4/4 bars at 0.5 s, then a 3/4 bar at 0.6 s, then 4/4 again
    beats = [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4, 4.6, 5.2, 5.8, 6.3, 6.8, 7.3]
    downs = [0, 2, 4, 5.8]
    bars = zn.bars_from(np.array(beats), np.array(downs), 8.0)
    assert [len(b.beats) for b in bars] == [4, 4, 3, 4]

    # a stray downbeat on the second beat of a bar folds back into that bar
    stray = zn.bars_from(np.array(beats), np.array([0, 0.5, 2, 4, 5.8]), 8.0)
    assert [(b.start, len(b.beats)) for b in stray[:2]] == [(0.0, 4), (2.0, 4)]

    # a pause mid-song: only the hi-hat on the bar's own beats, no stick count-in in front of it
    clicks = zn.zone_clicks(bars, zn.zones_from({2}), downbeat=0.0)
    assert [round(c.time, 3) for c in clicks] == [4.0, 4.6, 5.2]
    assert [c.accent for c in clicks] == [True, False, False]
    assert {c.voice for c in clicks} == {"hihat"}

    # an override plays a steady grid: bars 1-2 (2.0-5.8 s) at 120 BPM in 3/4
    z = zn.Zone(1, 2, bpm=120.0, beats=3)
    times = [round(c.time, 3) for c in zn.zone_clicks(bars, [z], downbeat=0.0)]
    assert times[:3] == [2.0, 2.5, 3.0]
    assert zn.describe(bars, z)[2:] == (120.0, 3)


def test_quiet_bars_and_runs():
    from countin.core import zones as zn

    sr = 1000
    x = np.full((4000, 2), 0.3, np.float32)
    x[1000:3000] = 0.001  # bars 1 and 2 nearly silent
    x[3500:] = 0.001  # a quiet ending is not a pause
    bars = [zn.Bar(float(i), float(i + 1), [float(i)]) for i in range(4)] + [zn.Bar(3.5, 4.0, [3.5])]
    bars[3] = zn.Bar(3.0, 3.5, [3.0])
    quiet = zn.quiet_bars(x, sr, bars, zn.level_db(x))
    assert quiet == {1, 2}
    assert zn.ranges(quiet | {0, 5}) == [(0, 2), (5, 5)]


def test_pause_runs_up_to_a_pickup_and_evens_out_a_lost_beat():
    from countin.core import zones as zn

    # A guitar-only intro: the detector gives bars of 6, 5 and 4 beats, then the band enters on the last
    # beat of bar 3 (a pickup) and plays 4/4 bars of 1.45 s from 6.37 s.
    sr = 1000
    x = np.full((12000, 2), 0.001, np.float32)
    x[6250:] = 0.3
    beats = [[0.44, 0.81, 0.99, 1.18, 1.56, 1.93], [2.06, 2.3, 2.42, 2.67, 3.05], [3.43, 3.8, 4.16, 4.54],
             [4.91, 5.28, 5.65, 6.02], [6.37, 6.73, 7.1, 7.46], [7.82, 8.18, 8.55, 8.91], [9.27, 9.63, 10.0, 10.36]]
    ends = [2.06, 3.43, 4.91, 6.37, 7.82, 9.27, 10.72]
    bars = [zn.Bar(b[0], e, b) for b, e in zip(beats, ends)]
    quiet = zn.quiet_bars(x, sr, bars, zn.level_db(x[6250:]))
    assert quiet == {0, 1, 2, 3}  # bar 3 counts: the pickup sits on its last beat

    (z,) = zn.zones_from(quiet)
    zb = zn.zone_bars(bars, z)
    assert [len(b.beats) for b in zb] == [4, 4, 4, 4]
    assert zb[0].start == 0.44 and zb[-1].end == 6.37
    _a, _b, bpm, n = zn.describe(bars, z)
    assert n == 4 and 160 < bpm < 164


def test_assets_search_order_and_copy(tmp_path, monkeypatch):
    from countin.core import assets

    monkeypatch.setattr(assets, "FILES", {"a.bin": (3, "", ""), "dir/b.bin": (2, "", "")})
    portable, data = tmp_path / "usb" / "assets", tmp_path / "data"
    monkeypatch.setattr(assets, "search_dirs", lambda: [portable, data])
    monkeypatch.setattr(assets, "data_dir", lambda: data)
    assert assets.missing() == ["a.bin", "dir/b.bin"]

    (portable / "dir").mkdir(parents=True)
    (portable / "a.bin").write_bytes(b"abc")
    (portable / "dir" / "b.bin").write_bytes(b"x")  # wrong size: incomplete
    assert assets.missing() == ["dir/b.bin"]
    assert assets.path("a.bin") == portable / "a.bin"

    (portable / "dir" / "b.bin").write_bytes(b"xy")
    assets.copy_from(portable)
    assert assets.has_all(data) and assets.path("dir") == portable / "dir"


def test_pauses_keep_manual_edits_and_join_without_extra_count_in():
    from countin.core import zones as zn

    beats = np.arange(0, 16, 0.5)
    bars = zn.bars_from(beats, beats[::4], 16.0)

    # the snapped "1" sits a few ms after the detected bar start: no second count-in, no lost hi-hat
    first = zn.zone_clicks(bars, [zn.Zone(0, 0)], downbeat=0.016)
    assert [c.voice for c in first] == ["hihat"] * 4

    # two pauses in a row run on as one hi-hat line
    joined = zn.zone_clicks(bars, [zn.Zone(1, 1), zn.Zone(2, 2)], downbeat=0.0)
    assert [c.voice for c in joined] == ["hihat"] * 8

    # an override describes itself as set; the automatic search keeps it
    edited = zn.Zone(3, 3, beats=6)
    assert zn.describe(bars, edited)[2:] == (120.0, 6)
    merged = zn.merge([edited], [zn.Zone(2, 4), zn.Zone(6, 6)])
    assert [(z.first, z.last) for z in merged] == [(3, 3), (6, 6)]


def test_waveform_peaks_stay_on_time_at_44_1_khz():
    from countin.gui import peaks_per_ms

    sr = 44100
    pcm = np.zeros((sr * 170, 2), np.float32)
    pcm[int(169.0 * sr)] = 1.0
    assert int(np.argmax(peaks_per_ms(pcm, sr))) == 169000


def test_pause_starts_right_after_the_last_hit_in_the_band_tempo():
    from countin.core import zones as zn

    # Four steady 4/4 bars of 2 s, the band's last hit on the "1" of bar 4, silence where the detector loses the
    # beat (bars of 5 and 6 beats), then the band again.
    sr = 1000
    x = np.full((24000, 2), 0.3, np.float32)
    x[8300:16000] = 0.001
    starts = [0, 2, 4, 6, 8, 10, 12.2, 14, 16, 18, 20, 22]
    bars = []
    for i, a in enumerate(starts):
        b = starts[i + 1] if i + 1 < len(starts) else 24.0
        n = {6: 5, 7: 6}.get(i, 4)
        bars.append(zn.Bar(a, b, list(a + (b - a) / n * np.arange(n))))
    quiet = zn.quiet_bars(x, sr, bars, zn.level_db(x[:8000]))
    assert min(quiet) == 4  # the bar with the last hit joins the pause

    (z,) = zn.zones_from(quiet)
    zb = zn.zone_bars(bars, z)
    assert [len(b.beats) for b in zb] == [4] * len(zb)  # the meter of the bars before the pause
    assert abs((zb[0].end - zb[0].start) - 2.0) < 0.1


def test_stem_cache_round_trip_and_pruning(tmp_path, monkeypatch):
    from countin.core import stemcache

    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    song = tmp_path / "song.wav"
    song.write_bytes(b"not really audio, only hashed")
    k = stemcache.key(song)
    st = {"guitar": np.full((1000, 2), 0.25, np.float32), "vocals": np.zeros((1000, 2), np.float32)}
    assert stemcache.load(k, tuple(st), 1000) is None
    stemcache.save(k, st, 44100)
    back = stemcache.load(k, tuple(st), 1000)
    assert np.allclose(back["guitar"], 0.25, atol=1e-4) and back["vocals"].shape == (1000, 2)
    assert stemcache.load(k, tuple(st), 999) is None  # another length is another song
    stemcache.prune(limit=0)
    assert stemcache.load(k, tuple(st), 1000) is None


def test_hi_hat_follows_the_music_level_around_a_pause():
    from countin.core import zones as zn

    beats = np.arange(0, 16, 0.5)
    bars = zn.bars_from(beats, beats[::4], 16.0)  # eight bars of 2 s
    quiet_verse = [-12.0, -12.0, -60.0, -60.0, -12.0, -12.0, 0.0, 0.0]
    gains = [c.gain for c in zn.zone_clicks(bars, [zn.Zone(2, 3)], 0.0, quiet_verse)]
    assert gains == pytest.approx([10 ** (-12 / 20)] * 8)  # as soft as the verse around it

    loud = [6.0] * 8
    assert zn.zone_gain(loud, zn.Zone(2, 3)) == pytest.approx(10 ** (3 / 20))  # capped above the count-in level
    assert {c.gain for c in zn.zone_clicks(bars, [zn.Zone(2, 3)], 0.0)} == {1.0}  # without levels: plain


def test_auto_threshold_counts_bleed_as_quiet():
    from countin.core import zones as zn

    sr = 1000
    rng = np.random.default_rng(0)
    # bars of 1 s: silence, then two bars with only guitar bleed left, then the band; one quieter bass bar
    levels = [-65] * 6 + [-28] * 2 + [-4] * 40 + [-13] + [-4] * 20
    x = np.concatenate([rng.standard_normal(sr) * 10 ** (db / 20) for db in levels]).astype(np.float32)[:, None]
    bars = [zn.Bar(float(i), float(i + 1), [float(i), i + 0.5]) for i in range(len(levels))]
    ref = zn.level_db(x)
    th = zn.auto_threshold(x, sr, bars, ref)
    assert th is not None
    quiet = zn.quiet_bars(x, sr, bars, ref, th)
    assert {6, 7} <= quiet and 48 not in quiet  # the bleed bars count as quiet, the bass bar does not

    flat = np.ones((10 * sr, 1), np.float32) * 0.3
    assert zn.auto_threshold(flat, sr, bars[:10], zn.level_db(flat)) is None


def test_pause_build_up_runs_into_the_entry_in_eighths():
    from countin.core import zones as zn

    beats = np.arange(0, 16, 0.5)
    bars = zn.bars_from(beats, beats[::4], 16.0)  # 4/4 bars of 2 s
    plain = zn.zone_clicks(bars, [zn.Zone(2, 3)], 0.0)
    built = zn.zone_clicks(bars, [zn.Zone(2, 3)], 0.0, build_up=True)
    assert [c.time for c in plain] == [4, 4.5, 5, 5.5, 6, 6.5, 7, 7.5]
    # the last bar: quarters on 1 and 2, eighths over 3 and 4, the last three louder
    assert [c.time for c in built][4:] == [6, 6.5, 7, 7.25, 7.5, 7.75]
    assert [c.gain > 1 for c in built][-4:] == [False, True, True, True]


def test_pause_search_keeps_the_lowest_level_each_part_had():
    from countin import gui

    from types import SimpleNamespace

    t = gui.Track(Path("x.wav"))
    s = SimpleNamespace(levels={"guitar": float("-inf")})
    t.search_levels = gui.search_levels(t, s)
    s.levels = {"guitar": -5.0}  # raised again to check the hi-hat against it
    assert gui.search_levels(t, s) == {"guitar": float("-inf")}
    s.levels = {}
    assert gui.search_levels(t, s) == {"guitar": float("-inf")}
    s.levels = {"vocals": -12.0}
    assert gui.search_levels(t, s) == {"guitar": float("-inf"), "vocals": -12.0}


def test_render_slows_the_song_and_keeps_clicks_on_the_slowed_grid():
    sr = 48000
    pcm = np.zeros((sr * 4, 2), np.float32)
    pcm[sr * 2 : sr * 2 + 200] = 0.9  # the "1" at 2 s
    clicks = [rd.Click(1.0, True), rd.Click(1.5, False)]
    r = rd.render(pcm, sr, clicks, 2.0, speed=0.8)
    assert len(r.pcm) == pytest.approx(len(pcm) / 0.8, abs=2)
    assert [s / sr for s in r.click_samples] == pytest.approx([1.25, 1.875])
    hit = np.argmax(np.abs(r.pcm[int(2.3 * sr) : int(2.7 * sr), 0]) > 0.3) / sr + 2.3
    assert hit == pytest.approx(2.0 / 0.8 + r.offset, abs=0.003)  # the song's "1" moved to 2.5 s with them


def test_help_and_project_page_open_the_site_in_the_app_language():
    from countin import gui, i18n

    was = i18n.language()
    try:
        i18n.set_language("en")
        assert gui.site_url("guide/") == "https://count-in.app/guide/" and gui.site_url() == "https://count-in.app/"
        i18n.set_language("ru")
        assert gui.site_url("guide/") == "https://count-in.app/ru/guide/" and gui.site_url() == "https://count-in.app/ru/"
    finally:
        i18n.set_language(was)


# --- multitrack export ---

@pytest.mark.parametrize("speed", [1.0, 0.8])
def test_multitrack_click_and_audio_land_on_the_same_bar_grid(tmp_path, speed):
    """MIDI notes, read back through the file's own tempo map, and placed audio agree to the millisecond,
    with a tempo change and a count-in that reaches before the song start."""
    import mido

    from countin.core import daw, zones as zn

    t0, p1, p2 = 1.0, 0.5, 0.45  # 120 BPM for four bars, then about 133
    starts = [t0 + k * 4 * p1 for k in range(4)]
    starts += [starts[-1] + 4 * p1 + k * 4 * p2 for k in range(4)]
    bars = [zn.Bar(a, a + 4 * (p1 if i < 4 else p2), [a + j * (p1 if i < 4 else p2) for j in range(4)])
            for i, a in enumerate(starts)]
    clicks = rd.click_grid(t0, p1, 2, "4/4") + [rd.Click(b.beats[2], False) for b in bars]
    beats = [x for b in bars for x in b.beats]
    g = daw.grid(beats, bars, None, t0, p1, "4/4", min([0.0] + [c.time for c in clicks]))
    assert g.start <= -3.0 and all(a.end == b.start for a, b in zip(g.bars, g.bars[1:]))

    daw.write_clicks(tmp_path / "click.mid", g, clicks, "4/4", speed)
    now, got = 0.0, []
    for msg in mido.MidiFile(str(tmp_path / "click.mid")):
        now += msg.time
        if msg.type == "note_on":
            got.append(now)
    want = sorted((c.time - g.start) / speed for c in clicks)
    assert np.allclose(got, want, atol=1e-3)

    x = np.zeros((int(16 * SR), 1), np.float32)
    x[int(round(bars[5].beats[2] * SR))] = 1.0
    y = daw.place([x], SR, g, speed)[0]
    at = np.argmax(np.abs(y[:, 0])) / SR
    assert abs(at - (bars[5].beats[2] - g.start) / speed) < 2e-3


@pytest.mark.parametrize("meter,shift,ratio", [("4/4", 0, 1), ("3/4", 1, 1), ("4/4", 1, 2), ("4/4", 0, 0.5), ("6/8", 0, 1)])
def test_tempo_map_follows_the_marker_meter_and_tempo_the_user_set(tmp_path, meter, shift, ratio):
    """Steady 120 BPM song whose detected downbeats are wrong (bars of 3, 5 and 4 beats). The tempo map keeps
    one meter and one tempo from the "1" marker, also with the marker a beat later and with BPM doubled or halved."""
    import mido

    from countin.core import daw, zones as zn

    p = 0.5
    beats = [2.0 + k * p for k in range(64)]
    downs = [beats[i] for i in (0, 3, 8, 12, 16, 20, 24, 28, 32)]
    bars = zn.bars_from(beats, downs, 40.0)
    t0, period = beats[shift], p / ratio
    g = daw.grid(beats, bars, None, t0, period, meter, 0.0)
    daw.write_tempo(tmp_path / "t.mid", g, meter)
    track = mido.MidiFile(str(tmp_path / "t.mid")).tracks[0]
    sigs = {(m.numerator, m.denominator) for m in track if m.type == "time_signature"}
    beat_quarters = 1.5 if meter == "6/8" else 1
    bpms = [mido.tempo2bpm(m.tempo) for m in track if m.type == "set_tempo"]
    assert len(sigs) == 1
    assert np.allclose(bpms, 60 / period * beat_quarters, rtol=1e-3)
    assert any(abs(b.start - t0) < 1e-9 for b in g.bars)


@pytest.mark.parametrize("dark", [True, False])
@pytest.mark.parametrize("accent", ["#0a84ff", "#ffffff", "#d0d0d0", "#ffd60a", "#8c8c8c", "#101010", "#30d158", "#ff375f"])
def test_accent_controls_stay_readable_with_any_system_accent(monkeypatch, dark, accent):
    """Play and the primary buttons sit on the system accent. Any accent stays visible against the window and
    its icon and text stay readable on it; a white Play icon on a white accent once hid the button."""
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication

    from countin import gui

    app = QApplication.instance() or QApplication([])
    pal = QPalette(app.palette())
    for role in (QPalette.Highlight, QPalette.Accent):
        pal.setColor(QPalette.Active, role, QColor(accent))
    monkeypatch.setattr(app, "palette", lambda: pal)
    from countin import theme
    monkeypatch.setattr(theme, "is_dark", lambda _app: dark)
    acc = gui.accent_color(app)
    assert gui.contrast(acc, gui.window_color(dark)) >= 1.6
    assert gui.contrast(gui.on_accent(app), acc) >= 3.0


def test_song_click_keeps_quarters_where_the_detector_counts_eighths():
    from countin.core import daw

    beats = [0, 0.5, 1, 1.5, 2, 2.25, 2.5, 2.75, 3, 3.25, 3.5, 4, 4.5]  # eighths from 2 s to 3.5 s
    clicks = daw.song_clicks(beats, 0.01, 0.5, 4, "beep")
    assert [round(c.time, 2) for c in clicks] == [0.01, 0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5]
    assert [c.accent for c in clicks] == [True, False, False, False] * 2 + [True, False]


def test_clicks_turn_down_to_fit_a_loud_song_and_leave_it_untouched():
    sr = 8000
    song = np.full((sr, 1), 0.5, dtype=np.float32)
    song[sr // 2 :] = 0.0
    hit = np.ones(10, dtype=np.float32)
    clicks = [rd.Click(0.1, True), rd.Click(0.7, True)]
    r = rd.render(song, sr, clicks, 0.0, "keep", 0.0, (hit, hit))
    a, b = r.click_samples
    assert np.abs(r.pcm).max() <= rd.CEILING + 1e-6 and r.clipped == 0

    # past LIMIT_DB the click stops shrinking and the overs get counted
    hot = rd.render(song * 1.9, sr, clicks[:1], 0.0, "keep", 0.0, (hit, hit))
    assert hot.clipped == len(hit)
    assert r.pcm[a, 0] == pytest.approx(rd.CEILING)  # turned down to the ceiling
    assert r.pcm[b, 0] == pytest.approx(rd.CEILING)  # 1.0 over silence is above the ceiling too
    assert r.pcm[a + 20, 0] == pytest.approx(0.5)  # the song itself stays as it was


def test_player_loops_mixes_offset_stems_and_live_clicks():
    from types import SimpleNamespace
    from countin.gui import Player

    base = np.arange(20, dtype=np.float32)[:, None] / 100
    stem = np.full((5, 1), 0.01, dtype=np.float32)
    pl = Player()
    pl.src, pl.sr, pl.gains = (base, {"guitar": (stem, 4)}), 10, {"guitar": 0.0}
    pl.dry = pl.bad = 0
    pl.loop, pl.pos = (2, 8), 6
    pl.ticks = [(7, np.array([0.5], dtype=np.float32))]
    out = np.zeros((6, 1), dtype=np.float32)
    pl._fill(out, 6, None, SimpleNamespace(output_underflow=False))
    # 6 and 7 (muted stem sits at 4..8, click at 7), then back to the loop start: 2, 3, 4, 5
    assert out[:, 0] == pytest.approx([0.05, 0.56, 0.02, 0.03, 0.03, 0.04])
    assert pl.pos == 6 and pl.ticks == []  # a wrap drops the lead-in clicks


def test_transpose_shifts_pitch_and_keeps_length():
    sr = 22050
    t = np.arange(sr * 2) / sr
    x = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)[:, None]
    y = rd.stretch(x, sr, 1.0, 2)
    assert len(y) == len(x)
    spec = np.abs(np.fft.rfft(y[sr // 2 : sr // 2 + sr, 0]))
    assert np.argmax(spec) == pytest.approx(440 * 2 ** (2 / 12), abs=3)  # 1 Hz bins over one second


def test_key_of_a_minor_progression():
    from countin.core import analyze as an

    sr = 22050
    t = np.arange(sr * 2) / sr
    chords = [(220, 261.6, 329.6), (146.8, 174.6, 220), (164.8, 207.7, 246.9), (220, 261.6, 329.6)]
    x = np.concatenate([sum(np.sin(2 * np.pi * f * t) for f in c) for c in chords]) * 0.2
    tonic, minor, _conf = an.detect_key(np.stack([x, x], 1).astype(np.float32), sr)
    assert an.key_name(tonic, minor) == "Am" and an.key_name(tonic, minor, 2) == "Bm"


def test_render_returns_the_clicks_alone():
    sr = 8000
    song = np.full((sr, 2), 0.1, dtype=np.float32)
    hit = np.linspace(0.5, 0.0, 40, dtype=np.float32)
    r = rd.render(song, sr, [rd.Click(-0.25, True), rd.Click(0.5, False)], 0.0, "keep", 0.0, (hit, hit))
    pad = int(round(r.offset * sr))  # where the song starts
    music = r.pcm - r.click[:, None]
    assert np.allclose(music[:pad], 0) and np.allclose(music[pad:], 0.1)  # silence before the song, then the song
    assert r.click[r.click_samples[1]] == pytest.approx(0.5)


def test_loudness_reads_a_full_scale_tone_at_zero_and_normalize_respects_the_peak():
    sr = 48000
    t = np.arange(sr * 5) / sr
    x = np.sin(2 * np.pi * 997 * t)
    assert rd.loudness(np.stack([x, x], 1), sr) == pytest.approx(0.0, abs=0.2)  # BS.1770 reference
    quiet = (0.05 * np.stack([x, x], 1)).astype(np.float32)
    y = rd.normalize(quiet, sr)
    assert np.abs(y).max() <= 10 ** (-1 / 20) + 1e-6 and rd.loudness(y, sr) == pytest.approx(-14.0, abs=0.3)


def test_changes_newest_first_and_since():
    from countin import changes

    keys = [changes.version_key(v) for v, _d, _i in changes.RELEASES]
    assert keys == sorted(keys, reverse=True)
    assert [r[0] for r in changes.since("0.8.2", "0.9.1")] == ["0.9.1"]
    assert changes.since("0.10.0", "0.10.0rc1") == []
    assert [r[0] for r in changes.since("0.12.12.dev168", "0.12.12.dev169")] == ["0.12.12.dev169"]
    assert [r[0] for r in changes.since("0.12.11", "0.12.12")] == ["0.12.12"]
    assert not changes.since("0.12.12.dev169", "0.12.12.dev169+local.224")
    assert changes.rich("**a<b** c") == "<b>a&lt;b</b> c"
def test_eq_match_brings_one_spectrum_to_the_other():
    from countin.core import eqmatch

    sr = 44100
    rng = np.random.default_rng(1)
    noise = lambda: rng.standard_normal(sr * 4) * 0.1
    gaps = np.repeat(rng.random(16) > 0.3, sr // 4)  # the original guitar rests in a third of the song
    true = [eqmatch.Move(90, -6.0, 0.707, "low"), eqmatch.Move(400, 5.0, 1.0), eqmatch.Move(2500, -4.0, 1.4),
            eqmatch.Move(7000, 4.0, 0.707, "high")]
    target = eqmatch.apply(noise(), sr, true, level_db=-6.0) * gaps
    source = noise()
    r = eqmatch.match(source, target, sr)
    assert 1 <= len(r.moves) <= 6 and all(abs(m.gain_db) <= 6 for m in r.moves)
    assert abs(r.level_db + 6.0) < 1.5
    left = eqmatch.bands(target, sr) - eqmatch.bands(eqmatch.apply(source, sr, r.moves, r.level_db), sr)
    assert np.abs(left).max() < 2.0 and r.left_db < 2.0


def test_eq_match_lines_a_take_up_with_the_stem():
    from countin.core import eqmatch

    sr = 44100
    rng = np.random.default_rng(2)
    ref = rng.standard_normal(sr * 6) * np.repeat(rng.random(24) > 0.5, sr // 4)
    take = np.r_[np.zeros(31234), ref * 0.5][: len(ref)]  # started 0.7 s late
    assert abs(eqmatch.offset(take, ref, sr) + 31234) <= sr // 1000
    assert abs(eqmatch.offset(ref[5000:], ref, sr) - 5000) <= sr // 1000
