import sys
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from countin import gui, music
from countin.core import cloud, io as audio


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
    track.path.touch()
    settings = gui.Settings("even", 1, "4/4", None, 0, fill=False, fmt="wav")
    info = audio.AudioInfo(8000, 1, codec="pcm_s16le")
    monkeypatch.setattr(audio, "decode", lambda _path: (np.zeros((8000, 1), np.float32), info))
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
