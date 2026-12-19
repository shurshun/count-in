import hashlib
import http.client
import io
import json
import threading
import time
import urllib.error
from collections import Counter
from email.message import Message
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from countin.core import cloud, stemcache
from countin.i18n import _


def test_mac_fp32_cache_keeps_the_cloud_identity_and_ignores_old_local_audio(tmp_path, monkeypatch):
    source = tmp_path / "track.wav"
    audio = np.full((512, 2), .125, dtype=np.float32)
    sf.write(source, audio, 44100)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    monkeypatch.setattr(stemcache, "sys", SimpleNamespace(platform="win32"))
    source_id, previous = stemcache.source_keys(source, lambda: None)
    assert previous[None] == previous[2] == stemcache.key(source)
    stemcache.save(previous[None], {"drums": audio}, 44100)

    monkeypatch.setattr(stemcache, "sys", SimpleNamespace(platform="darwin"))
    current_id, keys = stemcache.source_keys(source, lambda: None)
    assert current_id == source_id
    for n in cloud.OVERLAPS:
        assert keys[n] == previous[n] == stemcache.key(source, n)
    assert keys[None] == stemcache.key(source) != previous[None]
    assert stemcache.load(keys[None], ("drums",), len(audio)) is None
    stemcache.save(keys[None], {"drums": -audio}, 44100)
    np.testing.assert_array_equal(stemcache.load(keys[None], ("drums",), len(audio))["drums"], -audio)
    np.testing.assert_array_equal(stemcache.load(previous[None], ("drums",), len(audio))["drums"], audio)


def test_model_revision_keeps_source_and_isolates_local_and_shared_cache(tmp_path, monkeypatch):
    from countin.core import assets

    song = tmp_path / "song"
    song.write_bytes(b"song")
    song_id, old = stemcache.source_keys(song, lambda: None)
    assert assets.SEPARATOR_REVISION == assets.LEGACY_SEPARATOR
    for n in cloud.OVERLAPS:
        legacy = hashlib.sha256(f"BS-Roformer-SW/{n}song".encode()).hexdigest()[:32]
        assert stemcache.key(song, n) == old[n] == legacy
    monkeypatch.setattr(assets, "SEPARATOR_REVISION", "next")
    same_id, new = stemcache.source_keys(song, lambda: None)
    assert same_id == song_id
    for n in old:
        assert new[n] == stemcache.key(song, n) != old[n]
    assert cloud.audio_identity(old[2], b"pcm") != cloud.audio_identity(new[2], b"pcm")
    assert cloud.shared_request("test", "proof", new[2], 2)["model_revision"] == "next"


def response(body, content_type, size=None):
    result = io.BytesIO(body)
    result.headers = Message()
    result.headers["Content-Type"] = content_type
    result.headers["Content-Length"] = str(len(body) if size is None else size)
    return result


def http_error(request, code):
    return urllib.error.HTTPError(request.full_url, code, "", None, io.BytesIO(b""))


@pytest.mark.parametrize("corrupt", [True, False])
def test_shared_stems_use_only_cache_routes_and_validate_all_five(monkeypatch, tmp_path, corrupt):
    import hashlib
    import hmac

    source = tmp_path / "track.wav"
    pcm = np.ones((512, 2), dtype=np.float32) * .25
    sf.write(source, pcm, 44100)
    sid = stemcache.key(source, 2)
    verifier = hashlib.sha256(b"count-in:shared:v1\0" + source.read_bytes()).hexdigest()
    files = {name: cloud._flac(pcm, 44100) for name in ("bass", "drums", "piano", "vocals", "guitar")}

    def send(req, timeout):
        assert req.method == "POST" and req.full_url.startswith(cloud.API + "/v1/shared")
        name = req.full_url.removeprefix(cloud.API + "/v1/shared").lstrip("/") or "lookup"
        body = json.loads(req.data)
        account = hashlib.sha256(b"other").hexdigest()
        quality = 0 if name == "lookup" else 2
        msg = f"{account}/{sid}/{quality}/{body['time']}/{name}".encode()
        assert body["proof"] == hmac.digest(verifier.encode(), msg, "sha256").hex()
        if name == "lookup":
            payload = dict(hit=True, quality=2, frames=len(pcm), channels=2, sr=44100,
                           parts={k: hashlib.sha256(v).hexdigest() for k,v in files.items()})
            return response(json.dumps(payload).encode(), "application/json")
        return response(b"bad" if corrupt and name == "piano" else files[name], "audio/flac")

    monkeypatch.setattr(cloud, "_open", send)
    cache = {}
    args = (source, sid, 0, 44100, pcm.shape, lambda *_: None, lambda: False, cache)
    if corrupt:
        with pytest.raises(cloud.CloudError, match="checksum"):
            cloud.shared_parts(*args, token="other")
        assert not cache
    else:
        parts, overlap = cloud.shared_parts(*args, token="other")
        assert overlap == 2 and cache == files
        assert all(np.array_equal(v, pcm) for v in parts.values())


@pytest.mark.parametrize("peak", [0.5, 1.5])
def test_new_song_second_key_checks_audio_and_never_creates_job(tmp_path, monkeypatch, peak):
    import hashlib
    import hmac
    from pathlib import Path

    song = tmp_path / "new.wav"
    pcm = np.linspace(-peak, peak, 512, dtype=np.float32).reshape(-1, 2)
    sf.write(song, pcm, 44100, subtype="FLOAT")
    source = stemcache.key(song, 2)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    names = ["guitar", "vocals", "drums", "piano", "bass"]
    requests = []
    inputs = []
    files = {}
    sha = lambda data: hashlib.sha256(data).hexdigest()

    def transport(req, timeout):
        path = req.selector
        requests.append(path)
        owner = req.get_header("Authorization") == "Bearer first"
        if path.startswith("/v1/shared"):
            body = json.loads(req.data)
            if len(body["id"]) == 32 or not files:
                return response(b'{"hit":false}', "application/json")
            assert not owner
            verifier = sha(f"count-in:audio:v2/{source}/{sha(inputs[0])}".encode())
            assert body["id"] == sha(verifier.encode())
            name = Path(path).name if path != "/v1/shared" else "lookup"
            msg = f"{sha(b'second')}/{body['id']}/{body['quality']}/{body['time']}/{name}"
            assert body["proof"] == hmac.digest(verifier.encode(), msg.encode(), "sha256").hex()
            if name == "lookup":
                assert body["quality"] == 0
                return response(json.dumps(dict(hit=True, quality=2,
                    parts={n: sha(files[n]) for n in names})).encode(), "application/json")
            assert body["quality"] == 2
            return response(files[name], "audio/flac")
        assert owner
        if path == "/v1/jobs":
            data = dict(id="job", status="uploading", upload="/v1/jobs/job/input")
        elif path.endswith("/input"):
            assert req.get_header("X-countin-source") == source
            inputs.append(b"".join(req.data))
            files.update(dict.fromkeys(names, inputs[0]))
            data = dict(ok=True)
        elif path.endswith("/start"):
            data = dict(status="done", stems={n: "/stems/" + n for n in names})
        else:
            return response(files[Path(path).name], "audio/flac")
        return response(json.dumps(data).encode(), "application/json")

    monkeypatch.setattr(cloud, "_open", transport)
    args = (song, source, source, pcm, 44100)
    first, q = cloud.separate_song(*args, 2, lambda *_: None, lambda: False, {}, token="first")
    assert q == 2 and requests.count("/v1/jobs") == len(inputs) == 1
    requests.clear()
    cache = {}
    second, q = cloud.separate_song(*args, 0, lambda *_: None, lambda: False, cache, token="second")
    assert q == 2 and set(first) == set(second) == set(names)
    assert len(requests) == 7 and all(p.startswith("/v1/shared") for p in requests)
    assert cache == ({} if peak > 1 else files)
    for n in names:
        np.testing.assert_array_equal(first[n], second[n])
        np.testing.assert_allclose(second[n], pcm, atol=5e-5)


def test_reopening_a_song_resumes_an_already_queued_cloud_job(monkeypatch, tmp_path):
    from countin.core import stemcache
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "stems")
    monkeypatch.setattr(cloud, "key", lambda: "reopen-test-token")
    pcm = np.full((64, 2), .125, dtype=np.float32)
    request_ids = []
    uploads = []
    starts = []
    closed = False
    path = "/v1/jobs/reopen-test"
    stem = f"{path}/stems/guitar.flac"

    def transport(method, url, token, body=None, **kwargs):
        nonlocal closed
        if method == "POST" and url == "/v1/jobs":
            request_ids.append(body["request_id"])
            if starts and request_ids[-1] == request_ids[0]:
                return {"id": "reopen-test", "status": "done", "stems": {"guitar": stem}}
            return {"id": "reopen-test", "status": "uploading", "upload": f"{path}/input"}
        if method == "PUT":
            uploads.append(url)
            return {"ok": True}
        if method == "POST" and url == f"{path}/start":
            starts.append(url)
            closed = True
            return {"id": "reopen-test", "status": "queued"}
        if method == "GET" and url == stem:
            data = io.BytesIO()
            sf.write(data, pcm, 8000, format="FLAC")
            return data.getvalue()
        pytest.fail(f"unexpected request: {method} {url}")

    monkeypatch.setattr(cloud, "_call", transport)
    with pytest.raises(cloud.Cancelled):
        cloud.separate(pcm, 8000, "9" * 32, lambda *_: None, lambda: closed)
    cloud._request_ids.clear()  # a new app process only has the on-disk request identity
    parts = cloud.separate(pcm, 8000, "9" * 32, lambda *_: None, lambda: False)
    assert request_ids == [request_ids[0]] * 2
    assert uploads == [f"{path}/input"] and starts == [f"{path}/start"]
    np.testing.assert_array_equal(parts["guitar"], pcm)


def test_cloud_reconnect_keeps_the_job_and_completed_parts(monkeypatch, tmp_path):
    monkeypatch.setattr(cloud, "key", lambda: "test-token")
    ticks = iter(range(1_000))
    monkeypatch.setattr(cloud, "time", SimpleNamespace(sleep=lambda _seconds: None, monotonic=ticks.__next__))
    pcm = np.full((64, 2), .125, dtype=np.float32)
    wav = io.BytesIO()
    with sf.SoundFile(wav, "w", 8000, 2, format="FLAC", subtype="PCM_16") as audio:
        audio.title = "Cloud stem fixture"
        audio.write(pcm)
    flac = wav.getvalue()
    assert b"Cloud stem fixture" in flac
    job_path = "/v1/jobs/test-job"
    stems = {part: f"{job_path}/stems/{part}.flac" for part in ("guitar", "vocals")}
    opens = Counter()
    create_bodies = []
    uploads = []
    progress = []
    downloads_started = threading.Barrier(2, timeout=3)

    def open_request(request, _timeout):
        path = request.selector
        opens[path] += 1
        attempt = opens[path]
        if path in stems.values() and attempt == 1:
            downloads_started.wait()
        if path == "/v1/jobs":
            create_bodies.append(json.loads(request.data))
            if attempt < 3:
                raise http.client.RemoteDisconnected()
            result = {"id": "test-job", "status": "uploading", "upload": job_path + "/input"}
        elif path == job_path + "/input":
            uploads.append(request.data.read())
            if attempt == 1:
                raise BrokenPipeError()
            result = {"ok": True}
        elif path == job_path + "/start":
            if attempt == 1:
                raise http_error(request, 502)
            result = {"id": "test-job", "status": "queued"}
        elif path == job_path:
            if not opens[job_path + "/start"]:
                result = {"id": "test-job", "status": "uploading", "input_uploaded": False}
            elif attempt == 2:
                raise http_error(request, 503)
            else:
                result = {"id": "test-job", "status": "done", "stems": stems}
        elif path == stems["vocals"] and attempt == 1:
            return response(flac[:len(flac) // 2], "audio/flac", size=len(flac))
        else:
            assert path in stems.values()
            return response(flac, "audio/flac")
        return response(json.dumps(result).encode(), "application/json")

    monkeypatch.setattr(cloud, "_open", open_request)
    downloaded = {}
    parts = cloud.separate(pcm, 8000, "1" * 32, lambda *args: progress.append(args), lambda: False,
                           cache_flac=downloaded)

    assert len(create_bodies[0]["request_id"]) == 32
    assert create_bodies == [create_bodies[0]] * 3
    assert len(uploads) == 2 and uploads[0] == uploads[1]
    assert opens == {"/v1/jobs": 3, job_path + "/input": 2, job_path + "/start": 2,
                     job_path: 3, stems["guitar"]: 1, stems["vocals"]: 2}
    assert set(parts) == {"guitar", "vocals"}
    for part in parts.values():
        np.testing.assert_array_equal(part, pcm)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path)
    stemcache.save("song", parts, 8000, flacs=downloaded)
    assert downloaded.keys() == parts.keys()
    assert all((tmp_path / "song" / f"{name}.flac").read_bytes() == flac for name in stems)
    assert sum("восстановления соединения" in text or "reconnect" in text for text, _, _ in progress) == 6
    travel = [done for text, done, _total in progress if text == _("Скачивание дорожек")]
    assert travel == sorted(travel)
    assert travel[-1] == cloud.STEPS


def test_cloud_stops_retrying_other_downloads_after_one_permanently_fails(monkeypatch):
    monkeypatch.setattr(cloud, "key", lambda: "test-token")
    recovering = threading.Event()
    cutoff = time.monotonic() + 5
    stems = {"guitar": "/guitar.flac", "vocals": "/vocals.flac"}

    def open_request(request, _timeout):
        if request.selector == "/v1/jobs":
            return response(json.dumps({"status": "done", "id": "test-job", "stems": stems}).encode(),
                            "application/json")
        if request.selector == stems["vocals"]:
            raise http_error(request, 503)
        assert recovering.wait(3)
        raise http_error(request, 404)

    def report(text, _done, _total):
        if text == _("Жду восстановления соединения с сервером"):
            recovering.set()

    monkeypatch.setattr(cloud, "_open", open_request)
    with pytest.raises(cloud.CloudError, match="404"):
        cloud.separate(np.zeros((64, 2)), 8000, "1" * 32, report, lambda: time.monotonic() > cutoff)
    assert time.monotonic() < cutoff


@pytest.mark.parametrize("code,expected", [(503, cloud.Cancelled), (429, cloud.CloudError)])
def test_cloud_retry_can_be_cancelled_and_does_not_retry_quota(monkeypatch, code, expected):
    monkeypatch.setattr(cloud, "key", lambda: "test-token")
    cancelled = False
    opens = 0

    def open_request(request, _timeout):
        nonlocal opens
        opens += 1
        raise http_error(request, code)

    def report(_text, _done, _total):
        nonlocal cancelled
        cancelled = opens > 0

    monkeypatch.setattr(cloud, "_open", open_request)
    with pytest.raises(expected):
        cloud.separate(np.zeros((64, 2)), 8000, "1" * 32, report, lambda: cancelled)
    assert opens == 1
    assert cancelled == (code == 503)


def test_shared_identity_reuses_only_the_same_pcm():
    pcm = np.random.default_rng(174).uniform(-2, 2, (8000, 2)).astype("f")
    source = "e" * 32
    flac, gain, identifier, verifier = cloud._prepare_audio(source, pcm, 44100)
    assert flac and gain < 1
    assert cloud._prepare_audio(source, pcm.copy(), 44100) == (None, gain, identifier, verifier)
    assert cloud._prepare_audio(source, pcm, 48000)[2] != identifier
    pcm[0] *= -1
    assert cloud._prepare_audio(source, pcm, 44100)[2] != identifier


def test_pending_shared_job_is_cancellable(monkeypatch):
    stop = threading.Event()
    def lookup(*args):
        stop.set()
        return {"hit": False, "pending": True}

    monkeypatch.setattr(cloud, "_call", lookup)
    with pytest.raises(cloud.Cancelled):
        cloud._shared_download("other", "secret", "e"*64, 4, 48000, (100, 2),
                               lambda *_: None, stop.is_set, {})


def test_simultaneous_upload_waits_and_downloads_without_restarting(tmp_path, monkeypatch):
    import hashlib

    song = tmp_path / "shared.wav"
    pcm = np.linspace(-1.8, 1.8, 4096, dtype="f").reshape(-1, 2)
    sf.write(song, pcm, 44100, subtype="FLOAT")
    source = stemcache.key(song, 2)
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path / "cache")
    requests, files = Counter(), {}

    def transport(req, timeout):
        path = req.selector
        requests[path] += 1
        if path == "/v1/shared":
            if requests[path] < 3:
                result = dict(hit=False)
            elif requests[path] == 3:
                result = dict(hit=False, pending=True)
            else:
                result = dict(hit=True, quality=4,
                              parts={n: hashlib.sha256(b).hexdigest() for n, b in files.items()})
        elif path == "/v1/jobs":
            result = dict(id="job", status="uploading", upload="/v1/jobs/job/input")
        elif path.endswith("/input"):
            encoded = b"".join(req.data)
            assert req.get_header("X-countin-sha256") == hashlib.sha256(encoded).hexdigest()
            files.update(dict.fromkeys(["guitar", "vocals", "bass", "piano", "drums"], encoded))
            result = dict(ok=True)
        elif path.endswith("/start"):
            assert json.loads(req.data)["shared_id"] == cloud.audio_identity(source, files["bass"])[0]
            result = dict(status="shared_wait")
        else:
            return response(files[path.split("/")[-1]], "audio/flac")
        return response(json.dumps(result).encode(), "application/json")

    monkeypatch.setattr(cloud, "_open", transport)
    monkeypatch.setattr(cloud, "POLL_S", 0)
    cache = {}
    stems, quality = cloud.separate_song(song, source, source, pcm, 44100, 4,
                                         lambda *_: None, lambda: False, cache, token="test")
    assert requests["/v1/jobs"] == requests["/v1/jobs/job/start"] == requests["/v1/jobs/job/input"] == 1
    assert requests["/v1/shared"] == 4 and quality == 4 and not cache
    np.testing.assert_allclose(stems["guitar"], pcm, atol=6e-5)
