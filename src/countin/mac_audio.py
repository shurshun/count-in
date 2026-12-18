"""Core Audio diagnostics and low-latency activity, outside the render callback."""
import ctypes as c
import gc
import sys
import threading


def device_frames(sd, stream):
    """Read the negotiated output period, which can differ from PortAudio's block size."""
    try:
        pa = c.CDLL(sd._libname)
        device = pa.PaMacCore_GetStreamOutputDevice(c.c_void_p(int(sd._ffi.cast("uintptr_t", stream._ptr))))
        core = c.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        address = (c.c_uint32*3)(int.from_bytes(b"fsiz", "big"), int.from_bytes(b"glob", "big"), 0)
        frames = c.c_uint32()
        size = c.c_uint32(c.sizeof(frames))
        if not core.AudioObjectGetPropertyData(device, c.byref(address), 0, None, c.byref(size), c.byref(frames)):
            return frames.value
    except (AttributeError, OSError, TypeError):
        pass
    return None


def _activity():
    # Fixed signatures are required for objc_msgSend on Apple Silicon.
    objc = c.CDLL("/usr/lib/libobjc.A.dylib")
    ptr = c.c_void_p
    objc.objc_getClass.restype = objc.sel_registerName.restype = ptr
    sel = objc.sel_registerName
    def message(result, *args):
        return c.CFUNCTYPE(result, ptr, ptr, *args)(("objc_msgSend", objc))

    get = message(ptr)
    info = get(objc.objc_getClass(b"NSProcessInfo"), sel(b"processInfo"))
    reason = message(ptr, c.c_char_p)(objc.objc_getClass(b"NSString"), sel(b"stringWithUTF8String:"), b"Count-In audio")
    # NSActivityLatencyCritical | NSActivityUserInitiatedAllowingIdleSystemSleep
    token = message(ptr, c.c_uint64, ptr)(info, sel(b"beginActivityWithOptions:reason:"), 0xFF00EFFFFF, reason)
    get(token, sel(b"retain"))

    def end():
        message(None, ptr)(info, sel(b"endActivity:"), token)
        message(None)(token, sel(b"release"))
    return end


class LiveStream:
    """Share interpreter limits across overlapping streams. Restore them on the last close."""
    _lock = threading.Lock()
    _count = _fallbacks = 0

    def __init__(self, stream):
        self._stream = stream
        self._closed = False
        cls = type(self)
        with cls._lock:
            if not cls._count:
                cls._end = _activity() if sys.platform == "darwin" else None
            self._fallback = not hasattr(stream, "native_callback")
            if self._fallback and not cls._fallbacks:
                cls._interval = sys.getswitchinterval()
                cls._thresholds = gc.get_threshold()
                # A full collection can exceed an entire audio queue. Keep
                # collecting young objects and postpone full scans while live.
                gc.set_threshold(*cls._thresholds[:2], 2**31-1)
                sys.setswitchinterval(min(.00075, cls._interval))
            cls._fallbacks += int(self._fallback)
            cls._count += 1

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._stream.close()
        finally:
            cls = type(self)
            with cls._lock:
                cls._count -= 1
                cls._fallbacks -= int(self._fallback)
                if self._fallback and not cls._fallbacks:
                    sys.setswitchinterval(cls._interval)
                    gc.set_threshold(*cls._thresholds)
                if not cls._count and cls._end is not None:
                    cls._end()
