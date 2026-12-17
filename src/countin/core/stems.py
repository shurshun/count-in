"""Part attenuation with BS-RoFormer SW, a six-stem model (bass, drums, other, vocals, guitar, piano).

One pass gives a guitar stem that keeps screamed vocals out better than Demucs htdemucs_6s did.
"""

import logging
import platform
import threading
import time
from functools import lru_cache

import numpy as np
import soxr

from . import assets

MODEL = "BS-Roformer-SW"
MODEL_SR = 44100

log = logging.getLogger(__name__)
last = None  # (seconds, backend name) of the latest separation, shown to the user and kept in the log

# Two overlapping windows per chunk: 4x faster than eight, the stems differ by about -35 dB.
OVERLAP = 2


def _device():
    import torch

    # torch's MPS kernels call macOS 15 APIs; on macOS 14 an Objective-C exception kills the process
    if torch.backends.mps.is_available() and int(platform.mac_ver()[0].split(".")[0]) >= 15:
        return "mps"
    return "cuda" if torch.cuda.is_available() else "cpu"


_load_lock = threading.Lock()


def _model():
    """The loaded model; the warm-up thread and a job may ask at once, the lock makes it load once."""
    with _load_lock:
        return _load()


@lru_cache(maxsize=1)
def _load():
    """(model, stem names, chunk length in samples)."""
    import torch
    import yaml

    from .roformer.bs_roformer import BSRoformer

    folder = assets.path("separator")
    cfg = yaml.load((folder / f"{MODEL}.yaml").read_text(encoding="utf-8"), Loader=yaml.FullLoader)
    model = BSRoformer(**cfg["model"])
    state = torch.load(folder / f"{MODEL}.ckpt", map_location="cpu", weights_only=True)
    model.load_state_dict(state.get("state_dict", state))
    model.eval()
    chunk = cfg["model"]["stft_hop_length"] * (cfg["inference"]["dim_t"] - 1)
    return model, cfg["training"]["instruments"], chunk


def _chunk_starts(n: int, chunk: int, step: int) -> list[int]:
    """Chunk offsets covering n samples; the last chunk ends at n."""
    starts = list(range(0, max(n - chunk, 0), step))
    return starts + [max(n - chunk, 0)]


def separate(pcm: np.ndarray, sr: int, progress=None, only: tuple[str, ...] | None = None, *,
             destination: np.ndarray | None = None) -> dict[str, np.ndarray]:
    """Stems (all, or the ones named in only), sample-aligned with pcm and of its shape.

    progress(done, total) gets called per chunk.
    """
    import torch

    global last
    began = time.monotonic()
    if pcm.shape[1] > 2:
        raise ValueError(f"guitar attenuation supports mono and stereo, not {pcm.shape[1]} channels")
    model, names, chunk = _model()
    x = pcm if pcm.shape[1] == 2 else np.repeat(pcm, 2, axis=1)
    if sr != MODEL_SR:
        x = soxr.resample(x, sr, MODEL_SR)

    mix = torch.from_numpy(np.ascontiguousarray(x.T, dtype=np.float32))
    n = mix.shape[1]
    window = torch.from_numpy(np.hamming(chunk).astype(np.float32))
    keep = [i for i, name in enumerate(names) if only is None or name in only]
    direct = destination is not None and sr == MODEL_SR and pcm.shape[1] == 2
    if destination is not None:
        if only is None or destination.shape != (len(only), *pcm.shape) or destination.dtype != np.float32:
            raise ValueError("Unexpected stem buffer")
        keep = [names.index(name) for name in only]
    if direct:
        out = torch.from_numpy(destination).transpose(1, 2)
        out.zero_()
    else:
        out = torch.zeros(len(keep), 2, n)
    weight = torch.zeros(n)
    starts = _chunk_starts(n, chunk, int(chunk / OVERLAP))

    from . import accel

    ml = accel.load()
    device = _device()

    # Half precision on Apple GPUs: about 20% faster per chunk, stems within -67 dB of full precision.
    dtype = torch.float16 if device == "mps" else torch.float32
    if ml is None:
        model.to(device, dtype)
    with torch.no_grad():
        for i, s in enumerate(starts):
            part = mix[None, :, s : s + chunk]
            y = None
            if ml is not None:
                short = chunk - part.shape[-1]  # the compiled core takes whole chunks only
                try:
                    y = accel.run(ml, model, torch.nn.functional.pad(part, (0, short)))[..., : part.shape[-1]]
                except Exception:
                    # A GPU that fails mid-song (out of memory, driver reset) hands the rest to torch
                    log.exception("%s failed, carrying on with torch", ml.name)
                    ml = None
                    model.to(device, dtype)
            if y is None:
                try:
                    y = model(part.to(device, dtype))[0].float().cpu()
                except NotImplementedError:
                    device, dtype = "cpu", torch.float32  # an op MPS lacks on this macOS
                    model.to(device, dtype)
                    y = model(part)[0]
            w = window[: y.shape[-1]]
            out[..., s : s + y.shape[-1]] += y[keep] * w
            weight[s : s + y.shape[-1]] += w
            if progress:
                progress(i + 1, len(starts))
    out /= weight.clamp(min=1e-10)
    name = ml.name if ml is not None else f"torch {device}" + (" fp16" if dtype == torch.float16 else "")
    last = (time.monotonic() - began, name)
    log.info("separated %.1f s of audio in %.1f s with %s", n / MODEL_SR, last[0], name)

    if direct:
        return dict(zip(only, destination))
    stems = {}
    for index, (name, y) in enumerate(zip([names[i] for i in keep], out.numpy())):
        y = y.T
        if sr != MODEL_SR:
            y = soxr.resample(y, MODEL_SR, sr)
        y = y[: len(pcm)]
        if len(y) < len(pcm):
            y = np.pad(y, ((0, len(pcm) - len(y)), (0, 0)))
        samples = y if pcm.shape[1] == 2 else y.mean(axis=1, keepdims=True)
        if destination is not None:
            destination[index] = samples
            samples = destination[index]
        stems[name] = np.ascontiguousarray(samples, dtype=np.float32)
    return stems


def balanced(gain, pan, channels):
    """Stereo balance, centre is unity. Keep mono and multichannel files intact."""
    if not pan or channels != 2:
        return gain
    return np.array((gain * (1 - max(0, pan) / 100), gain * (1 + min(0, pan) / 100)), np.float32)


def attenuate(pcm: np.ndarray, stems: dict[str, np.ndarray], levels: dict[str, float], pans=None) -> np.ndarray:
    """Original minus the removed share of each stem in levels (name -> dB, -inf removes it).

    Subtracting from the original keeps the other instruments as they were, instead of re-summing stems with their artifacts.
    """
    out = pcm.astype(np.float32, copy=True)
    pans = pans or {}
    for name in dict.fromkeys((*levels, *pans)):
        db = levels.get(name, 0.)
        keep = 0.0 if db == float("-inf") else 10 ** (db / 20)
        keep = balanced(keep, pans.get(name), out.shape[1])
        out -= (1 - keep) * stems[name]
    return out
