"""Resource and spawn regressions that also run without Windows hardware."""

import builtins
import multiprocessing
import queue
import runpy
import sys
from pathlib import Path

import numpy as np
import pytest

from countin.core import analyze, io, worker


def test_frozen_app_dispatches_spawn_before_importing_gui(monkeypatch):
    imported = []
    real_import = builtins.__import__

    def record_import(name, *args, **kwargs):
        imported.append(name)
        return real_import(name, *args, **kwargs)

    def spawn_dispatch():
        raise SystemExit("spawn dispatched")

    monkeypatch.setattr(builtins, "__import__", record_import)
    monkeypatch.setattr(multiprocessing, "freeze_support", spawn_dispatch)
    entry = Path(__file__).resolve().parents[1] / "packaging/countin_app.py"
    with pytest.raises(SystemExit, match="spawn dispatched"):
        runpy.run_path(str(entry), run_name="__main__")
    assert "countin.gui" not in imported


def test_snap_onset_reads_only_the_attack_window():
    class WindowOnly(np.ndarray):
        def mean(self, *args, **kwargs):
            assert len(self) <= 48000 * .06
            return super().mean(*args, **kwargs)

    pcm = np.zeros((48000 * 60, 2), np.float32).view(WindowOnly)
    pcm[24000:24100] = .8
    assert analyze.snap_onset(pcm, 48000, .505) == pytest.approx(.5)
    assert analyze.snap_onset(pcm, 48000, -1.) is None
    assert analyze.snap_onset(pcm, 48000, 61.) is None


def test_key_detection_batches_fft_without_changing_the_result(monkeypatch):
    import soxr

    sr = 22050
    t = np.arange(sr * 30) / sr
    pcm = sum(.2 * np.sin(2 * np.pi * f * t) for f in (220, 261.6, 329.6))
    pcm = np.column_stack([pcm, pcm]).astype(np.float32)
    x = soxr.resample(pcm.mean(axis=1), sr, 11025).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(x, 8192)[::4096]
    power = np.abs(np.fft.rfft(frames * np.hanning(8192).astype(np.float32), axis=1)) ** 2
    f = np.fft.rfftfreq(8192, 1 / 11025)
    band = (f >= 55) & (f <= 2000)
    pc = np.round(12 * np.log2(f[band] / 440) + 69).astype(int) % 12
    chroma = np.column_stack([power[:, band][:, pc == k].sum(axis=1) for k in range(12)])
    chroma /= chroma.sum(axis=1, keepdims=True) + 1e-12
    profile = chroma.mean(axis=0)
    scores = sorted([(np.corrcoef(profile, np.roll(p, tonic))[0, 1], tonic, minor)
                     for minor, p in ((False, analyze.MAJOR), (True, analyze.MINOR))
                     for tonic in range(12)], reverse=True)
    expected = scores[0][1], scores[0][2], np.clip((scores[0][0] - scores[1][0]) * 5 + scores[0][0] * .5, 0, 1)
    sizes = []
    fft = np.fft.rfft

    def bounded_fft(frames, *args, **kwargs):
        sizes.append(len(frames))
        return fft(frames, *args, **kwargs)

    from countin.core import tone
    monkeypatch.setattr(tone, "native", None)
    monkeypatch.setattr(np.fft, "rfft", bounded_fft)
    actual = analyze.detect_key(pcm, sr)
    assert actual[:2] == expected[:2]
    assert actual[2] == pytest.approx(expected[2], abs=1e-12)
    assert len(sizes) > 1 and max(sizes) <= 64


def test_encoder_passes_the_existing_pcm_buffer(monkeypatch, tmp_path):
    pcm = np.arange(128, dtype=np.float32).reshape(-1, 2)
    seen = []
    monkeypatch.setattr(io, "tool", lambda name: name)
    monkeypatch.setattr(io, "_run", lambda args, stdin: seen.append(stdin))
    io.encode(pcm, io.AudioInfo(8000, 2), tmp_path / "song.wav")
    assert len(seen) == 1 and isinstance(seen[0], memoryview)
    assert np.shares_memory(np.frombuffer(seen[0], np.float32), pcm)


def test_subprocess_accepts_pcm_memoryview():
    pcm = np.arange(128, dtype=np.float32)
    out = io._run([sys.executable, "-B", "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
                  stdin=memoryview(pcm).cast("B"))
    assert out == pcm.tobytes()


def test_failed_output_shared_memory_allocation_frees_input(monkeypatch):
    allocated = []
    real_shared_memory = worker.shared_memory.SharedMemory

    def allocate(**kwargs):
        if allocated:
            raise OSError("insufficient memory")
        shm = real_shared_memory(**kwargs)
        allocated.append(shm.name)
        return shm

    separator = worker.Separator()
    separator.requests = queue.Queue()
    monkeypatch.setattr(separator, "_ensure", lambda: None)
    monkeypatch.setattr(worker.shared_memory, "SharedMemory", allocate)
    with pytest.raises(OSError, match="insufficient memory"):
        separator.separate(np.zeros((8, 2), np.float32), 8000, only=("guitar",))
    assert not separator.waiting
    with pytest.raises(FileNotFoundError):
        real_shared_memory(name=allocated[0])
