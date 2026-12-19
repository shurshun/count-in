"""Round trips through the real renderer and encoder, without an audio device."""
from dataclasses import replace

import numpy as np
import pytest
import soundfile as sf

from countin import export, preview
from countin.core import io, render as rd, timeline
from countin.jobs import Cancelled, Job
from countin.session import Settings, Track


def settings(**changes):
    return replace(Settings("even", 1, "4/4", None, 0., fill=False), **changes)


@pytest.mark.parametrize("pictures", [("png",), ("jpeg",), ("broken",), ("broken", "png")])
def test_mp3_export_keeps_audio_tags_and_readable_covers(tmp_path, pictures):
    from PySide6.QtGui import QImage

    # Build ID3v2.3 directly so a missing decoder cannot prevent creating the input.
    def frame(name, data):
        return name + len(data).to_bytes(4, "big") + b"\0\0" + data

    source = tmp_path / "input.mp3"
    signal = .1 * np.sin(2*np.pi*440*np.arange(44100)/44100)
    io.encode(signal.astype("f")[:, None], io.AudioInfo(44100, 1), source)
    raw = source.read_bytes()
    assert raw.startswith(b"ID3")
    skip = 10 + sum(n << shift for n, shift in zip(raw[6:10], (21, 14, 7, 0)))
    tag = frame(b"TIT2", b"\0Count-In")
    expected = []
    for kind in pictures:
        if kind == "broken":
            mime, data = b"image/png", b"missing image data"
        else:
            art = QImage(300, 300, QImage.Format_RGB32)
            art.fill(0xff0088ff)
            path = tmp_path / ("art." + kind)
            assert art.save(str(path))
            mime, data = b"image/" + kind.encode(), path.read_bytes()
            expected.append(data)
        tag += frame(b"APIC", b"\0" + mime + b"\0\x03" + kind.encode() + b"\0" + data)
    size = bytes((len(tag) >> shift) & 127 for shift in (21, 14, 7, 0))
    source.write_bytes(b"ID3\x03\0\0" + size + tag + raw[skip:])
    dest = tmp_path / "result.mp3"
    export.save_job(Job(None), Track(source, duration=1.), settings(count_enabled=False), None, destination=dest)
    audio, info = io.decode(dest)
    assert len(audio) == 44100 and .06 < np.std(audio) < .08
    assert info.tags["title"] == "Count-In" and not info.unsized_covers
    if expected:
        assert info.cover_stream is not None
        assert io.cover_bytes(dest, info.cover_stream, None) == expected[0]
    else:
        assert info.cover_stream is None


@pytest.mark.skipif(rd.tone.native is None, reason="optional Rust extension")
def test_file_mix_crosses_blocks_and_can_keep_full_click():
    sr = 44100
    song = np.linspace(.5, .94, 155000, dtype=np.float32)[:, None]
    hits = [rd.Click(65532 / sr, True, 1.5)]
    dry = song.copy()
    rd.ClickBus([(hits[0], 65532)], sr).mix(dry, 0)

    def mix(**changes):
        return np.concatenate(list(export.FileMix(song, {}, sr, hits, settings(**changes), None)))

    raw = mix(limit_click=False)
    np.testing.assert_allclose(raw, dry, atol=1e-6)
    assert raw.max() > 1 and mix().max() < raw.max()
    stage = mix(split=True)
    np.testing.assert_allclose(stage[:, 1], song[:, 0], atol=1e-6)
    np.testing.assert_allclose(stage[:, 0], (dry-song)[:, 0], atol=1e-6)
    stereo = mix(click_pan=100, limit_click=False)
    np.testing.assert_allclose(stereo[:, :1], song, atol=1e-6)
    np.testing.assert_allclose(stereo[:, 1:], raw, atol=1e-6)


@pytest.mark.parametrize("fmt,rate,bits", [
    ("wav", 44100, 16), ("flac", 48000, 24), ("alac", 88200, 16),
    ("wav", 96000, 24), ("mp3", 44100, 0), ("mp3", 0, 0),
])
def test_96k_export(tmp_path, fmt, rate, bits):
    source = tmp_path / "input.wav"
    sf.write(source, .1*np.sin(2*np.pi*440*np.arange(96000)/96000), 96000, subtype="PCM_24")
    dest = tmp_path / ("out"+io.FORMATS[fmt])
    s = settings(count_enabled=False, output_bits=bits, output_rate=rate, mp3_kbps=192)
    export.save_job(Job(None), Track(source, duration=1.), s, None, destination=dest)
    data, info = io.decode(dest)
    assert info.sr == (rate or 48000) and len(data) == info.sr
    assert info.bits == bits
    assert 0.06 < np.std(data) < .08
    if fmt == "mp3":
        assert abs(info.bitrate-192000) < 5000


def test_preview_keeps_long_intro_and_final_sample(tmp_path):
    sr = 44100
    frames = next(n for n in range(8*sr, 9*sr) if int(n/sr*sr) < n)
    path = tmp_path / "intro.wav"
    pcm = np.random.default_rng(2).uniform(-.05, .05, (frames, 2)).astype(np.float32)
    sf.write(path, pcm, sr, subtype="FLOAT")
    track = Track(path, t0=5., duration=frames/sr, edits=(timeline.Edit(2., 2.25),))
    track.info = io.probe(path)
    track.source_revision = export.source_revision(path)
    s = settings(speed=.9, limit_click=False, output_bits=24)
    memo = {}
    job = Job(None)
    _, music, parts, *_ = preview.preview_job(job, track, s, pcm, sr, None, False, audio_memo=memo)
    expected = music.copy()
    parts["click"][0].mix(expected, 0)
    assert len(expected) == pytest.approx((frames-.25*sr)/.9, abs=1)
    dest = tmp_path / "render.wav"
    for cache in (None, memo.get("audio")):
        export.save_job(job, track, s, None, destination=dest, source=pcm, memo=cache)
        np.testing.assert_allclose(io.decode(dest)[0], expected, atol=2e-6)


@pytest.mark.skipif(rd.tone.native is None, reason="streaming export requires Rust")
def test_cancel_preserves_existing_file(tmp_path):
    path = tmp_path / "source.wav"
    sf.write(path, np.ones((150000, 2), np.float32)*.02, 48000)
    dest = tmp_path / "user.wav"
    dest.write_bytes(b"keep me")
    class CancelDuringWrite(Job):
        checks = 0

        def check_cancel(self):
            self.checks += 1
            if self.checks == 4:
                self.cancelled.set()
            super().check_cancel()

    job = CancelDuringWrite(None)
    with pytest.raises(Cancelled):
        export.save_job(job, Track(path, duration=150000/48000), settings(), None, destination=dest)
    assert dest.read_bytes() == b"keep me"
    assert not list(tmp_path.glob(".count-in-export-*"))


def test_multitrack_rate_and_midi(tmp_path):
    path = tmp_path / "dry.wav"
    sf.write(path, np.ones((96000*3, 2), np.float32)*.05, 96000)
    track = Track(path, duration=3., t0=0., zones=[])
    track.bars = [export.zn.Bar(0., 2., [0., .5, 1., 1.5])]
    from countin.core.analyze import Analysis
    beats = np.arange(0., 3., .5)
    track.analysis = Analysis(beats, beats[::4], 120., 0., 1., 1., 1., 4)
    what = dict(parts=False, click=True, tempo=True, clickwav=True)
    _, folder, *_ = export.export_job(Job(None), track, settings(output_rate=44100), None, what)
    for name in ("dry.wav", "click.wav"):
        info = sf.info(folder / name)
        assert info.samplerate == 44100 and info.subtype == "FLOAT"
    for name in ("tempo.mid", "click.mid"):
        assert (folder / name).read_bytes().startswith(b"MThd")


def test_wave_bins_include_partial_tail():
    from countin.waveform import peaks_per_ms
    pcm = np.zeros((44101, 2), np.float32)
    pcm[[43, 44, 44100], 1] = [-.3, .2, -.8]
    peaks = peaks_per_ms(pcm, 44100)
    expected = np.zeros(1000, np.float32)
    expected[[0, 1, -1]] = [.3, .2, .8]
    np.testing.assert_array_equal(peaks, expected)


def test_surround_editor_downmix_keeps_center_and_source(tmp_path):
    from countin import gui
    path = tmp_path / "surround.wav"
    pcm = np.zeros((48000, 6), np.float32)
    pcm[100:200, 2] = .3
    pcm[500:600, 4] = -.1
    sf.write(path, pcm, 48000, format="WAVEX", subtype="PCM_24")
    original = path.read_bytes()
    track = Track(path, duration=1.)
    *_, mix, info = gui.preload_song(Job(None), path)
    assert (info.channels, info.source_channels) == (2, 6)
    assert mix.shape == (48000, 2)
    assert np.all(mix[150] > 0) and mix[550, 0] < 0
    track.info = info
    file = tmp_path / "stereo.wav"
    export.save_job(Job(None), track, settings(count_enabled=False), None, destination=file)
    np.testing.assert_allclose(io.decode(file)[0], mix, atol=2e-6)
    assert path.read_bytes() == original and io.probe(path).channels == 6


@pytest.mark.skipif(rd.tone.native is None, reason="optional Rust extension")
def test_stem_subtraction_and_stream_reconstruction():
    sr = 44100
    rng = np.random.default_rng(330)
    song, *parts = rng.uniform(-.25, .25, (5, sr, 2)).astype(np.float32)
    original = song.copy()
    rest = song.copy()
    for x in parts:
        rest -= x
    np.testing.assert_array_equal(rd.tone.native.stem_sum(song, parts, True), rest)
    regions = [(0, sr, .9, round(sr/.9), 0, 0)]
    old = rd.stream_preview([*parts, rest], sr, 0., regions, 0., None)
    new = rd.stream_preview([*parts, song], sr, 0., regions, 0., None, subtract_stems=True)
    for a, b in zip([old[0], *old[1]], [new[0], *new[1]], strict=True):
        np.testing.assert_array_equal(a[:], b[:])
    np.testing.assert_array_equal(song, original)


@pytest.mark.skipif(rd.tone.native is None, reason="optional Rust extension")
def test_native_clicks_skip_cuts_and_pause_boundaries(monkeypatch):
    from countin import loop_audio
    from countin.core import tempo, zones

    track = Track(None)
    track.duration, track.t0, track.bpm = 18., 0., 120.
    track.sections = [tempo.Section(0., 120., "4/4", 0.)]
    track.bars = tempo.bars(track.sections, np.arange(0., 18., .5), 0., 18.)
    track.zones = [zones.Zone(2, 3, manual=True, count_in=True)]
    options = settings(click_all=True, speed=.95, fill=True, fill_bars=1)
    edits = (timeline.Edit(0., .5), timeline.Edit(1., 3., .8), timeline.Edit(2., 2.5), timeline.Edit(9., 10.))

    def render():
        clock = timeline.Timeline(track.duration, options.speed, edits)
        return (loop_audio.song_clicks_for(track, options, clock),
                [list(clock.stretch_regions(sr, a, b))
                 for sr in (44100, 48000, 96000) for a, b in [(-1., 20.), (.3, 9.2), (1.2, 18.), (2., 2.5)]])

    native = render()
    monkeypatch.setattr(rd.tone, "native", None)
    assert native == render()


@pytest.mark.parametrize("start,speed,edited", [(-.9, .95, False), (.223, 1., False),
                                                  (-.12, .9, True), (.334, 1., True)])
def test_block_export_matches_placement(tmp_path, start, speed, edited):
    import soxr
    from countin.core import daw

    sr = 96000
    signals = np.random.default_rng(174).uniform(-.2, .2, (3, 2*sr, 2)).astype("f")
    clock = timeline.Timeline(2., speed, (timeline.Edit(.65, .7, None),
                                          timeline.Edit(.82, 1.4, .85))) if edited else None
    grid = daw.Grid(start, [])
    tracks = dict(zip(("guitar", "drums", "other"), signals))
    expected = daw.place(list(tracks.values()), sr, grid, speed, clock=clock)
    daw.write_parts(tmp_path, tracks, sr, grid, speed, 0., clock, 44100, Job(None))
    for name, original in zip(tracks, expected):
        saved, rate = sf.read(tmp_path / (name + ".wav"), dtype="float32")
        assert rate == 44100
        np.testing.assert_allclose(saved, soxr.resample(original, sr, rate), atol=2e-6)


def test_block_export_cancel_preserves_destination(tmp_path):
    from countin.core import daw

    (tmp_path / "click.wav").write_bytes(b"previous")
    calls = 0
    def check():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise Cancelled

    with pytest.raises(Cancelled), daw.staged_export(tmp_path) as stage:
        daw.write_wav(stage / "click.wav", np.ones((96000, 1), "f"), 96000, check=check)
    assert (tmp_path / "click.wav").read_bytes() == b"previous"
