import logging
import numpy as np
import threading
import time
from collections import deque
from .core import render as rd
from .core.stems import balanced
from .core.tone import filtered

log = logging.getLogger("countin")


def stereo_peak(block):
    """Peak amplitudes before limiting. Mono sources drive both meters."""
    left = block[:, 0]
    l_peak = max(float(left.max()), -float(left.min()))
    if block.shape[1] == 1:
        return l_peak, l_peak
    right = block[:, 1]
    return l_peak, max(float(right.max()), -float(right.min()))


class Player:
    """Mixes the song and its stems block by block, so stem levels change while it plays. Stems come as
    (array, offset): stem sample 0 sits at output sample `offset`, so the cache needs no aligned copies."""

    streams = 0  # open streams of all players

    def __init__(self):
        self.eq = {}
        self.stream = None
        self.dry = self.bad = 0
        self.master_peak = (0., 0.)
        self.click_peak = (0., 0.)
        self.click_pan = 0
        self.src: tuple[np.ndarray, dict] = (np.zeros((0, 2), np.float32), {})
        self.pos = 0
        self.done = False
        self.gains: dict[str, float] = {}
        self.pans = {}
        self.original = False
        self._last_original = False
        self.volume = 1.0  # speaker level only; the saved file never sees it
        self.loop: tuple[int, int] | None = None  # output samples [start, end) played round
        self.loop_intro: np.ndarray | None = None
        self.loop_intro_pos: int | None = None
        self.ticks: list[tuple[int, np.ndarray]] = []  # clicks mixed live: (output sample, mono hit)
        self.single_lap = False
        self.laps = 0  # times the loop came round
        self.low_latency = False
        self.frames_played = 0
        self._fill_lock = threading.Lock()
        self._transport_lock = threading.Lock()
        self._transport_revision = 0
        self._fade = None
        self._source_clock = None
        self._audible_blocks = deque()
        self.periodic: tuple[float, float, np.ndarray] | None = None  # first sample, period, hit in unwrapped time
        self.solo: set[str] = set()  # stems played alone; empty plays the whole mix
        self.lead: tuple[np.ndarray, int, np.ndarray] | None = None
        self.suppress_lead = False

    def play(self, base: np.ndarray, stems: dict, sr: int, start: int = 0, *, source_clock=None):
        """Starts playback, or swaps the buffer of a running stream so a rebuilt preview carries on gaplessly."""
        import sounddevice as sd

        if self.stream is not None and (self.sr, self.src[0].shape[1]) != (sr, base.shape[1]):
            self.stop()
        with self._transport_lock:
            self.src, self.sr, self.pos, self.done, self.ticks = (base, stems), sr, max(0, start), False, []
            self._last_original = self.original
            self.frames_played = 0
            self.loop_intro_pos = None
            self._fade = None
            self._source_clock = source_clock
            self._audible_blocks.clear()
            self._transport_revision += 1
        if self.stream is not None:
            return
        self.master_peak = (0., 0.)
        self.dry = self.bad = 0

        # PortAudio reads the devices and the system default once; reload them, so a switched or plugged-in
        # output gets used. Reloading closes every stream, so only when none is open.
        if not Player.streams:
            sd._terminate()
            sd._initialize()
        log.info("audio output: %s", sd.query_devices(kind="output")["name"])

        # A large buffer keeps audio smooth while the GUI thread holds the interpreter.
        stream = sd.OutputStream(samplerate=sr, channels=base.shape[1], dtype="float32",
                                 blocksize=256 if self.low_latency else 2048,
                                 latency="low" if self.low_latency else "high", callback=self._fill)
        try:
            stream.start()
        except Exception:
            try:
                stream.close()
            except Exception:
                log.exception("could not close failed audio output")
            raise
        self.stream = stream
        Player.streams += 1

    def replace_buffer(self, base, stems, map_sample, *, source_clock=None, lead=None, reset_laps=False, continuous=False):
        """Swap at the next frame the callback will submit, while queued audio drains normally."""
        with self._fill_lock, self._transport_lock:
            previous, previous_stems = self.src
            old_pos = self.pos
            pos = map_sample(old_pos)
            if not 0 <= pos < len(base):
                return False
            length = min(round(self.sr * .035), len(previous) - old_pos, len(base) - pos)
            self._fade = None
            if length > 0 and not continuous:
                old = self._segment(previous, previous_stems, old_pos, old_pos + length, self.ticks)
                self._fade = pos, old, np.linspace(0, 1, length, dtype=np.float32)[:, None]
            self.src, self.pos, self.done = (base, stems), pos, False
            self.lead = lead
            if reset_laps:
                self.laps = 0
            self.ticks = [(map_sample(sample), hit) for sample, hit in self.ticks]
            if self.loop is not None:
                a, b = (map_sample(sample) for sample in self.loop)
                self.loop = (a, b) if 0 <= a < b <= len(base) else None
                if self.loop is None:
                    self.loop_intro_pos = None
            if source_clock is not None:
                self._source_clock = source_clock
            self._transport_revision += 1
            return True

    def seek(self, sample: int, ticks) -> None:
        with self._transport_lock:
            self.ticks, self.pos, self.done = ticks, sample, False
            self.loop_intro_pos = None
            self._fade = None
            self._audible_blocks.clear()
            self._transport_revision += 1

    def set_loop(self, loop, intro=None, start_intro=False, *, clamp_position=False):
        with self._fill_lock, self._transport_lock:
            if loop != self.loop or intro is None:
                self.loop_intro_pos = None
            elif self.loop_intro_pos is not None and self.loop_intro_pos >= len(intro):
                self.loop_intro_pos = None
            self.loop, self.loop_intro = loop, intro
            if clamp_position and loop is not None and not loop[0] <= self.pos < loop[1]:
                self.pos, self.ticks, self.done = loop[0], [], False
                self._fade = None
            if start_intro and intro is not None:
                self.pos, self.ticks, self.loop_intro_pos = loop[0], [], 0
            self._transport_revision += 1

    def _segment(self, base: np.ndarray, stems: dict, a: int, b: int, ticks) -> np.ndarray:
        original = self.original
        x = self._mix_segment(base, stems, a, b, ticks, original)
        if original != self._last_original:
            # Crossfade only at the A/B switch. Both sides share the same source clock.
            n = min(b - a, max(2, int(self.sr * .006)))
            if n:
                old = self._mix_segment(base, stems, a, a + n, ticks, not original)
                x[:n] = old + (x[:n] - old) * np.linspace(0., 1., n, dtype=np.float32)[:, None]
            self._last_original = original
        return x

    def _mix_segment(self, base, stems, a, b, ticks, original):
        solo = set() if original else self.solo & stems.keys()
        pans = self.pans
        gains = self.gains
        if solo:
            x = np.zeros((b - a, base.shape[1]), np.float32)
        elif isinstance(base, rd.Preroll):
            x = base.block(a, b)
        else:
            x = base[a:b].copy()
        for k, (st, off) in stems.items():
            if k == "click" and isinstance(st, rd.ClickBus):
                continue
            if original and k != "click":
                continue
            g = gains.get(k, 1.0)
            lo, hi = max(a, off), min(b, off + len(st))
            if lo >= hi:
                continue
            if not original and (eq := self.eq.get(k)) and (k in solo if solo else g):
                raw = st[lo-off:hi-off]
                coloured = filtered(st, self.sr, eq, lo-off, hi-off)
                gain = balanced(g or 1., pans.get(k), x.shape[1])
                if solo:
                    x[lo-a:hi-a] += gain * coloured
                else:
                    x[lo-a:hi-a] += gain * coloured - raw
            elif solo:
                if k in solo:
                    x[lo - a : hi - a] += balanced(g or 1., pans.get(k), x.shape[1]) * st[lo - off : hi - off]
            elif g != 1.0 or pans.get(k):
                g = balanced(g, pans.get(k), x.shape[1])
                x[lo - a : hi - a] -= (1.0 - g) * st[lo - off : hi - off]
        if (not original and self.suppress_lead and (lead := self.lead) is not None and "guitar" in stems
                and lead[2] is stems["guitar"][0] and (not solo or "guitar" in solo)):
            st, off, _guitar = lead
            gain = gains.get("guitar", 1.0)
            if solo:
                gain = gain or 1.0
            lo, hi = max(a, off), min(b, off + len(st))
            if gain and lo < hi:
                gain = balanced(gain, pans.get('guitar'), x.shape[1])
                eq = self.eq.get("guitar")
                segment = filtered(st, self.sr, eq, lo-off, hi-off) if eq else st[lo-off:hi-off]
                x[lo - a:hi - a] -= gain * segment
        bus, off = stems.get("click", (None, 0))
        if ticks or isinstance(bus, rd.ClickBus):
            gain = self._click_gain(solo, x.shape[1])
            if gain is not None:
                peak = bus.mix(x, a - off, gain) if isinstance(bus, rd.ClickBus) else 0.
                for p, hit in ticks:
                    lo, hi = max(a, p), min(b, p + len(hit))
                    if lo < hi:
                        samples = hit[lo-p:hi-p]
                        x[lo-a:hi-a] += samples[:, None] * gain
                        peak = max(peak, float(np.max(np.abs(samples))))
                self._meter_click(peak, gain)
        return x

    def _click_gain(self, solo, channels):
        if solo and "click" not in solo:
            return None
        level = self.gains.get("click", 1.) or float("click" in solo)
        return balanced(level, self.click_pan, channels) if level else None

    def _meter_click(self, peak, gain):
        if peak:
            left, right = gain if isinstance(gain, np.ndarray) else (gain, gain)
            self.click_peak = (max(self.click_peak[0], peak * left), max(self.click_peak[1], peak * right))

    def _fill(self, out, frames, timing, status):
        dac = time.monotonic() + timing.outputBufferDacTime - timing.currentTime if timing is not None else None
        with self._fill_lock:
            self._fill_block(out, frames, status, dac)

    def _fill_block(self, out, frames, status, dac):
        self.click_peak = (0., 0.)
        if status.output_underflow:
            self.dry += 1
        with self._transport_lock:
            base, stems = self.src
            pos, done, ticks, loop = self.pos, self.done, self.ticks, self.loop
            intro, cursor = self.loop_intro, self.loop_intro_pos
            played, revision = self.frames_played, self._transport_revision
            source_clock = self._source_clock
        blocks = []
        wraps = 0
        out[:] = 0
        n = 0
        while n < frames and not done:
            if intro is not None and cursor is not None:
                size = min(frames - n, len(intro) - cursor)
                if dac is not None and source_clock is not None and size:
                    blocks.append((dac + n / self.sr, size / self.sr, pos / self.sr, source_clock, False))
                gain = self._click_gain(set() if self.original else self.solo, out.shape[1])
                if gain is not None and size:
                    samples = intro[cursor:cursor + size]
                    out[n:n + size] = gain * samples[:, None]
                    self._meter_click(float(np.max(np.abs(samples))), gain)
                n += size
                cursor = cursor + size if cursor + size < len(intro) else None
                continue
            end = loop[1] if loop and pos < loop[1] else len(base)
            b = min(pos + frames - n, end, len(base))
            if b > pos:
                if dac is not None and source_clock is not None:
                    blocks.append((dac + n / self.sr, (b - pos) / self.sr, pos / self.sr, source_clock, True))
                block = self._segment(base, stems, pos, b, ticks)
                if (fade_state := self._fade) is not None:
                    at, old, ramp = fade_state
                    lo, hi = max(pos, at), min(b, at + len(old))
                    if lo < hi:
                        span, fade = slice(lo - pos, hi - pos), slice(lo - at, hi - at)
                        block[span] = (1 - ramp[fade]) * old[fade] + ramp[fade] * block[span]
                    if b >= at + len(old):
                        self._fade = None
                out[n : n + b - pos] = block
                n += b - pos
            pos = b
            if loop and b == loop[1]:
                pos, ticks = loop[0], []
                cursor = 0 if intro is not None else None
                wraps += 1
                if self.single_lap:
                    pos, cursor, done = b, None, True
            elif b >= len(base):
                done = True
        x = out[:n]
        if (pulse := self.periodic) is not None and n:
            first, period, hit = pulse
            start, end = played, played + n
            k = max(0, int((start - first - len(hit)) // period + 1))
            while (at := round(first + k * period)) < end:
                lo, hi = max(at, start), min(at + len(hit), end)
                if lo < hi:
                    x[lo - start:hi - start] += hit[lo - at:hi - at, None]
                k += 1
        with self._transport_lock:
            if revision == self._transport_revision:
                self.pos, self.done, self.ticks = pos, done, ticks
                self.loop_intro_pos = cursor
                self.laps += wraps
                self.frames_played = played + n
                if blocks:
                    # Device timestamps can jitter slightly relative to the GUI's monotonic clock.
                    if self._audible_blocks and not status.output_underflow:
                        at, length, *_ = self._audible_blocks[-1]
                        correction = at + length - blocks[0][0]
                        if abs(correction) < .005:
                            blocks = [(at + correction, length, pos, clock, moving)
                                      for at, length, pos, clock, moving in blocks]
                    self._audible_blocks.extend(blocks)
                    cutoff = time.monotonic() - .1
                    while len(self._audible_blocks) > 1 and sum(self._audible_blocks[0][:2]) < cutoff:
                        self._audible_blocks.popleft()
        x *= self.volume
        if not np.isfinite(x).all():  # one NaN makes Core Audio click and fall silent for the rest of the stream
            self.bad += 1
            np.nan_to_num(x, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
        if x.size:
            self.master_peak = stereo_peak(x)
        np.clip(x, -1.0, 1.0, out=x)

    def position(self) -> float:
        """Seconds heard so far: samples handed to the device minus its output latency."""
        lag = self.stream.latency if self.stream else 0.0
        if self.loop_intro_pos is not None:
            return self.pos / self.sr
        return max(0.0, self.pos / self.sr - lag)

    def source_position(self, state) -> float:
        """Interpolate the audio currently at the DAC, including blocks queued before a rate change."""
        with self._transport_lock:
            if self._audible_blocks:
                now = time.monotonic()
                at, length, pos, clock, moving = next(
                    (block for block in reversed(self._audible_blocks) if block[0] <= now), self._audible_blocks[0])
                return clock.source_at(pos + (min(length, max(0.0, now - at)) if moving else 0.0))
            return state.source_at(self.position())

    def stop(self):
        if s := self.stream:
            self.stream = None
            Player.streams -= 1
            try:
                s.stop()
            except Exception:
                log.warning("could not stop audio output", exc_info=True)
            finally:
                try:
                    s.close()
                except Exception:
                    log.warning("could not close audio output", exc_info=True)
            if self.dry or self.bad:
                log.warning("preview audio ran dry in %d blocks, %d blocks had NaN or inf", self.dry, self.bad)
        with self._transport_lock:
            self._source_clock = self._fade = None
            self._audible_blocks.clear()
