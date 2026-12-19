"""Separation on the Count-In backend (api.count-in.app), for users with a key the author issued.

The key lives in the system store (Keychain, Windows Credential Manager). The song goes up as 16-bit FLAC; the
backend runs it on a RunPod GPU or returns the parts it kept from an earlier run of the same file, which costs
nothing from the monthly limit. Parts come back as 16-bit FLAC, the same as the local stem cache.
"""

import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from uuid import uuid4

import numpy as np

from . import assets
from .. import update

# A stored Dev key or an override of the update feed must never enable cloud in Stable.
AVAILABLE = ".dev" in update.current_version()

API = os.environ.get("COUNTIN_API", "https://api.count-in.app")

SERVICE = "Count-In"
ACCOUNT = "api-key"
PROXY_ACCOUNT = "socks5-proxy"
POLL_S = 2.0
OVERLAPS = (2, 4, 8)  # windows per chunk the backend accepts; more is slower and a little cleaner
BLOCK = 256 * 1024
STEPS = 1000  # progress resolution while files move
_request_ids: dict[tuple, str] = {}
_request_lock = threading.Lock()


class CloudError(Exception):
    """The backend refused or failed; the message is for the user."""


class _TemporaryCloudError(CloudError):
    """A request can be retried without changing the separation job."""


class Cancelled(Exception):
    pass


_key_lock = threading.Lock()
_key_loaded = False
_cached_key = None


def known_key():
    """Non-blocking UI snapshot. Only workers enter the system credential store."""
    return _cached_key if AVAILABLE else None


def key_pending():
    return AVAILABLE and not _key_loaded


def key() -> str | None:
    if not AVAILABLE:
        return None
    global _key_loaded, _cached_key
    with _key_lock:
        if not _key_loaded:
            try:
                import keyring

                _cached_key = keyring.get_password(SERVICE, ACCOUNT)
            except Exception:
                return None
            _key_loaded = True
        return _cached_key


def set_key(value: str | None) -> None:
    if not AVAILABLE:
        raise CloudError("Cloud access requires Count-In Dev")
    global _key_loaded, _cached_key
    import keyring

    with _key_lock:
        if value:
            keyring.set_password(SERVICE, ACCOUNT, value)
        else:
            try:
                keyring.delete_password(SERVICE, ACCOUNT)
            except keyring.errors.PasswordDeleteError:
                pass
        _cached_key, _key_loaded = value, True


def proxy_url() -> str:
    import keyring

    try:
        return keyring.get_password(SERVICE, PROXY_ACCOUNT) or ""
    except keyring.errors.NoKeyringError:
        return ""
    except Exception:
        raise OSError("Could not read the proxy from system credential storage") from None


def _parse_proxy(value: str) -> urllib.parse.SplitResult:
    try:
        proxy = urllib.parse.urlsplit(value)
        if (proxy.scheme != "socks5" or not proxy.hostname or proxy.port == 0
                or proxy.path or proxy.query or proxy.fragment
                or any(char.isspace() for char in value)):
            raise ValueError
        if proxy.username is not None:
            for field in (proxy.username, proxy.password):
                if not field or len(urllib.parse.unquote(field).encode()) > 255:
                    raise ValueError
        return proxy
    except ValueError:
        raise ValueError("Invalid SOCKS5 proxy URL") from None


def set_proxy_url(value: str) -> None:
    import keyring

    if value:
        _parse_proxy(value)
        keyring.set_password(SERVICE, PROXY_ACCOUNT, value)
    elif proxy_url():
        keyring.delete_password(SERVICE, PROXY_ACCOUNT)


def proxy_link(value: str) -> tuple[str, str]:
    """Return the SOCKS5 authority and username from a dev setup link."""
    try:
        link = urllib.parse.urlsplit(value)
        if (link.scheme != "countin-dev" or link.netloc != "proxy"
                or link.path not in ("", "/") or link.fragment):
            raise ValueError
        pairs = urllib.parse.parse_qsl(link.query, strict_parsing=True, max_num_fields=3, errors="strict")
        fields = dict(pairs)
        if len(pairs) != 3 or fields.keys() != {"host", "port", "user"}:
            raise ValueError
        host, port, user = fields["host"], fields["port"], fields["user"]
        if ":" in host:
            if "%" in host:
                raise ValueError
            host = f"[{ipaddress.IPv6Address(host.removeprefix('[').removesuffix(']'))}]"
        elif not re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", host):
            raise ValueError
        if (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535
                or not user.isprintable() or len(user.encode()) > 255):
            raise ValueError
        return f"{host}:{int(port)}", user
    except ValueError:
        raise ValueError("Invalid proxy setup link") from None


def _tls() -> ssl.SSLContext | None:
    if API.startswith("http://"):
        return None
    import truststore

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def _socks_connect(proxy: urllib.parse.SplitResult, host: str, port: int, timeout: float) -> socket.socket:
    """Open a TCP stream through SOCKS5 (RFC 1928 and RFC 1929)."""
    sock = socket.create_connection((proxy.hostname, proxy.port or 1080), timeout)

    def read(n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise OSError("SOCKS proxy closed the connection")
            data += chunk
        return data

    try:
        user = urllib.parse.unquote(proxy.username or "").encode()
        password = urllib.parse.unquote(proxy.password or "").encode()
        sock.sendall(b"\x05\x01\x02" if user else b"\x05\x01\x00")
        method = read(2)[1]
        if method == 2 and user:
            sock.sendall(bytes([1, len(user)]) + user + bytes([len(password)]) + password)
            if read(2)[1] != 0:
                raise CloudError("SOCKS proxy refused the password")
        elif method != 0 or user:
            raise CloudError("SOCKS proxy wants another login method")
        name = host.encode()
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
        reply = read(4)
        if reply[1] != 0:
            raise OSError(f"SOCKS proxy could not connect, code {reply[1]}")
        read({1: 4, 4: 16}.get(reply[3]) or read(1)[0])
        read(2)
        return sock
    except BaseException:
        sock.close()
        raise


class _SocksConnection(http.client.HTTPSConnection):
    def __init__(self, host, *, proxy, **kwargs):
        super().__init__(host, **kwargs)
        self.proxy = proxy

    def connect(self):
        sock = _socks_connect(self.proxy, self.host, self.port or 443, self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class _SocksHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy, *, context):
        super().__init__(context=context)
        self.proxy = proxy

    def https_open(self, req):
        return self.do_open(_SocksConnection, req, proxy=self.proxy, context=self._context)


def _open(req: urllib.request.Request, timeout: float):
    if not AVAILABLE and not (req.full_url == API + "/v1/report" and req.method == "POST"):
        raise CloudError("Cloud access requires Count-In Dev")
    value = proxy_url() if AVAILABLE and req.type == "https" else ""
    if not value:
        return urllib.request.urlopen(req, timeout=timeout, context=_tls())
    try:
        proxy = _parse_proxy(value)
    except ValueError as exc:
        raise CloudError(str(exc)) from None
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _SocksHandler(proxy, context=_tls())
    ).open(req, timeout=timeout)


class _Upload(io.BytesIO):
    """A request body that reports how much of it has gone out."""

    def __init__(self, data: bytes, progress):
        super().__init__(data)
        self.size, self.progress = len(data), progress

    def read(self, n=-1):
        chunk = super().read(BLOCK if n is None or n < 0 else min(n, BLOCK))
        self.progress(self.tell(), self.size)
        return chunk


def _call(method: str, path: str, token: str, body: bytes | dict | None = None, timeout: float = 30, progress=None, *, sink=None, source_id=None):
    """JSON for API routes, bytes for files. progress(done, total) follows the bytes of a file going up or down."""
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "Count-In"}
    data = None
    if isinstance(body, dict):
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    elif body is not None:
        data, headers["Content-Type"] = body, "audio/flac"
        headers["Content-Length"] = str(len(body))
        if source_id:
            headers["X-Countin-Source"] = source_id
            headers["X-Countin-SHA256"] = hashlib.sha256(body).hexdigest()
        if progress:
            data = _Upload(body, progress)
    req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with _open(req, timeout) as r:
            if r.headers.get_content_type() == "application/json":
                return json.loads(r.read())
            size = int(r.headers.get("Content-Length") or 0)
            dest = sink if sink is not None else io.BytesIO()
            if sink is not None:
                dest.seek(0)
                dest.truncate()
            while chunk := r.read(BLOCK):
                dest.write(chunk)
                if progress:
                    progress(dest.tell(), size)
            if size and dest.tell() != size:
                raise _TemporaryCloudError("incomplete response from the server")
            return dest.tell() if sink is not None else dest.getvalue()
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read())
            msg = payload.get("error") or payload.get("detail", "")
        except Exception:
            msg = ""
        error = _TemporaryCloudError if e.code in (408, 500, 502, 503, 504) or 520 <= e.code <= 527 else CloudError
        raise error(f"{e.code} {msg}".strip()) from None
    except (OSError, http.client.HTTPException) as e:
        reason = e.reason if isinstance(e, urllib.error.URLError) else e
        error = CloudError if isinstance(reason, ssl.SSLCertVerificationError) else _TemporaryCloudError
        raise error(f"no connection to {API}: {e}") from None


def me(token: str | None = None) -> dict:
    """{"name", "used", "limit", "max_seconds", "music_search"} for the key; CloudError when it is invalid or revoked."""
    token = token or key()
    if not token:
        raise CloudError("no key")
    return _call("GET", "/v1/me", token)


def report(payload: dict) -> dict:
    """Sends a bug report; it needs no key, the server limits how many one address may send."""
    return _call("POST", "/v1/report", "", payload)


def shared_verifier(source, cancelled=lambda: False):
    """Separate from the public lookup key. Never transmitted by listeners."""
    digest = hashlib.sha256(b"count-in:shared:v1\0")
    with source.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            if cancelled():
                raise Cancelled
            digest.update(chunk)
    return digest.hexdigest()


def shared_request(token, verifier, source_id, quality, part="lookup"):
    stamp = int(time.time())
    account = hashlib.sha256(token.encode()).hexdigest()
    msg = f"{account}/{source_id}/{quality}/{stamp}/{part}".encode()
    return {"id": source_id, "quality": quality, "time": stamp, "model_revision": assets.SEPARATOR_REVISION,
            "proof": hmac.digest(verifier.encode(), msg, "sha256").hex()}


def shared_parts(source, source_id, quality, sr, shape, report, cancelled, cache_flac, *, token=None):
    """A cache-only lookup. It never posts a job, sends audio or consumes credits."""
    token = token or key()
    if not token:
        raise CloudError("no key")
    return _shared_download(token, shared_verifier(source, cancelled), source_id, quality,
                            sr, shape, report, cancelled, cache_flac)


def _shared_lookup(token, proof_key, source_id, quality, sr, shape, report, cancelled, *, wait=True):
    from ..i18n import _

    try:
        while True:
            if cancelled():
                raise Cancelled
            payload = shared_request(token, proof_key, source_id, quality)
            info = _call("POST", "/v1/shared", token, payload)
            if not info.get("pending"):
                break
            if not wait:
                return info
            report(_("В очереди на облачный GPU"), 0, 0)
            _wait(POLL_S, cancelled)
    except CloudError as exc:
        if str(exc).split(" ", 1)[0] == "404":  # server predating the shared catalog
            return None
        raise
    if not info.get("hit"):
        return None
    chosen = info.get("quality")
    files = info.get("parts", {})
    if (chosen not in OVERLAPS or quality not in (0, chosen)
            or not isinstance(files, dict)
            or set(files) != {"guitar", "vocals", "bass", "piano", "drums"}
            or (len(source_id) == 32 and ((info.get("frames"), info.get("channels")) != shape
                                         or info.get("sr") != sr))):
        raise CloudError("unexpected shared stem metadata")
    return info


def _shared_download(token, proof_key, source_id, quality, sr, shape, report, cancelled, cache_flac):
    info = _shared_lookup(token, proof_key, source_id, quality, sr, shape, report, cancelled)
    if info:
        return _shared_fetch(token, proof_key, source_id, sr, shape, report, cancelled, cache_flac, info)


def library_parts(token, source, source_id, quality, pcm, sr, report, cancelled, *, download):
    """Probe both catalogs without uploading audio, waiting on a GPU or creating a job."""
    verifier = shared_verifier(source, cancelled)
    info = _shared_lookup(token, verifier, source_id, quality, sr, pcm.shape, report, cancelled, wait=False)
    gain = 1.0
    if not info:
        if cancelled():
            raise Cancelled
        _, gain, source_id, verifier = _prepare_audio(source_id, pcm, sr)
        info = _shared_lookup(token, verifier, source_id, quality, sr, pcm.shape, report, cancelled, wait=False)
    elif info.get("quality") != 2:
        gain = _upload_gain(pcm)
    if not info:
        return "missing", None
    if info.get("pending"):
        return "pending", None
    if not download:
        return "cloud", None
    flacs = {}
    found = _shared_fetch(token, verifier, source_id, sr, pcm.shape, report, cancelled, flacs, info)
    parts, chosen = _restore_gain(found, gain, flacs)
    return "cloud", (parts, chosen, flacs)


def _shared_fetch(token, proof_key, source_id, sr, shape, report, cancelled, cache_flac, info):
    import soundfile as sf
    from ..i18n import _

    chosen, files = info["quality"], info["parts"]

    def fetch(name):
        if cancelled():
            raise Cancelled
        body = shared_request(token, proof_key, source_id, chosen, name)
        def check(*_):
            if cancelled():
                raise Cancelled
        data = _call("POST", "/v1/shared/" + name, token, body, progress=check)
        if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != files[name]:
            raise CloudError("shared stem checksum mismatch")
        with sf.SoundFile(io.BytesIO(data)) as audio:
            if (audio.format != "FLAC" or audio.subtype != "PCM_16" or audio.samplerate != sr
                    or (audio.frames, audio.channels) != shape):
                raise CloudError("invalid shared audio")
            pcm = audio.read(dtype="float32", always_2d=True)
            if pcm.shape != shape:
                raise CloudError("truncated shared audio")
        return name, pcm, data

    title = _("Дорожки этой песни уже есть на сервере") + f" · {chosen}×"
    report(title, 0, len(files))
    parts, compressed = {}, {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for future in as_completed([pool.submit(fetch, name) for name in files]):
            name, parts_out, data = future.result()
            parts[name], compressed[name] = parts_out, data
            report(title, len(parts), len(files))
    if cache_flac is not None:
        cache_flac.update(compressed)
    return parts, chosen


def audio_identity(source_id, flac):
    """Bind the source/model hash to the exact normalized audio sent to the GPU."""
    digest = hashlib.sha256(flac).hexdigest()
    verifier = hashlib.sha256(f"count-in:audio:v2/{source_id}/{digest}".encode()).hexdigest()
    return hashlib.sha256(verifier.encode()).hexdigest(), verifier


# Only keep digests and gain, never the key, source audio or encoded file.
_identities = OrderedDict()
_identity_lock = threading.Lock()


def _prepare_audio(source_id, pcm, sr):
    key = (source_id, sr, pcm.shape, pcm.dtype.str, hashlib.sha256(np.ascontiguousarray(pcm)).digest())
    with _identity_lock:
        if key in _identities:
            _identities.move_to_end(key)
            return (None, *_identities[key])
    gain = _upload_gain(pcm)
    flac = _flac(pcm * gain if gain != 1.0 else pcm, sr)
    identity = (gain, *audio_identity(source_id, flac))
    with _identity_lock:
        _identities[key] = identity
        if len(_identities) > 128:
            _identities.popitem(last=False)
    return (flac, *identity)


def _restore_gain(found, gain, cache_flac):
    parts, chosen = found
    if gain != 1.0:
        for part in parts.values():
            part /= gain
        if cache_flac is not None:
            cache_flac.clear()
    return parts, chosen


def separate_song(source, source_id, song_hash, pcm, sr, quality, report, cancelled, cache_flac,
                  *, track_title=None, local_work=None, token=None):
    """Check the original catalog, then GPU results. Only a miss can create a job."""
    from ..i18n import _

    token = token or key()
    if not token:
        raise CloudError("no key")
    found = shared_parts(source, source_id, quality, sr, pcm.shape, report, cancelled, cache_flac, token=token)
    if found and found[1] == 2:
        return found  # Original local seeds were separated without GPU normalization.
    with local_work(_("Подготовка песни к загрузке")) if local_work else nullcontext():
        if cancelled():
            raise Cancelled
        if found:
            gain = _upload_gain(pcm)
        else:
            flac, gain, identifier, verifier = _prepare_audio(source_id, pcm, sr)
    if not found:
        if cancelled():
            raise Cancelled
        found = _shared_download(token, verifier, identifier, quality, sr, pcm.shape,
                                 report, cancelled, cache_flac)
    if found:
        return _restore_gain(found, gain, cache_flac)
    overlap = quality or 8
    return separate(pcm, sr, song_hash, report, cancelled, overlap, track_title=track_title,
                    cache_flac=cache_flac, local_work=local_work, token=token,
                    prepared=(flac, gain, source_id, identifier, verifier)), overlap


def _upload_gain(pcm):
    peak = max(float(pcm.max()), -float(pcm.min())) if pcm.size else 0.0
    return 1.0 / peak if peak > 1.0 else 1.0


def _flac(x: np.ndarray, sr: int) -> bytes:
    import soundfile as sf

    buf = io.BytesIO()
    sf.write(buf, x, sr, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


def _wait(seconds, cancelled):
    until = time.monotonic() + seconds
    while True:
        if cancelled():
            raise Cancelled
        left = until - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, .2))


def _resume_path(scope):
    from . import stemcache

    token = hashlib.sha256(repr((API, scope)).encode()).hexdigest()
    return stemcache.folder().with_name("requests") / token


def _request_id(scope):
    if scope in _request_ids:
        return _request_ids[scope]
    path = _resume_path(scope)
    try:
        saved = path.read_text("ascii")
        if re.fullmatch("[0-9a-f]{32}", saved) and time.time() - path.stat().st_mtime < 86400:
            _request_ids[scope] = saved
            return saved
    except (OSError, UnicodeError):
        pass
    value = _request_ids[scope] = uuid4().hex
    try:
        path.parent.mkdir(exist_ok=True, parents=True)
        temp = path.with_suffix("." + value)
        temp.write_text(value, encoding="ascii")
        temp.replace(path)
    except OSError:
        pass  # A read-only cache still permits recovery within this session.
    return value


def separate(pcm: np.ndarray, sr: int, song_hash: str, report, cancelled, overlap: int = 8,
             *, track_title: str | None = None,
             cache_flac: dict[str, bytes] | None = None, local_work=None, token=None, prepared=None) -> dict[str, np.ndarray]:
    """Stems for the whole song, sample-aligned with pcm. report(text, done, total) shows progress;
    cancelled() stops waiting (the GPU job still finishes and stays in the cache)."""
    import soundfile as sf

    from ..i18n import _
    from ..update import current_version

    token = token or key()
    if not token:
        raise CloudError("no key")

    def progress(text, done, total):
        if cancelled():
            raise Cancelled
        report(text, done, total)

    def request(method, path, body=None, *, transfer=None, recover=None, stopped=cancelled):
        delay = 1
        while not stopped():
            try:
                return _call(method, path, token, body, progress=transfer,
                             source_id=prepared[2] if prepared and method == "PUT" else None)
            except _TemporaryCloudError:
                if stopped():
                    raise Cancelled
                progress(_("Жду восстановления соединения с сервером"), 0, 0)
                _wait(delay, stopped)
                delay = min(delay * 2, 15)
                if recover is not None:
                    current = recover()
                    if current is not None:
                        return current
        raise Cancelled

    local_work = local_work or (lambda _stage: nullcontext())
    # Recalculate on resumed jobs too, without allocating a whole-track absolute-value array.
    with local_work(_("Подготовка песни к загрузке")):
        gain = prepared[1] if prepared else _upload_gain(pcm)

    progress(_("Проверка песни на сервере"), 0, 0)
    scope = (hashlib.sha256(token.encode()).digest(), song_hash, overlap, len(pcm), sr)
    with _request_lock:
        request_id = _request_id(scope)
    payload = {"duration_s": len(pcm) / sr, "hash": song_hash, "overlap": overlap, "request_id": request_id}
    app_version = current_version()
    payload["model_revision"] = assets.SEPARATOR_REVISION
    if app_version != "0":
        payload["app_version"] = app_version
    if track_title:
        payload["track_title"] = track_title
    def forget_request():
        with _request_lock:
            if _request_ids.get(scope) == request_id:
                _request_ids.pop(scope, None)
                try:
                    _resume_path(scope).unlink(missing_ok=True)
                except OSError:
                    pass

    try:
        job = request("POST", "/v1/jobs", payload)
    except CloudError:
        forget_request()
        raise
    path = f"/v1/jobs/{job['id']}"
    if job["status"] == "uploading":
        if not job.get("input_uploaded"):
            def check_upload():
                current = request("GET", path)
                if current["status"] != "uploading" or current.get("input_uploaded"):
                    return current

            with local_work(_("Подготовка песни к загрузке")):
                progress(_("Подготовка песни к загрузке"), 0, 0)
                flac = prepared[0] if prepared else None
                if flac is None:
                    flac = _flac(pcm * gain if gain != 1.0 else pcm, sr)
            mb = len(flac) / 1e6
            request("PUT", job["upload"], flac, recover=check_upload,
                    transfer=lambda d, n: progress(_("Загрузка песни на сервер, {mb:.0f} МБ", mb=mb),
                                                   int(d * STEPS / n), STEPS))
        progress(_("Песня загружена, отправляю на обработку"), 0, 0)
        while True:
            job = request("POST", f"{path}/start", {"shared_id": prepared[3]} if prepared else None)
            if not prepared or job["status"] != "shared_wait":
                break
            found = _shared_download(token, prepared[4], prepared[3], overlap, sr, pcm.shape,
                                     report, cancelled, cache_flac)
            if found:
                forget_request()
                return _restore_gain(found, gain, cache_flac)[0]
            # If the other job failed, atomically compete again with the same upload.
            _wait(POLL_S, cancelled)
    elif job["status"] == "done":
        progress(_("Дорожки этой песни уже есть на сервере"), 0, 0)
    while job["status"] != "done":
        if job["status"] == "queued":
            progress(_("В очереди на облачный GPU"), 0, 0)
        elif job["status"] == "running":
            p = job.get("progress") or {}
            progress(_("Разделение в облаке"), p.get("done", 0), p.get("total", 0))
        else:
            forget_request()
            raise CloudError(job.get("error") or job["status"])
        _wait(POLL_S, cancelled)
        job = request("GET", path)
    links = job["stems"]
    stop_downloads = threading.Event()
    progress_lock = threading.Lock()
    fractions = dict.fromkeys(links, 0.0)

    def downloads_stopped():
        return stop_downloads.is_set() or cancelled()

    def download_progress(name, fraction):
        with progress_lock:
            if downloads_stopped():
                raise Cancelled
            # Keep progress monotonic when a partial transfer is retried.
            fractions[name] = max(fractions[name], fraction)
            progress(_("Скачивание дорожек"), int(sum(fractions.values()) * STEPS / len(links)), STEPS)

    def download(name, link):
        got = request("GET", link, stopped=downloads_stopped,
                      transfer=lambda d, n: download_progress(name, min(d / n, 1.0) if n else 0.0))
        with local_work(_("Подготовка скачанных дорожек")):
            if downloads_stopped():
                raise Cancelled
            with sf.SoundFile(io.BytesIO(got)) as audio:
                if audio.samplerate != sr or audio.channels != pcm.shape[1]:
                    raise CloudError("unexpected sample rate or channel count in cloud stem")
                can_copy = (gain == 1.0 and audio.format == "FLAC" and audio.subtype == "PCM_16"
                            and audio.frames == len(pcm))
                x = audio.read(len(pcm), dtype="float32", always_2d=True)
            if cache_flac is not None and can_copy and len(x) == len(pcm):
                cache_flac[name] = got
            if len(x) < len(pcm):
                x = np.pad(x, ((0, len(pcm) - len(x)), (0, 0)))
            if gain != 1.0:
                x /= gain
        download_progress(name, 1.0)
        return x

    with ThreadPoolExecutor(max_workers=3) as pool:
        # Put guitar in the first batch of requests alongside the other backing stems.
        order = sorted(links, key=lambda name: name != "guitar")
        futures = {pool.submit(download, name, links[name]): name for name in order}
        try:
            parts = {futures[f]: f.result() for f in as_completed(futures)}
        finally:
            stop_downloads.set()
    forget_request()
    return {name: parts[name] for name in links}
