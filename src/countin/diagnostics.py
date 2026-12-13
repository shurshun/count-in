"""Opt-in counters for the current session. No file names, settings values or user input."""
from collections import deque
import os
import sys
import time


class Metrics:
    def __init__(self):
        self.enable(False)

    def enable(self, enabled):
        self.enabled = enabled
        self.events = deque(maxlen=32)
        self.last = self.play = None
        self.frame = self.gaps = self.underruns = 0
        self.frames = deque(maxlen=600)
        self.start = time.monotonic(), time.process_time()

    def record(self, name, start=None):
        if self.enabled:
            elapsed = "" if start is None else f" {1000 * (time.monotonic() - start):.0f}ms"
            self.events.append(name + elapsed)

    def tick(self, now):
        if self.enabled:
            if self.last:
                gap = now - self.last
                self.frames.append(gap)
                self.frame = max(self.frame, gap)
                self.gaps += gap > .05
            self.last = now

    def summary(self, live_dry=0):
        elapsed = max(.001, time.monotonic() - self.start[0])
        cpu = (time.process_time() - self.start[1]) * 100 / elapsed
        return (f"CPU {cpu:.0f}% (1 core=100%), peak RSS {_peak()} MiB, "
                f"underruns {self.underruns + live_dry}\n"
                f"UI p95 {1000 * self._p95():.1f}ms, max {1000 * self.frame:.0f}ms, >50ms {self.gaps}")

    def _p95(self):
        frames = sorted(self.frames)
        return frames[(len(frames) * 95 - 1) // 100] if frames else 0.

    def report(self):
        return self.summary() + "\n" + ", ".join(tuple(self.events))


def _peak():
    try:
        if os.name == "nt":
            import ctypes as c

            class Counters(c.Structure):
                _fields_ = [("size", c.c_uint32), ("faults", c.c_uint32), ("peak", c.c_size_t),
                            ("rest", c.c_size_t * 7)]
            info = Counters()
            info.size = c.sizeof(info)
            if c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(-1), c.byref(info), info.size):
                return info.peak // 2**20
        else:
            import resource
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // (2**20 if sys.platform == "darwin" else 1024)
    except (ImportError, AttributeError, OSError):
        pass
    return "?"


metrics = Metrics()
