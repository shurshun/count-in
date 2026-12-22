"""Audio transport telemetry and crash recovery outside the device callback."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import time
from uuid import uuid4

import numpy as np
import soundfile as sf

from . import audio_devices as audio
from .i18n import _

history = deque(maxlen=600)
events = deque(maxlen=64)
previous = None


def sample(seconds):
    global previous
    m = audio.monitor
    now = time.monotonic()
    counters = (m.drops, m.underruns)
    if previous is not None:
        delta = [max(0, x-y) for x, y in zip(counters, previous)]
        if any(delta):
            events.append((seconds, *delta))
    previous = counters
    if not history or now - history[-1][0] >= .09:
        history.append((now, m.cpu))


def graph(parent):
    from PySide6.QtWidgets import QWidget
    from PySide6.QtGui import QPainter, QColor

    class Load(QWidget):
        def paintEvent(self, _event):
            p = QPainter(self)
            w, h = self.width(), self.height()
            p.fillRect(self.rect(), self.palette().base())
            for i, (_, value) in enumerate(list(history)[-w:]):
                p.setPen(QColor("#ff6565" if value >= 1 else "#1daeff"))
                p.drawLine(i, h, i, h - min(h, max(1, round(value*h))))
    chart = Load(parent)
    chart.setFixedHeight(60)
    return chart


def retry(w, track, position, output, token, remaining=15):
    """Resume only on the same output and only if the user hasn't moved on."""
    from PySide6.QtCore import QTimer
    if token is not w._retry_token:
        return
    if w.current is not track or w.play_start is not None or w.want_play or w.job or not w.isVisible():
        return
    if audio.Route.load().output != output or (w.take_panel and w.take_panel.busy()):
        return
    if w.wave.play_t != position or not remaining:
        return
    try:
        devices = audio.devices(refresh=True)
        if any(d.outputs and d.key == output for d in devices):
            w._play_at(position, preroll=False)
            return
    except (RuntimeError, OSError, ValueError, audio.driver().PortAudioError):
        pass
    QTimer.singleShot(1500, w, lambda: retry(w, track, position, output, token, remaining-1))


class Journal:
    """One append-only float file per pass. A completed take supersedes its checkpoint."""
    def __init__(self, folder, speed, timeline):
        self.folder, self.speed, self.timeline = folder, speed, timeline
        self.token = f"{os.getpid()}-{uuid4().hex}"
        self.done = {}
        self.pool = ThreadPoolExecutor(1, "take-recovery")
        self.future = None
        self.failed = False
        self.last = 0.

    def checkpoint(self, cap):
        now = time.monotonic()
        if now-self.last < .5 or (self.future and not self.future.done()):
            return
        self.last = now
        if self.future and self.future.exception():
            if not self.failed:
                logging.getLogger("countin").warning("Recording checkpoint unavailable", exc_info=self.future.exception())
                self.failed = True
            return
        # The producer never modifies a published prefix.
        n = cap.recorded
        if n > cap.starts[0]:
            self.future = self.pool.submit(self.append, cap, n)

    def append(self, cap, n):
        from . import take_editor
        self.folder.mkdir(parents=True, exist_ok=True)
        if not hasattr(self, "lock"):
            from PySide6.QtCore import QLockFile
            self.lock = QLockFile(str(self.folder/f".recovery-{self.token}.lock"))
            self.lock.setStaleLockTime(0)
            if not self.lock.tryLock(0):
                raise OSError("Checkpoint lock busy")
        channels = 1 if cap.input.ndim == 1 else cap.input.shape[1]
        for index, first in enumerate(cap.starts):
            end = min(n - first, cap.lap)
            start = self.done.get(index, 0)
            if end <= start:
                continue
            path = self.folder/f".recovery-{self.token}-{index}.pcm"
            if not start:
                take_editor.save_notes(path, sr=cap.sr, channels=channels, wet=cap.wet_only,
                                       speed=self.speed, timeline=self.timeline)
            begin = first + start + (cap.delay or 0)
            block = cap.input[max(0, begin):max(0, begin+end-start)]
            with path.open("ab") as f:
                if begin < 0:
                    f.write(bytes(min(-begin, end-start)*channels*4))
                f.write(memoryview(np.ascontiguousarray(block, dtype="<f4")).cast("B"))
            self.done[index] = end

    def close(self):
        self.pool.shutdown(wait=True)
        for path in self.folder.glob(f".recovery-{self.token}-*"):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logging.getLogger("countin").warning("Unable to remove recording checkpoint")
        if hasattr(self, "lock"):
            self.lock.unlock()


def recover(group):
    from . import take_editor
    # Other instances may still be writing. Only reclaim a dead process's journal.
    for path in group.glob("*/.recovery-*.pcm"):
        try:
            _, pid, token, index = path.stem.split("-")
            if not (pid.isdecimal() and index.isdecimal() and len(token) == 32 and token.isalnum()):
                continue
            from PySide6.QtCore import QLockFile
            lock = QLockFile(str(path.parent/f".recovery-{pid}-{token}.lock"))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                continue
            meta = take_editor.notes(path)
            rate, width, speed = int(meta["sr"]), int(meta["channels"]), int(meta["speed"])
            if not (1 <= width <= 3 and 8000 <= rate <= 384000 and 1 <= speed <= 500):
                continue
            count = path.stat().st_size // (4 * width)
            if count < 1:
                continue
            prefix = "take-wet-" if meta["wet"] else "take-"
            target = path.with_name(f"{prefix}v2-{speed}-0-{token[:12]}{int(index):04x}.wav")
            if not target.exists():
                tmp = target.with_suffix(".part")
                with path.open("rb") as f, sf.SoundFile(tmp, "w", rate, width, format="WAV", subtype="FLOAT") as out:
                    while count:
                        n = min(count, 65536)
                        out.write(np.fromfile(f, "<f4", n*width).reshape(n, width))
                        count -= n
                tmp.replace(target)
            take_editor.save_notes(target, timeline=meta["timeline"], recovered=True)
            path.unlink()
            path.with_suffix(".info.json").unlink(missing_ok=True)
        except (KeyError, ValueError, TypeError, RuntimeError, OSError, OverflowError):
            logging.getLogger("countin").warning("Recording checkpoint retained for manual recovery")
