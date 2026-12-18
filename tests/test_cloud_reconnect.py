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
    sid = stemcache.key(source)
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
