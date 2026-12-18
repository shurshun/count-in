"""Zero-phase stem and mix EQ. Use surrounding samples at playback block boundaries."""
from functools import lru_cache
import numpy as np

Band = tuple[str, float, float, float]
Curve = tuple[int, int, int] | tuple[Band, ...]
TYPES = ("peaking", "lowshelf", "highshelf", "highpass", "lowpass", "notch", "bandpass")
MIX = "mix"
MAX_BANDS = 10

# Choose once, before any players, FFT windows or audio threads are created.
try:
    import _countin_dsp as native
    if getattr(native, "API_VERSION", None) != 4:
        raise ImportError("incompatible Count-In DSP extension")
except (ImportError, OSError) as exc:
    import logging
    if not isinstance(exc, ModuleNotFoundError) or exc.name != "_countin_dsp":
        logging.getLogger("countin").warning("Using NumPy audio processing (%s)", exc)
    native = None


def needs_stems(eq):
    return any(name != MIX for name in eq)


def restore(data, names):
    """Validate both old three-gain saves and JSON arrays of parametric bands."""
    out = {}
    for name, values in data.items() if isinstance(data, dict) else ():
        if (name != MIX and name not in names) or name == "click" or not isinstance(values, (list, tuple)):
            continue
        if len(values) == 3 and all(type(n) is int and -12 <= n <= 12 for n in values):
            if any(values):
                out[name] = tuple(values)
        elif 1 <= len(values) <= MAX_BANDS and all(valid_band(b) for b in values):
            out[name] = tuple(tuple(b) for b in values)
    return out


def valid_band(b):
    return (isinstance(b, (list, tuple)) and len(b) == 4 and b[0] in TYPES
            and all(type(n) in (int, float) for n in b[1:])
            and 20 <= b[1] <= 20000 and -12 <= b[2] <= 12 and .2 <= b[3] <= 16)


def response(freq, bands):
    """Linear magnitude of the cascade. Q sets the bandwidth about the centre."""
    if native is not None and np.ndim(freq) == 1:
        return native.response(np.ascontiguousarray(freq, dtype=float), [tuple(b) for b in bands])
    out = np.ones_like(freq, dtype=float)
    for kind, hz, db, q in bands:
        x = freq / hz
        z = (1 - x*x)**2
        w = (x/q)**2
        amplitude = 10**(db/20)
        if kind == "peaking":
            r = (z + amplitude*w) / (z + w/amplitude)
        elif kind in ("highshelf", "lowshelf"):
            # A pair of reciprocal second-order shelves with a half-gain midpoint.
            a = amplitude**.5
            r = amplitude * ((a - x*x)**2 + a*w) / ((1 - a*x*x)**2 + a*w)
            if kind == "highshelf":
                r = amplitude**2 / r
        elif kind in ("highpass", "lowpass"):
            r = (x**4 if kind == "highpass" else 1.) / (z + w)
        else:
            r = (w if kind == "bandpass" else z) / (z + w)
        out *= np.sqrt(r)
    return out


@lru_cache(maxsize=32)
def impulse(sr, bands):
    # Adapt support to the narrowest band. Cap the cost of extreme sub-bass sweeps.
    radius = min(32768, max(256, int(sr * max(3*q/f for _, f, _, q in bands))))
    if native is not None:
        return native.impulse(sr, bands, radius)
    size = 1 << (2*radius).bit_length()
    h = np.fft.irfft(response(np.fft.rfftfreq(size, 1/sr), bands))
    # Taper the tails to avoid ripple from truncation.
    coeff = np.concatenate((h[-radius:], h[:radius+1]))
    edge = radius // 4
    coeff[:edge] *= np.hanning(edge*2)[:edge]
    coeff[-edge:] *= np.hanning(edge*2)[edge:]
    return coeff


@lru_cache(maxsize=32)
def transfer(sr, bands, size):
    if native is not None and size <= 1 << 22 and size >= 2 and not size & (size-1):
        return native.transfer(impulse(sr, bands), size)
    return np.fft.rfft(impulse(sr, bands), size)[:, None]


def window_size(r):
    # Reserve at least 4096 valid frames between the two convolution edges.
    return 1 << (2*r + 4095).bit_length()


class FilterWindow:
    """Reuse the input FFT while moving a long EQ band. Only the valid interior is audible."""

    def __init__(self, key, start, frames, r, read):
        self.key, self.start = key, start
        self.size = window_size(r)
        self.guard = min(self.size // 2 - 2048, r + 2048)
        self.end = min(frames, start + self.size - 2*self.guard)
        left = start - self.guard
        lo, hi = max(0, left), min(frames, left+self.size)
        data = np.zeros((self.size, key[0]), np.float32)
        data[lo-left:hi-left] = read(lo, hi)
        self.input = data[self.guard:self.guard+self.end-start]
        self.backend = native
        self.spectrum = native.spectrum(data) if native is not None else np.fft.rfft(data, axis=0)
        self.outputs = {}

    def prepare(self, sr, curve, r):
        cached = self.outputs.get(curve)
        if cached is not None:
            return cached
        pos = self.guard + r
        h = transfer(sr, curve, self.size)
        if self.backend is not None:
            result = self.backend.prepare(self.spectrum, h, pos, self.end-self.start)
        else:
            y = np.fft.irfft(self.spectrum * h, axis=0)
            result = y[pos:pos+self.end-self.start].astype(np.float32)
        # The editor and the renderer can finish concurrently. Publish a complete
        # snapshot and keep the preceding curve for the crossfade.
        outputs = self.outputs.copy()
        if len(outputs) >= 2:
            outputs.pop(next(iter(outputs)))
        outputs[curve] = result
        self.outputs = outputs
        return result

    def block(self, sr, curve, r, a, b):
        return self.prepare(sr, curve, r)[a-self.start:b-self.start].copy()


def parametric(x, sr, bands, start, end):
    r = len(impulse(sr, bands)) // 2
    size = 1 << (end-start + 2*r - 1).bit_length()
    data = x[max(0, start-r):end+r]
    if native is not None and size <= 1 << 22 and data.dtype == np.float32 and end > start:
        return native.parametric(data, transfer(sr, bands, size), r + min(r, start), end-start)
    # Overlap-save: discard the circular wrap, including zero padding at song start.
    spec = np.fft.rfft(data, n=size, axis=0)
    result = np.fft.irfft(spec * transfer(sr, bands, size), axis=0)
    pos = r + min(r, start)
    return result[pos:pos+end-start].astype(np.float32)



@lru_cache(maxsize=64)
def kernel(sr, gains):
    low, mid, high = (10 ** (v / 20) for v in gains)
    radius = max(16, round(sr * .002))
    grid = np.arange(-radius, radius + 1)

    def lp(hz):
        response = np.sinc(grid * (2 * hz / sr)) * np.hanning(len(grid))
        return response / response.sum()

    impulse = (low - mid) * lp(240) + (mid - high) * lp(3200)
    impulse[radius] += high
    return impulse.astype(np.float32)


def filtered(x, sr, gains, start, end):
    if isinstance(gains[0], tuple):
        return parametric(x, sr, gains, start, end)
    h = kernel(sr, tuple(gains))
    r = len(h) // 2
    data = x[max(0, start-r):end+r]
    if start < r or end+r > len(x):
        data = np.pad(data, ((max(0, r-start), max(0, end+r-len(x))), (0, 0)))
    return np.column_stack([np.convolve(channel, h, "valid") for channel in data.T])


def radius(sr, curve):
    h = impulse(sr, curve) if isinstance(curve[0], tuple) else kernel(sr, curve)
    return len(h) // 2


def apply_curve(x, sr, curve, check):
    y = np.empty_like(x)
    for i in range(0, len(x), 65536):
        check()
        j = min(i+65536, len(x))
        y[i:j] = filtered(x, sr, curve, i, j)
    return y


def mix_eq(song, parts, sr, eq, check):
    """Process individual stems. The mix curve belongs after gains and pans."""
    if not needs_stems(eq):
        return song, parts
    mix, changed = song.copy(), dict(parts)
    for name, gains in eq.items():
        if name not in parts or not any(gains):
            continue
        x = parts[name]
        y = changed[name] = apply_curve(x, sr, gains, check)
        for i in range(0, len(x), 65536):
            mix[i:i+65536] += y[i:i+65536] - x[i:i+65536]
    return mix, changed


def valid_view(view):
    if not isinstance(view, dict) or type(view.get("on")) is not bool:
        return False
    bands = view.get("bands")
    if not (isinstance(bands, list) and 1 <= len(bands) <= MAX_BANDS):
        return False
    if "legacy" in view and not (isinstance(view["legacy"], list) and len(view["legacy"]) == 3
                                 and all(type(n) is int and -12 <= n <= 12 for n in view["legacy"])):
        return False
    return all(isinstance(b, list) and len(b) == 5 and type(b[4]) is bool and valid_band(b[:4])
               for b in bands)


def restore_banks(data, names):
    if not isinstance(data, dict):
        return {}
    return {k: bank for k, bank in data.items()
            if (k == MIX or k in names) and k != "click" and isinstance(bank, dict)
            and bank.get("side") in ("A", "B") and all(valid_view(bank.get(s)) for s in ("A", "B"))}


def active(view):
    if not view["on"]:
        return ()
    if "legacy" in view:
        return tuple(view["legacy"])
    return tuple((kind, hz, gain, q) for kind, hz, gain, q, on in view["bands"]
                 if on and (gain or kind not in ("peaking", "lowshelf", "highshelf")))
