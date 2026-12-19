import logging
import threading
import time
from PySide6.QtCore import QObject, QRunnable, Signal
from contextlib import contextmanager, nullcontext
from .diagnostics import metrics
from .core.render import _limited_dsp

log = logging.getLogger("countin")


class Cancelled(Exception):
    pass


class AudioWork:
    """Serializes expensive local preparation and gives playback exclusive access while it runs."""

    def __init__(self):
        self.lock = threading.Lock()
        self.stage = None
        self.waiters = []
        self.guard = threading.Condition()
        self.sequence = 0

    @contextmanager
    def run(self, stage, check_cancel, priority=2):
        with self.guard:
            self.sequence += 1
            ticket = (priority, self.sequence)
            self.waiters.append(ticket)
            try:
                while min(self.waiters) != ticket or not self.lock.acquire(blocking=False):
                    check_cancel()
                    self.guard.wait(.05)
            finally:
                self.waiters.remove(ticket)
        began = time.monotonic()
        limited = _limited_dsp.set(True)
        try:
            check_cancel()
            self.stage = stage
            yield
        finally:
            _limited_dsp.reset(limited)
            self.stage = None
            self.lock.release()
            with self.guard:
                self.guard.notify_all()
            elapsed = time.monotonic() - began
            if elapsed >= .3:
                log.info("local audio preparation: %s (%.2f s)", stage, elapsed)


class Job(QRunnable):
    """Runs fn(job, *args) in a pool thread. fn calls job.report() between steps, which also checks for cancel."""

    class Signals(QObject):
        progress = Signal(str, int, int)
        done = Signal(object)
        failed = Signal(str)
        cancelled = Signal()
        decoded = Signal(object)
        rhythm_ready = Signal(object)
        artwork = Signal(object, object)
        cache_miss = Signal(object)
        question = Signal(object)

    def __init__(self, fn, *args, work=None, stage=None, priority=2):
        super().__init__()
        self.priority = priority
        self.fn, self.args = fn, args
        self.track_source = None
        self.signals = Job.Signals()
        self.cancelled = threading.Event()
        self.work = work
        self.stage = stage

    def ask(self, subject, message=""):
        if not getattr(self, "interactive", False):
            return False
        ready, answer = threading.Event(), []
        self.signals.question.emit((subject, message, ready, answer, self.cancelled))
        while not ready.wait(.1):
            self.check_cancel()
        self.check_cancel()
        return bool(answer and answer[0])

    def local_work(self, stage):
        return self.work.run(stage, self.check_cancel, self.priority) if self.work is not None else nullcontext()

    def report(self, text: str, done: int = 0, total: int = 0) -> None:
        self.check_cancel()
        self.signals.progress.emit(text, done, total)

    def check_cancel(self) -> None:
        if self.cancelled.is_set():
            raise Cancelled

    def run(self):
        try:
            with self.local_work(self.stage) if self.stage is not None else nullcontext():
                started = time.monotonic()
                result = self.fn(self, *self.args)
                metrics.record(getattr(self.fn, "__name__", "job"), started)
                self.check_cancel()
            if self.track_source is not None:
                result = (self.track_source, *result[1:])
            self.signals.done.emit(result)
        except Cancelled:
            try:
                self.signals.cancelled.emit()
            except RuntimeError:  # the window is gone, nobody listens
                pass
        except Exception as e:  # shown to the user, the app keeps running
            log.exception("job %s failed", getattr(self.fn, "__name__", self.fn))
            try:
                self.signals.failed.emit(f"{type(e).__name__}: {e}")
            except RuntimeError:  # the window is gone, nobody listens
                pass
