"""Three bands. Read neighbouring samples for a continuous response across callback boundaries."""
from functools import lru_cache
import numpy as np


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
    h = kernel(sr, tuple(gains))
    r = len(h) // 2
    data = x[max(0, start-r):end+r]
    if start < r or end+r > len(x):
        data = np.pad(data, ((max(0, r-start), max(0, end+r-len(x))), (0, 0)))
    return np.column_stack([np.convolve(channel, h, "valid") for channel in data.T])


def mix_eq(song, parts, sr, eq, check):
    if not eq:
        return song, parts
    mix, changed = song.copy(), dict(parts)
    for name, gains in eq.items():
        if name not in parts or not any(gains):
            continue
        x = parts[name]
        y = changed[name] = np.empty_like(x)
        for i in range(0, len(x), 65536):
            check()
            j = min(i+65536, len(x))
            y[i:j] = filtered(x, sr, gains, i, j)
            mix[i:j] += y[i:j] - x[i:j]
    return mix, changed
