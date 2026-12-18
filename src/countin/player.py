from concurrent.futures import ThreadPoolExecutor
from copy import copy
import logging
import numpy as np
import threading
import time
from collections import deque
from .core import render as rd, tone
from .core.stems import balanced
from .core.tone import MIX, FilterWindow, filtered, radius
from .separation import PART_NAMES
from . import audio_devices

log = logging.getLogger("countin")
_eq_pool = ThreadPoolExecutor(1, thread_name_prefix="eq-window")


def stereo_peak(block):
    """Peak amplitudes before limiting. Mono sources drive both meters."""
    if hasattr(tone.native, "stereo_peak") and block.dtype == np.float32:
        return tone.native.stereo_peak(block)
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
        self._filter_windows = {}
        self._ahead = None
        self.eq_banks = {}
        self.eq_preview = None  # (curves, audition channel) is never saved or exported
        self._last_eq = None
        self.stream = None
        self._control = None
        self.output_adapter = None
        self.output_notice = ""
        self.sr = 0
        self.dry = self.bad = 0
        self.master_peak = (0., 0.)
        self.click_peak = (0., 0.)
        self.click_pan = 0
        self.src: tuple[np.ndarray, dict] = (np.zeros((0, 2), np.float32), {})
        self.pos = 0
        self.done = False
        # Publish levels and solo together. The callback never sees a half-applied button press.
        self.routing = ({}, set())
        self._last_routing = None
        self.pans = {}
        self.original = False
        self._last_original = False
        self.eq_tap = None
        self.preview_gain = self._preview_level = 1.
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
        self.lead: tuple[np.ndarray, int, np.ndarray] | None = None
        self.suppress_lead = False

    def _clock(self, index, fallback):
        # Direct reads stay current even between Qt timer ticks. Ignore the old
        # clock while a new seek/speed snapshot waits for its first block.
        control = self._control
        if control:
            values, _ = control.owner.state()
            if values[0] == control.serial:
                return values[index]
        return fallback

    @property
    def pos(self):
        return self._clock(1, self._pos)

    @pos.setter
    def pos(self, value):
        self._pos = value

    @property
    def frames_played(self):
        return self._clock(2, self._played)

    @frames_played.setter
    def frames_played(self, value):
        self._played = value

    @property
    def gains(self):
        return self.routing[0]

    @gains.setter
    def gains(self, levels):
        self.routing = levels, self.solo

    @property
    def solo(self):
        return self.routing[1]

    @solo.setter
    def solo(self, selected):
        self.routing = self.gains, selected

    def preview_eq(self, curves, listen):
        # Finish a long inverse FFT on the editing thread before publishing
        # the new band. A window change in the meantime is just a cache miss.
        master = curves.get(MIX)
        window = self._filter_windows.get(MIX)
        if window is not None and master and isinstance(master[0], tuple):
            sr = window.key[1]
            r = radius(sr, master)
            if 2048 <= r <= window.guard:
                window.prepare(sr, master, r)
        self.eq_preview = curves, listen

    def play(self, base: np.ndarray, stems: dict, sr: int, start: int = 0, *, source_clock=None):
        """Starts playback, or swaps the buffer of a running stream so a rebuilt preview carries on gaplessly."""
        sd = audio_devices.driver()

        if self.stream is not None and (self.sr, self.src[0].shape[1]) != (sr, base.shape[1]):
            self.stop()
        with self._fill_lock, self._transport_lock:
            self._clear_windows()
            self.src, self.sr, self.pos, self.done, self.ticks = (base, stems), sr, max(0, start), False, []
            self._last_original = self.original
            self._last_routing = self.routing
            self._last_eq = None
            self.frames_played = 0
            self.loop_intro_pos = None
            self._fade = None
            self._source_clock = source_clock
            self._audible_blocks.clear()
            self._transport_revision += 1
        if self.stream is not None:
            if self._control:
                self._control.locate()
            return
        self.master_peak = (0., 0.)
        self.dry = self.bad = 0

        # PortAudio reads the devices and the system default once; reload them, so a switched or plugged-in
        # output gets used. Reloading closes every stream, so only when none is open.
        if not Player.streams:
            sd._terminate()
            sd._initialize()
        stream = audio_devices.output_stream(sd, self, sr, base.shape[1])
        try:
            # Prime the first EQ window before the hardware starts consuming
            # samples, without advancing the transport or publishing peaks.
            if not hasattr(stream, 'native_callback') and (self.eq or self.eq_preview) and self.pos < len(base):
                self._mix_segment(base, stems, self.pos, min(len(base), self.pos+128), (), self.original)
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
            if self._control:
                self._control.poll()
            old_pos = self.pos
            pos = map_sample(old_pos)
            if not 0 <= pos < len(base):
                return False
            length = min(round(self.sr * .035), len(previous) - old_pos, len(base) - pos)
            self._fade = None
            if length > 0 and not continuous and not self._control:
                old = self._segment(previous, previous_stems, old_pos, old_pos + length, self.ticks)
                self._fade = pos, old, np.linspace(0, 1, length, dtype=np.float32)[:, None]
            self.src, self.pos, self.done = (base, stems), pos, False
            self._clear_windows()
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
            if self._control:
                distance = min(4096, len(previous) - old_pos - 1)
                ratio = (map_sample(old_pos+distance)-pos)/distance if distance > 0 else 1.
                self._control.locate((old_pos, ratio if ratio > 0 else 1., bool(continuous)))
            return True

    def seek(self, sample: int, ticks) -> None:
        with self._transport_lock:
            self.ticks, self.pos, self.done = ticks, sample, False
            self.loop_intro_pos = None
            self._fade = None
            self._audible_blocks.clear()
            self._transport_revision += 1
            if self._control:
                self._control.locate()

    def set_loop(self, loop, intro=None, start_intro=False, *, clamp_position=False):
        with self._fill_lock, self._transport_lock:
            if self._control:
                self._control.poll()
            # A running device can advance between any two status reads.
            # Only a deliberate clamp or count-in should issue a seek.
            clamp = clamp_position and loop is not None and not loop[0] <= self.pos < loop[1]
            if loop != self.loop or intro is None:
                self.loop_intro_pos = None
            elif self.loop_intro_pos is not None and self.loop_intro_pos >= len(intro):
                self.loop_intro_pos = None
            self.loop, self.loop_intro = loop, intro
            if clamp:
                self.pos, self.ticks, self.done = loop[0], [], False
                self._fade = None
            if start_intro and intro is not None:
                self.pos, self.ticks, self.loop_intro_pos = loop[0], [], 0
            self._transport_revision += 1
            if self._control:
                if clamp or (start_intro and intro is not None):
                    self._control.locate()
                else:
                    self._control.publish()

    def _segment(self, base: np.ndarray, stems: dict, a: int, b: int, ticks) -> np.ndarray:
        original = self.original
        routing = self.routing
        old_route = self._last_routing
        current = self.eq_preview or (self.eq, None)
        x = self._mix_segment(base, stems, a, b, ticks, original, routing, current, tap=self.eq_tap)
        if self.sr and (original != self._last_original or (old_route is not None and old_route != routing)
                        or (self._last_eq is not None and self._last_eq != current)):
            # The two mixes use the same samples, even during a seek or speed change.
            n = min(b - a, max(2, int(self.sr * .006)))
            if n:
                old = self._mix_segment(base, stems, a, a + n, ticks, self._last_original, old_route, self._last_eq)
                if tone.native is not None and old.dtype == x.dtype == np.float32:
                    tone.native.crossfade(x[:n], old)
                else:
                    x[:n] = old + (x[:n] - old) * np.linspace(0., 1., n, dtype=np.float32)[:, None]
            self._last_original = original
        self._last_eq = current
        self._last_routing = routing
        return x

    def _clear_windows(self):
        self._filter_windows.clear()
        if self._ahead is not None:
            self._ahead.cancel()
            self._ahead = None

    def _window(self, name, key, a, b, length, r, read):
        window = self._filter_windows.get(name)
        if (window is None or window.key != key or not window.start <= a <= b <= window.end
                or window.guard < r):
            window = None
            if name == MIX and self._ahead is not None and self._ahead.done():
                pending, self._ahead = self._ahead, None
                if not pending.cancelled() and pending.exception() is None:
                    ready = pending.result()
                    if ready.key == key and ready.start <= a <= b <= ready.end and ready.guard >= r:
                        window = ready
            if window is None:
                window = FilterWindow(key, a, length, r, read)
            self._filter_windows[name] = window
        return window

    def _mix_segment(self, base, stems, a, b, ticks, original, routing=None, processing=None, *, tap=None):
        curves, listen = processing or self.eq_preview or (self.eq, None)
        if listen and listen != MIX:
            # Headphones audition the raw stem even when muted, never the click or residual.
            out = np.zeros((b-a, base.shape[1]), np.float32)
            if listen in stems:
                st, off = stems[listen]
                lo, hi = max(a, off), min(b, off+len(st))
                if hi > lo:
                    out[lo-a:hi-a] = filtered(st, self.sr, curves[listen], lo-off, hi-off)
            return out
        gains, selected = routing or self.routing
        solo = set() if original else selected & stems.keys()
        master = None if original else curves.get(MIX)
        if master:
            # Filter the routed music with context on both sides of this callback.
            r = radius(self.sr, master)
            if r >= 2048 and b-a <= 4096 and isinstance(master[0], tuple):
                # A route change invalidates the input. A master sweep only changes the transfer.
                key = (base.shape[1], self.sr, id(base), len(base), self.suppress_lead, id(self.lead),
                       tuple((k, id(st), off, gains.get(k, 1.), self.pans.get(k), curves.get(k))
                             for k, (st, off) in stems.items()), frozenset(solo),
                       tuple(gains.get(k, 1.) for k in PART_NAMES))
                window = self._window(MIX, key, a, b, len(base), r,
                    lambda lo, hi: self._music(base, stems, lo, hi, original, gains, solo, curves))
                # Do not wait for a speculative window or queue obsolete moves during a sweep.
                loop = self.loop
                ahead = window.end - 2048 if window.end < len(base) else None
                if loop and a < loop[1] <= window.end:
                    # A short loop may already fit entirely in the current window.
                    ahead = loop[0] if 0 <= loop[0] < window.start else None
                # The first callback can precede stream registration. Use the active source
                # as well as the stream count for players embedded in the take mixer.
                if ((self.src[0] is base or Player.streams) and self._ahead is None
                        and ahead is not None and window.end - a >= 4096):
                    snapshot = copy(self)
                    snapshot.pans = self.pans.copy()
                    snapshot._filter_windows = {}
                    snapshot._ahead = None
                    levels, bands, sources = gains.copy(), curves.copy(), stems.copy()
                    def prepare_next():
                        ready = FilterWindow(key, ahead, len(base), r,
                            lambda lo, hi: snapshot._music(base, sources, lo, hi, original, levels, solo, bands))
                        ready.prepare(snapshot.sr, master, r)
                        return ready

                    self._ahead = _eq_pool.submit(prepare_next)
                if tone.native is not None and tap is None:
                    data = window.prepare(self.sr, master, r)
                    return self._monitor_segment(data, a-window.start, a, b, ticks, gains, solo, listen, stems)
                x = window.block(self.sr, master, r, a, b)
                music, start = window.input, window.start
            else:
                start, end = max(0, a-r), min(len(base), b+r)
                music = self._music(base, stems, start, end, original, gains, solo, curves)
                x = filtered(music, self.sr, master, a-start, b-start)
        else:
            x = self._music(base, stems, a, b, original, gains, solo, curves)
        if tap is not None:
            tap.append((music[a-start:b-start] if master else x).copy())
        if (tone.native is not None and x.dtype == np.float32 and (ticks or self._preview_level != 1.
                or self.preview_gain != 1. or isinstance(stems.get("click", (None,))[0], rd.ClickBus))):
            return self._monitor_segment(x, 0, a, b, ticks, gains, solo, listen, stems)
        if self._preview_level != self.preview_gain:
            target = self.preview_gain
            x *= np.linspace(self._preview_level, target, len(x), dtype=np.float32)[:, None]
            self._preview_level = target
        elif self._preview_level != 1.:
            x *= self._preview_level
        if listen == MIX:
            return x
        bus, off = stems.get("click", (None, 0))
        if ticks or isinstance(bus, rd.ClickBus):
            gain = self._click_gain(solo, x.shape[1], gains)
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

    def _monitor_segment(self, data, offset, a, b, ticks, gains, solo, listen, stems):
        bus, off = stems.get("click", (None, 0))
        has_bus = isinstance(bus, rd.ClickBus)
        gain = self._click_gain(solo, data.shape[1], gains) if (ticks or has_bus) and listen != MIX else None
        events = []
        if gain is not None:
            if has_bus:
                events.extend((p+off-a, np.asarray(hit, dtype=np.float32)) for p, hit in bus.hits(a-off, b-off))
            events.extend((p-a, np.asarray(hit, dtype=np.float32)) for p, hit in ticks
                          if p < b and p+len(hit) > a)
        levels = tuple(gain) if isinstance(gain, np.ndarray) else (gain or 0.,)*2
        target = self.preview_gain
        block, peak = tone.native.segment(data, offset, b-a, (self._preview_level, target), events, levels)
        self._preview_level = target
        if peak:
            self._meter_click(peak, gain)
        return block

    def _music(self, base, stems, a, b, original, gains, solo, curves):
        pans = self.pans
        # Unclassified audio belongs to the original, not to an individual stem.
        # Selecting every instrument preserves it. Muting all removes it as well.
        silent = not original and all(gains.get(k, 1.) == 0 for k in PART_NAMES)
        isolated = solo and not PART_NAMES <= solo
        raw_base = base.song if isinstance(base, rd.Preroll) else base
        native = (tone.native is not None and isinstance(raw_base, np.ndarray) and raw_base.dtype == np.float32
                  and all(isinstance(st, rd.ClickBus) or st.dtype == np.float32 for st, _ in stems.values()))
        if native:
            tracks = []
            x = base.block(a, b) if isinstance(base, rd.Preroll) else base[a:b]
        elif isolated or silent:
            x = np.zeros((b - a, base.shape[1]), np.float32)
        elif isinstance(base, rd.Preroll):
            x = base.block(a, b)
        else:
            x = base[a:b].copy()
        for k, (st, off) in stems.items():
            if k == "click" and isinstance(st, rd.ClickBus):
                continue
            if silent or (isolated and k not in solo):
                continue
            if original and k != "click":
                continue
            g = gains.get(k, 1.0)
            lo, hi = max(a, off), min(b, off + len(st))
            if lo >= hi:
                continue
            if not original and g and (eq := curves.get(k)):
                raw = st[lo-off:hi-off]
                r = radius(self.sr, eq)
                if r >= 2048 and hi-lo <= 4096 and isinstance(eq[0], tuple):
                    key = (st.shape[1], self.sr, id(st), len(st))
                    window = self._window(k, key, lo-off, hi-off, len(st), r, lambda i,j: st[i:j])
                    coloured = window.block(self.sr, eq, r, lo-off, hi-off)
                else:
                    coloured = filtered(st, self.sr, eq, lo-off, hi-off)
                if native:
                    tracks.append((st, lo-off, lo-a, hi-lo, g, pans.get(k) or 0, coloured))
                    continue
                gain = balanced(g, pans.get(k), x.shape[1])
                if isolated:
                    x[lo-a:hi-a] += gain * coloured
                else:
                    x[lo-a:hi-a] += gain * coloured - raw
            elif native:
                if isolated or g != 1.0 or pans.get(k):
                    tracks.append((st, lo-off, lo-a, hi-lo, g, pans.get(k) or 0, None))
            elif isolated:
                if g:
                    x[lo - a : hi - a] += balanced(g, pans.get(k), x.shape[1]) * st[lo - off : hi - off]
            elif g != 1.0 or pans.get(k):
                g = balanced(g, pans.get(k), x.shape[1])
                x[lo - a : hi - a] -= (1.0 - g) * st[lo - off : hi - off]
        if native:
            x = tone.native.mix(x, bool(isolated or silent), tracks)
        if (not original and self.suppress_lead and (lead := self.lead) is not None and "guitar" in stems
                and lead[2] is stems["guitar"][0] and (not solo or "guitar" in solo)):
            st, off, _guitar = lead
            gain = gains.get("guitar", 1.0)
            lo, hi = max(a, off), min(b, off + len(st))
            if gain and lo < hi:
                gain = balanced(gain, pans.get('guitar'), x.shape[1])
                eq = curves.get("guitar")
                segment = filtered(st, self.sr, eq, lo-off, hi-off) if eq else st[lo-off:hi-off]
                x[lo - a:hi - a] -= gain * segment
        return x

    def _click_gain(self, solo, channels, gains=None):
        if solo and "click" not in solo:
            return None
        level = (self.gains if gains is None else gains).get("click", 1.)
        return balanced(level, self.click_pan, channels) if level else None

    def _meter_click(self, peak, gain):
        if peak:
            left, right = gain if isinstance(gain, np.ndarray) else (gain, gain)
            self.click_peak = (max(self.click_peak[0], peak * left), max(self.click_peak[1], peak * right))

    def _fill(self, out, frames, timing, status):
        started = time.perf_counter()
        dac = time.monotonic() + timing.outputBufferDacTime - timing.currentTime if timing is not None else None
        with self._fill_lock:
            self._fill_block(out, frames, status, dac)
        audio_devices.monitor.measure(started, frames, self.sr, status)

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
                routing = self.routing
                original = self.original
                gain = self._click_gain(set() if original else routing[1], out.shape[1], routing[0])
                if gain is not None and size:
                    samples = intro[cursor:cursor + size]
                    out[n:n + size] = gain * samples[:, None]
                    self._meter_click(float(np.max(np.abs(samples))), gain)
                if self._last_routing is not None and (routing != self._last_routing or original != self._last_original):
                    levels, selected = self._last_routing
                    old_gain = self._click_gain(set() if self._last_original else selected, out.shape[1], levels)
                    length = min(size, max(2, int(self.sr * .006)))
                    fade = np.linspace(0., 1., length, dtype=np.float32)[:, None]
                    out[n:n + length] *= fade
                    if old_gain is not None:
                        out[n:n + length] += intro[cursor:cursor + length, None] * old_gain * (1 - fade)
                self._last_routing, self._last_original = routing, original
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
        if tone.native is not None and x.dtype == np.float32:
            if x.size:
                left, right, bad = tone.native.finish(x, self.volume)
                self.master_peak = left, right
                self.bad += bad
            return
        x *= self.volume
        if not np.isfinite(x).all():  # one NaN makes Core Audio click and fall silent for the rest of the stream
            self.bad += 1
            np.nan_to_num(x, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
        if x.size:
            self.master_peak = stereo_peak(x)
        np.clip(x, -1.0, 1.0, out=x)

    @property
    def disconnected(self):
        if self.stream is None:
            return False
        try:
            return not self.stream.active
        except audio_devices.driver().PortAudioError:
            return True

    @property
    def finished(self):
        return self.rendered and not getattr(self.stream, "draining", False)

    @property
    def rendered(self):
        adapter = self.output_adapter
        return self.done and (adapter is None or adapter.converter is None
                              or (adapter.drained and not len(adapter.pending)))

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
        self.output_adapter = None
        with self._transport_lock:
            self._clear_windows()
            self._source_clock = self._fade = None
            self._audible_blocks.clear()
