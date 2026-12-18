import sys
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from countin import gui, music
from countin.core import cloud, io as audio, lead_guitar, playback_cache, stemcache


def test_loop_count_in_inserts_click_only_blocks_and_keeps_wraps():
    player = gui.Player()
    player.src = (np.full((5, 2), .2, np.float32), {})
    player.set_loop((1, 4), np.array([.5, 0], np.float32), start_intro=True)
    status = SimpleNamespace(output_underflow=False)
    first = np.empty((7, 2), np.float32)
    second = np.empty((8, 2), np.float32)
    player._fill(first, len(first), None, status)
    player._fill(second, len(second), None, status)
    assert first[:, 0] == pytest.approx([.5, 0, .2, .2, .2, .5, 0])
    assert second[:, 0] == pytest.approx([.2, .2, .2, .5, 0, .2, .2, .2])
    assert player.laps == 3


def test_lead_reduction_preserves_side_panned_rhythm_and_sample_alignment():
    sr = 8192
    t = np.arange(sr) / sr
    lead = .3 * np.sin(2 * np.pi * 880 * t)
    rhythm = .3 * np.sin(2 * np.pi * 220 * t)
    guitar = np.column_stack((lead + rhythm, lead - rhythm)).astype(np.float32)
    remaining = guitar - lead_guitar.estimate_lead(guitar, sr, lambda: None)
    mid = remaining.mean(axis=1)
    side = (remaining[:, 0] - remaining[:, 1]) / 2
    assert np.linalg.norm(mid) < .6 * np.linalg.norm(lead)
    assert side == pytest.approx(rhythm, abs=.005)


def test_lead_cache_reuses_estimate_after_guitar_stem_disk_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path)
    sr = 8192
    t = np.arange(sr) / sr
    guitar = (.3 * np.sin(2 * np.pi * 880 * t)).astype(np.float32)[:, None]
    before = lead_guitar.cached_lead(guitar, sr, lambda: None)
    stemcache.save("test-stem", {"guitar": guitar}, sr)
    reopened = stemcache.load("test-stem", ("guitar",), len(guitar))["guitar"]

    def unexpected_recalculation(*args):
        pytest.fail("the estimate should come from the disk cache")

    monkeypatch.setattr(lead_guitar, "estimate_lead", unexpected_recalculation)
    after = lead_guitar.cached_lead(reopened, sr, lambda: None)
    assert after == pytest.approx(before, abs=5e-7)


def test_playback_cache_preserves_existing_audio_when_a_streamed_write_is_cancelled(tmp_path):
    path = tmp_path / "preview.npy"
    song = np.arange(64, dtype=np.float32).reshape(-1, 2)[:, ::-1]
    stems = {"guitar": song * .125}
    playback_cache.write(path, song, stems, lambda: None)
    checked = iter((None,))

    def cancel_during_write():
        if next(checked, True):
            raise gui.Cancelled

    with pytest.raises(gui.Cancelled):
        playback_cache.write(path, song * 0, stems, cancel_during_write)
    reopened, parts = playback_cache.read(path, tuple(stems), 2, len(song))
    np.testing.assert_array_equal(reopened, song)
    np.testing.assert_array_equal(parts["guitar"], stems["guitar"])
    assert list(tmp_path.iterdir()) == [path]


def test_lead_toggle_keeps_other_parts_and_respects_guitar_mute_and_solo():
    player = gui.Player()
    guitar = np.full((4, 1), .4, np.float32)
    base = guitar + .2
    stems = {"guitar": (guitar, 0)}
    player.lead = np.full_like(guitar, .25), 0, guitar
    player.gains = {"guitar": .5}
    assert player._segment(base, stems, 0, 4, []) == pytest.approx(np.full_like(guitar, .4))
    player.suppress_lead = True
    assert player._segment(base, stems, 0, 4, []) == pytest.approx(np.full_like(guitar, .275))
    player.gains = {"guitar": 0.}
    assert player._segment(base, stems, 0, 4, []) == pytest.approx(np.full_like(guitar, .2))
    player.solo = {"guitar"}
    assert not player._segment(base, stems, 0, 4, []).any()
    player.gains = {"guitar": 1.}
    assert player._segment(base, stems, 0, 4, []) == pytest.approx(np.full_like(guitar, .15))


def test_prepared_lead_stays_aligned_in_the_new_short_preview(tmp_path):
    sr = 8000
    wave = (.25 * np.sin(np.arange(20 * sr) * 2 * np.pi * 220 / sr)).astype(np.float32)
    guitar = np.column_stack([wave, wave])
    track = gui.Track(tmp_path / "song.wav", duration=20., bpm=120., t0=0.)
    settings = gui.Settings("even", 1, "4/4", None, 0., speed=.85)
    _, _, stems, _, _, _, _, state = gui.preview_job(
        gui.Job(None), track, settings, guitar, sr, (0, {"guitar": guitar}), False,
        starter_at=9., prepared_lead=(guitar, guitar))
    assert state.starter
    np.testing.assert_array_equal(state.lead, stems["guitar"][0])


def test_cloud_fallback_reuses_local_stems_without_running_the_model(tmp_path, monkeypatch):
    from countin.core import worker

    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    source = tmp_path / "song.wav"
    source.write_bytes(b"fixture identity")
    pcm = np.full((64, 2), .125, np.float32)
    parts = {name: pcm for name, *_ in gui.PARTS}
    local_key = stemcache.key(source)
    stemcache.save(local_key, parts, 8000)
    _, keys = stemcache.source_keys(source, lambda: None)
    from countin import separation
    monkeypatch.setattr(separation, "cloud_on", lambda: True)
    monkeypatch.setattr(separation, "cloud_overlap", lambda: 8)

    def cloud_unavailable(*args, **kwargs):
        raise cloud.CloudError("quota")

    def no_gpu(*args):
        pytest.fail("local separation should not run with cached local stems")

    monkeypatch.setattr(cloud, "shared_parts", lambda *a: None)
    monkeypatch.setattr(cloud, "separate", cloud_unavailable)
    monkeypatch.setattr(worker, "separator", no_gpu)
    local, overlap, cached = gui._stems(gui.Job(None), pcm, 8000, "fixture", song=source,
                                      stem_keys=keys, info=audio.AudioInfo(8000, 2))
    assert overlap is None and cached and local.keys() == parts.keys()
    np.testing.assert_array_equal(local["guitar"], pcm)


def test_new_seek_wins_over_an_inflight_audio_callback(monkeypatch):
    player = gui.Player()
    player.src = (np.zeros((2048, 2), np.float32), {})
    entered, release = threading.Event(), threading.Event()
    segment = player._segment

    def paused_mix(*args):
        entered.set()
        assert release.wait(3)
        return segment(*args)

    monkeypatch.setattr(player, "_segment", paused_mix)
    out = np.zeros((256, 2), np.float32)
    worker = threading.Thread(target=player._fill, args=(out, len(out), None, SimpleNamespace(output_underflow=False)))
    worker.start()
    try:
        assert entered.wait(3)
        player.seek(1024, [])
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive() and player.pos == 1024


def test_extending_playback_preserves_next_sample_mute_and_scheduled_click():
    player = gui.Player()
    player.sr = 1000
    player.gains = {"guitar": 0.}
    starter_guitar = np.full((120, 1), .2, np.float32)
    whole_guitar = np.full((300, 1), .2, np.float32)
    whole_song = np.linspace(0, .3, 300, dtype=np.float32)[:, None]
    player.src = (starter_guitar + .1, {"guitar": (starter_guitar, 0)})
    player.seek(40, [(80, np.array([.25], np.float32))])
    status = SimpleNamespace(output_underflow=False)
    out = np.empty((45, 1), np.float32)
    player._fill(out[:10], 10, None, status)
    assert player.replace_buffer(whole_song + whole_guitar, {"guitar": (whole_guitar, 0)}, lambda at: at + 100)
    player._fill(out, len(out), None, status)
    assert player.pos == 195
    assert out[0, 0] == pytest.approx(.1)
    assert out[30, 0] > .35  # the pending click survived the change of origin
    np.testing.assert_allclose(out[35:], whole_song[185:195], atol=1e-7)


def test_rate_switch_preserves_submitted_audio_and_interpolates_audible_position(monkeypatch):
    at = 100.
    monkeypatch.setattr(gui.time, "monotonic", lambda: at)
    player = gui.Player()
    player.sr = 1000
    old = gui.PreviewState(0., (.85,), None, None)
    new = gui.PreviewState(0., (.90,), None, None)
    player.src = (np.zeros((2000, 1), np.float32), {})
    player._source_clock = old
    player.seek(1000, [])
    out = np.empty((100, 1), np.float32)
    status = SimpleNamespace(output_underflow=False)
    player._fill(out, len(out), SimpleNamespace(currentTime=1., outputBufferDacTime=1.05), status)
    assert player.replace_buffer(player.src[0], {}, lambda sample: round(sample * .85 / .90), source_clock=new)
    assert player.pos == 1039
    at = 100.1
    player._fill(out, len(out), SimpleNamespace(currentTime=1.1, outputBufferDacTime=1.15), status)
    assert player.source_position(new) == pytest.approx(.8925)
    at = 100.12
    assert player.source_position(new) == pytest.approx(.9095)
    at = 100.2
    assert player.source_position(new) == pytest.approx(.9801)


def test_play_can_retry_a_failed_device_start(monkeypatch):
    devices = []

    class Stream:
        def __init__(self, **_kwargs):
            self.closed = False
            self.started = False
            devices.append(self)

        def start(self):
            if len(devices) == 1:
                raise OSError("test output unavailable")
            self.started = True

        def stop(self):
            self.started = False

        def close(self):
            self.closed = True

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(OutputStream=Stream, _terminate=lambda: None,
                        _initialize=lambda: None, query_devices=lambda **_: {"name": "test output"}))
    player = gui.Player()
    pcm = np.zeros((128, 2), np.float32)
    with pytest.raises(OSError):
        player.play(pcm, {}, 8000)
    assert devices[0].closed and player.stream is None
    try:
        player.play(pcm, {}, 8000)
        assert player.stream is devices[1] and devices[1].started
    finally:
        player.stop()


def test_interrupted_encoder_keeps_existing_output(tmp_path, monkeypatch):
    track = gui.Track(tmp_path / "source.wav")
    import soundfile as sf
    sf.write(track.path, np.zeros((8000, 1), np.float32), 8000)
    settings = gui.Settings("even", 1, "4/4", None, 0, fill=False, fmt="wav")
    info = audio.probe(track.path)
    output = gui.target_path(track.path, settings, info)
    output.write_bytes(b"existing export")

    def broken_encoder(_pcm, _info, path, **_kwargs):
        path.write_bytes(b"partial")
        raise OSError("test disk full")

    monkeypatch.setattr(audio, "encode", broken_encoder)
    with pytest.raises(OSError, match="disk full"):
        gui.save_job(gui.Job(None), track, settings, None)
    assert output.read_bytes() == b"existing export"


def test_file_without_audio_gets_a_normal_open_error(monkeypatch):
    monkeypatch.setattr(audio, "_run", lambda *_args, **_kwargs: b'{"streams":[]}')
    with pytest.raises(RuntimeError):
        audio.probe("video.m4a")


def test_music_import_retries_status_and_download_on_same_job(tmp_path, monkeypatch):
    requests = []

    def call(method, path, token, body=None, **_kwargs):
        requests.append((method, path))
        if method == "POST":
            return {"id": "existing"}
        if requests.count((method, path)) == 1:
            raise cloud._TemporaryCloudError("503")
        if path.endswith("/audio"):
            return b"audio"
        return {"status": "ready", "filename": "track.flac"}

    job = gui.Job(None)
    monkeypatch.setattr(job.cancelled, "wait", lambda _seconds: False)
    monkeypatch.setattr(cloud, "_call", call)
    monkeypatch.setattr(music, "imports_dir", lambda: tmp_path)
    saved = music.import_track(job, "test-token", {"id": 12, "title": "Track"})
    assert saved.read_bytes() == b"audio"
    assert requests == [("POST", "/v1/music/jobs"), *[("GET", "/v1/music/jobs/existing")] * 2,
                        *[("GET", "/v1/music/jobs/existing/audio")] * 2]


def test_stretched_loop_reuses_short_audio_and_does_not_mutate_source(tmp_path):
    from countin.core import timeline

    sr = 8000
    audio = np.full((sr * 60, 2), .25, np.float32)
    track = gui.Track(tmp_path / "song.wav", duration=60.)
    part = (0, {"guitar": audio * .25})
    memo = {}
    for speed in (.85, .90, .85):
        settings = gui.Settings("even", 1, "4/4", None, 0., loop_span=(38., 45.),
                                practice=timeline.Edit(38., 45., speed))
        _, base, _, _, _, _, _, state = gui.preview_job(gui.Job(None), track, settings, audio, sr, part, False,
                                                         audio_memo=memo)
        assert state.input_span == (round(32.5 * sr), round(45.5 * sr))
        assert state.sample_at(0., sr, len(base)) is None
        assert state.seconds_at(45.) - state.seconds_at(38.) == pytest.approx(7 / speed)
        if speed == .85 and len(memo["loops"]) == 1:
            first = base
    assert first is base and len(memo["loops"]) == 2
    np.testing.assert_array_equal(audio, .25)


def test_tempo_models_and_stem_models_are_independent(tmp_path, monkeypatch):
    from countin.core import assets

    monkeypatch.setattr(assets, "search_dirs", lambda: [tmp_path])
    assert assets.missing("analysis") == ["final0.ckpt"]
    assert all(name.startswith("separator/") for name in assets.missing("separator"))
    assert assets.missing_bytes("analysis") + assets.missing_bytes("separator") == assets.missing_bytes()


def test_clear_cache_never_removes_edits(tmp_path, monkeypatch):
    from countin.core import songs

    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    songs.save("abc", {"speed": 85})
    analysis = songs._analysis_path("abc")
    playback = tmp_path / "playback-v1" / "abc.npy"
    for path in (analysis, playback):
        path.parent.mkdir()
        path.write_bytes(b"123")
    assert playback_cache.inspect_cache("analysis", True) == 0 and not analysis.exists()
    assert playback_cache.inspect_cache("playback") == 3
    assert playback_cache.inspect_cache("playback", True) == 0 and not playback.exists()
    assert songs.load("abc") == {"speed": 85}


def test_cancelled_audio_work_releases_the_gate_and_restores_dsp_mode():
    from countin.core import render

    gate = gui.AudioWork()
    job = gui.Job(None, work=gate)
    with pytest.raises(gui.Cancelled):
        with job.local_work("test"):
            assert render._limited_dsp.get()
            job.cancelled.set()
            job.check_cancel()
    assert not gate.lock.locked() and not gate.waiters and not render._limited_dsp.get()
