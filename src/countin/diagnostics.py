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
        self.baseline = _workers() if enabled else {}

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

    def readings(self, live_dry=0):
        elapsed = max(.001, time.monotonic() - self.start[0])
        cpu = (time.process_time() - self.start[1]) * 100 / elapsed
        return elapsed, cpu, _peak(), self.underruns + live_dry, 1000 * self._p95()

    def summary(self, live_dry=0):
        elapsed, cpu, peak, dry, p95 = self.readings(live_dry)
        workers = _workers() if self.enabled else {}
        extra = ""
        if workers:
            seconds = sum(max(0, t - self.baseline.get(pid, (0., 0))[0]) for pid, (t, _) in workers.items())
            rss = sum(size for _, size in workers.values()) // 2**20
            extra = f"Workers ({len(workers)}): CPU {100 * seconds / elapsed:.0f}%, RSS {rss} MiB\n"
            for i, (pid, (cpu_s, size)) in enumerate(workers.items(), 1):
                used = max(0, cpu_s - self.baseline.get(pid, (0., 0))[0])
                extra += f"Worker {i}: CPU {100 * used / elapsed:.1f}%, RSS {size // 2**20} MiB\n"
        return (f"CPU {cpu:.0f}% (1 core=100%), peak RSS {peak} MiB, "
                f"underruns {dry}\n"
                f"{extra}UI p95 {p95:.1f}ms, max {1000 * self.frame:.0f}ms, >50ms {self.gaps}")

    def _p95(self):
        frames = sorted(self.frames)
        return frames[(len(frames) * 95 - 1) // 100] if frames else 0.

    def report(self, live_dry=0):
        return self.summary(live_dry) + "\n" + ", ".join(tuple(self.events))


def _workers():
    """Live DSP and separation processes only. No process enumeration on the audio/UI timer."""
    from multiprocessing import active_children

    readings = {}
    for child in active_children():
        try:
            sample = _usage(child.pid)
            if sample is not None:
                readings[child.pid] = sample
        except (OSError, AttributeError, ValueError, ImportError):
            continue  # A short-lived worker may already have exited.
    return readings


def _usage(pid):
    import ctypes as c

    if sys.platform == "darwin":
        # PROC_PIDTASKINFO: six uint64s followed by twelve int32s.
        info = (c.c_uint64 * 12)()
        lib = c.CDLL(None)
        scale = (c.c_uint32 * 2)()
        if lib.proc_pidinfo(pid, 4, 0, info, c.sizeof(info)) == c.sizeof(info) and not lib.mach_timebase_info(scale):
            return (info[2] + info[3]) * scale[0] / scale[1] / 1e9, info[1]
    elif os.name == "nt":
        kernel = c.WinDLL("kernel32")
        kernel.OpenProcess.restype = c.c_void_p
        handle = c.c_void_p(kernel.OpenProcess(0x410, False, pid))
        if not handle:
            return None
        try:
            times = [c.c_uint64() for _ in range(4)]
            # PROCESS_MEMORY_COUNTERS starts with two DWORDs, then eight SIZE_Ts.
            info = (c.c_size_t * 9)()
            info[0] = c.sizeof(info)
            if (kernel.GetProcessTimes(handle, *(c.byref(t) for t in times))
                    and c.windll.psapi.GetProcessMemoryInfo(handle, info, c.sizeof(info))):
                return (times[2].value + times[3].value) / 1e7, info[2]
        finally:
            kernel.CloseHandle(handle)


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
