"""RunPod serverless handler: separate one song into parts.

Input: {"input_url": signed GET of a FLAC, "outputs": {stem: signed PUT}, "stems": [names], "overlap": windows per chunk}.
Output: {"seconds": separation time, "device": "cuda" or "cpu"}. Progress goes out as {"progress": {"done", "total"}}.
The parts go up as 16-bit FLAC clipped to full scale, the same as the app's own stem cache.
"""

import io
import http.client
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import soundfile as sf
import torch

from countin.core import stems


# Cloudflare's bot check answers Python's default User-Agent with 403.
UA = {"User-Agent": "Count-In-Worker"}


def transfer(req: urllib.request.Request) -> bytes:
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=45) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            e.close()
            if attempt == 3 or e.code not in (408, 429, 500, 502, 503, 504, 520, 522, 524):
                raise
        except (OSError, http.client.HTTPException):
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)


def fetch(url: str) -> bytes:
    return transfer(urllib.request.Request(url, headers=UA))


def put(url: str, data: bytes) -> None:
    req = urllib.request.Request(url, data=data, method="PUT", headers={"content-type": "audio/flac", **UA})
    transfer(req)


def _upload_stem(url: str, pcm: np.ndarray, sr: int) -> None:
    buf = io.BytesIO()
    sf.write(buf, np.clip(pcm, -1.0, 1.0), sr, format="FLAC", subtype="PCM_16")
    put(url, buf.getvalue())


def run(job_input: dict, progress=lambda done, total: None) -> dict:
    started = time.monotonic()
    pcm, sr = sf.read(io.BytesIO(fetch(job_input["input_url"])), dtype="float32", always_2d=True)
    input_ready = time.monotonic()
    overlap = int(job_input.get("overlap", stems.OVERLAP))
    parts = stems.separate(pcm, sr, progress, only=tuple(job_input["stems"]), overlap=overlap)
    separated = time.monotonic()
    outputs = job_input.get("outputs", {})
    if outputs:
        with ThreadPoolExecutor(max_workers=3) as pool:
            uploads = [pool.submit(_upload_stem, outputs[name], x, sr) for name, x in parts.items() if name in outputs]
            for upload in uploads:
                upload.result()
    timing = {"input_s": round(input_ready - started, 2), "separation_s": round(separated - input_ready, 2),
              "output_s": round(time.monotonic() - separated, 2)}
    device = stems._device()
    gpu = torch.cuda.get_device_name() if device == "cuda" else None
    print(f"separated {len(pcm) / sr:.0f} s of audio on {gpu or device}, overlap {overlap}: {timing}", flush=True)
    return {"seconds": round(separated - input_ready, 1), "device": device, "gpu": gpu,
            "overlap": overlap, "timing": timing}


def handler(job: dict) -> dict:
    import runpod

    last = -float("inf")

    def progress(done, total):
        nonlocal last
        now = time.monotonic()
        if done == total or now - last >= 1:
            runpod.serverless.progress_update(job, {"progress": {"done": done, "total": total}})
            last = now

    return run(job["input"], progress)


if __name__ == "__main__":
    import runpod

    torch.set_float32_matmul_precision("highest")
    stems._model()  # load the weights before the first job, while the worker starts
    runpod.serverless.start({"handler": handler})
