"""Import approved local stems into private R2. Pass source paths on stdin, one per line.
Run from backend with the Count-In environment. Defaults to local validation only.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import soundfile as sf

from countin.core import cloud, io, stemcache, stems

NAMES = ("guitar", "vocals", "bass", "drums", "piano")
PREFIX = "shared/v1/"
INDEX = PREFIX + "catalog.json"


def inspect(source):
    _, keys = stemcache.source_keys(source, lambda: None)
    assert stems.OVERLAP == 2
    key = keys[2]
    pcm, info = io.decode(source, stereo_mix=True)
    digests, objects = {}, {}
    for name in NAMES:
        path = stemcache.folder() / keys[None] / (name + ".flac")
        with sf.SoundFile(path) as audio:
            if not (audio.format == "FLAC" and audio.subtype == "PCM_16" and
                    audio.samplerate == info.sr and audio.channels == pcm.shape[1] and
                    audio.frames == len(pcm) == sum(len(x) for x in audio.blocks(65536, dtype="int16"))):
                raise ValueError("Invalid local stem")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        digests[name] = digest
        objects[digest] = path
    peak = max(float(pcm.max()), -float(pcm.min()))
    flac = cloud._flac(pcm * (1. / peak) if peak > 1 else pcm, info.sr)
    entry = dict(verifier=cloud.shared_verifier(source), sr=info.sr, frames=len(pcm), channels=pcm.shape[1],
                 input=hashlib.sha256(flac).hexdigest(), parts=digests,
                 higher={str(n): keys[n] for n in (4, 8)})
    if key != stemcache.key(source, 2):
        raise ValueError("Source changed during validation")
    return key, entry, objects


def storage():
    def wr(*args):
        return json.loads(subprocess.check_output(["wrangler", *args, "--json"], stderr=subprocess.DEVNULL))
    accounts = wr("whoami")["accounts"]
    if len(accounts) != 1:
        raise RuntimeError("Choose a single Cloudflare account")
    root = "https://api.cloudflare.com/client/v4/accounts/" + accounts[0]["id"] + "/r2/buckets/count-in-audio/objects/"
    auth = "Bearer " + wr("auth", "token")["token"]

    def request(method, path, data=None, headers=None):
        if not path.startswith(PREFIX):
            raise ValueError("Invalid object path")
        req = urllib.request.Request(root + path, data=data, method=method,
                                     headers={"Authorization": auth, **(headers or {})})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=180) as response:
                    return response.read(), response.headers
            except urllib.error.HTTPError as exc:
                if exc.code < 500 and exc.code != 429:
                    raise
            except (TimeoutError, urllib.error.URLError):
                pass
            time.sleep(2 ** attempt)
        raise RuntimeError("Object transfer failed")
    return request


def publish(entries, objects):
    request = storage()
    def read_index():
        try:
            return json.loads(request("GET", INDEX)[0])
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            return {}
    current = read_index()
    if any(k in current and current[k] != v for k, v in entries.items()):
        raise RuntimeError("Refusing to replace a published stem set")

    def send(item):
        digest, path = item
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("Local cache changed before upload")
        target = PREFIX + "objects/" + digest
        result, _ = request("PUT", target, body, {"Content-Type": "audio/flac"})
        if not json.loads(result)["success"]:
            raise RuntimeError("Upload failed")
        if hashlib.sha256(request("GET", target)[0]).hexdigest() != digest:
            raise RuntimeError("Cloud checksum mismatch")

    with ThreadPoolExecutor(max_workers=4) as pool:
        for i, _ in enumerate(pool.map(send, objects.items()), 1):
            if i % 10 == 0:
                print("Verified objects", i, flush=True)
    if read_index() != current:
        raise RuntimeError("Catalog changed, retry")
    merged = current | entries
    request("PUT", INDEX, json.dumps(merged).encode(), {"Content-Type": "application/json"})
    if read_index() != merged:
        raise RuntimeError("Catalog verification failed")
    print("Published sets", len(entries))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--expect", required=True, type=int)
    args = parser.parse_args()
    entries, objects = {}, {}
    for line in sys.stdin:
        source = Path(line.rstrip("\n"))
        if stemcache.key(source, 2) in entries:
            continue
        key, entry, files = inspect(source)
        entries[key] = entry
        objects.update(files)
    if len(entries) != args.expect or not entries:
        raise RuntimeError("Unexpected size of approved batch")
    print("Validated", len(entries), "sets,", len(objects), "objects,", sum(f.stat().st_size for f in objects.values()), "bytes", flush=True)
    if args.publish:
        publish(entries, objects)
