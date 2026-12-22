"""Control side of the PortAudio stream. No Python object crosses into render."""
import logging
import numpy as np
from PySide6.QtCore import QCoreApplication, QThread, QTimer

from .core import render, tone
from .core.stems import balanced
from .separation import PART_NAMES


def stereo(gain, pan=0, channels=2):
    v = balanced(gain, pan, channels)
    return tuple(v) if isinstance(v, np.ndarray) else (v, v)


def impulse(rate, curve):
    if not curve:
        return None
    h = tone.impulse(rate, tuple(curve)) if isinstance(curve[0], tuple) else tone.kernel(rate, tuple(curve))
    return h, len(h)//2


def causal(processor):
    if processor is None:
        return None
    h = np.fft.irfft(processor.transfer[:, 0])[:processor.size//2]
    return h, len(h)-1


def settings(source):
    return (repr(source.routing), repr(source.pans), source.original, source.suppress_lead,
            repr(source.eq_preview or source.eq), source.click_pan, source.preview_gain, id(source.lead))


def channel_key(c):
    return c.level, c.pan, c.solo, c.muted


def mix_key(bus):
    if bus is None:
        return None
    scene = bus.scene
    return (id(bus), settings(bus.source), channel_key(bus.channel), bus.channel.spread, bus.with_mix,
            scene and (channel_key(scene.backing), channel_key(scene.reference), scene.compare,
                       scene.accompaniment, scene.correction, scene.vocal_eq))


class Control:
    """Publish immutable snapshots only on change. Polling can stall indefinitely
    without starving the device. Recording is committed to a Rust-owned tape.
    """
    def __init__(self, owner, ports, *, player=None, capture=None):
        self.owner, self.ports = owner, ports
        self.player, self.cap = player, capture
        self.clips = {}
        self.tapes = {}
        self.timer = self.key = self.anchor = None
        self.serial = 1
        self.stats = (0,)*6
        self.bus = None
        self.closed = False

    def clip(self, data):
        if isinstance(data, render.StreamTrack):
            return data.clip()
        x = np.asarray(data)
        key = (x.ctypes.data, x.strides, x.shape, x.dtype)
        if key not in self.clips:
            # Keep the source alive to prevent address reuse until eviction.
            self.clips[key] = x, tone.native.Clip(np.asarray(x if x.ndim == 2 else x[:, None], np.float32))
        self.used.add(key)
        return self.clips[key][1]

    def tape(self, name, data):
        if data is None:
            self.tapes.pop(name, None)
            return None
        if name not in self.tapes or self.tapes[name][0] is not data:
            x = data.reshape(len(data), -1)
            self.tapes[name] = [data, tone.native.Tape(*x.shape), x, 0]
        return self.tapes[name][1]

    def music(self, base, stems, source, rate, factor=1., bus=None):
        channels = base.shape[1]
        scene = bus and bus.scene
        curves, listen = source.eq_preview or (source.eq, None)
        gains, selected = source.routing
        original = source.original and not scene
        solo = set() if original else selected & stems.keys()
        backing = stereo(factor * (1. if bus else source.preview_gain))
        click = stereo(gains.get("click", 1.) if not listen and (not solo or "click" in solo) else 0.,
                       source.click_pan, channels)
        audible = True
        pans = bus.pans if bus else source.pans
        if bus:
            r = bus.renderer
            r.original, r.routing, r.pans, r.click_pan = original, source.routing, pans, source.click_pan
            if scene:
                gains = {**gains, "guitar": 0.}
                r.routing = gains, selected
                if scene.vocal_eq and not source.eq_preview:
                    curves = {**curves, "vocals": scene.vocal_eq}
                audible = scene.audible(0, bus.channel) and not (selected and selected <= {"click", "guitar"})
                backing = stereo(scene.backing.level*factor, scene.backing.pan, channels)
            else:
                audible = bus.with_mix and (original or not bus.channel.solo or bool(selected))
                if audible and bus.click is not None and (original or not selected or "click" in selected):
                    click = stereo(gains.get("click", 1.)*factor, source.click_pan, channels)
        repeat = bus.intro if bus and not bus.repeat_count else 0
        plan = tone.native.MixPlan(len(base), repeat, backing, click)

        def lane(data, offset, level, curve=None, subtract=False):
            plan.add("music", self.clip(data), offset, level, subtract, impulse(rate, curve))

        if scene:
            if "guitar" in stems and scene.audible(1, bus.channel):
                data, off = stems["guitar"]
                plan.add("post", self.clip(data), off, stereo(scene.reference.level*factor, scene.reference.pan, channels))
            if (scene.accompaniment == "click" and bus.pulse is not None
                    and not any(c.solo for c in (scene.backing, scene.reference, bus.channel))):
                plan.add("post", self.clip(bus.pulse), 0, stereo(gains.get("click", 1.)*factor, source.click_pan, channels))
        elif bus and audible and bus.click is not None and (original or not selected or "click" in selected):
            if len(bus.click):
                plan.add("post", self.clip(bus.click), 0, click)
        if not audible or (bus and not scene and not original and selected == {"click"}):
            return plan
        if listen and listen != tone.MIX:
            if listen in stems:
                data, off = stems[listen]
                lane(data, off, (1., 1.), curves[listen])
            return plan

        silent = not original and all(gains.get(k, 1.) == 0 for k in PART_NAMES)
        isolated = bool(solo and not PART_NAMES <= solo)
        if not silent and not isolated:
            if isinstance(base, render.Preroll):
                lane(base.song, base.pad, (1., 1.))
            else:
                lane(base, 0, (1., 1.))
        for name, (data, off) in stems.items():
            if isinstance(data, render.ClickBus):
                for events, _, _ in data.lanes:
                    for at, hit in events:
                        plan.hit(at+off, self.clip(hit), False)
                continue
            if silent or (isolated and name not in solo) or (original and name != "click"):
                continue
            g = gains.get(name, 1.)
            pan = pans.get(name)
            curve = curves.get(name) if g and not original else None
            level = stereo(g, pan, channels)
            if isolated or g != 1. or pan or curve:
                lane(data, off, level, curve, not isolated)
            lead = bus.renderer.lead if bus else source.lead
            if (name == "guitar" and g and source.suppress_lead and not original and lead
                    and lead[2] is data and (not solo or name in solo)):
                lane(lead[0], lead[1], tuple(-v for v in level), curve)
        if not original and curves.get(tone.MIX):
            plan.master(impulse(rate, curves[tone.MIX])[0])
        return plan

    def studio(self, bus, rate, factor):
        plan = self.music(bus.base, bus.stems, bus.source, rate, factor, bus)
        gain = bus.channel.level if bus.mine_audible() else 0.
        if bus.scene:
            gain *= bus.scene.correction
        return plan, stereo(gain, bus.guitar_pan)

    def playback(self, p):
        base, stems = p.src
        if "studio" in stems:
            self.bus, take = stems["studio"]
            plan, gain = self.studio(self.bus, p.sr, 1.)
            wet, processor = p.voice
            plan.add("guitar", self.clip(p.signal(take, wet)), 0, gain, kernel=causal(processor))
        else:
            plan = self.music(base, stems, p, p.sr)
        if p.loop_intro is not None and len(p.loop_intro):
            plan.intro(self.clip(p.loop_intro))
        for at, hit in p.ticks:
            plan.hit(at, self.clip(hit), True)
        if p.periodic:
            first, period, hit = p.periodic
            plan.pulse(first, period, self.clip(hit))
        self.owner.publish(plan, len(base), p.sr, self.ports, p.volume,
                           transport=(self.serial, p.pos, p.frames_played, p.laps, p.loop_intro_pos is not None),
                           anchor=self.anchor, region=p.loop, single=p.single_lap)

    def recording(self, c):
        n = len(c.backing)
        self.bus = c.mix
        if c.mix:
            plan, gain = self.studio(c.mix, c.sr, c.headroom if c.with_mix else 0.)
        else:
            plan = tone.native.MixPlan(n, 0, stereo(float(c.with_mix)), (0., 0.))
            plan.add("music", self.clip(c.backing), 0, (1., 1.))
            gain = stereo(c.take_gain)
        reamp = c.dry is not None
        monitor = kernel = None
        if reamp:
            if c.wet:
                send = c.send_gain if not c.mix or c.mix.mine_audible() else 0.
                plan.add("send", self.clip(c.dry), 0, stereo(send), kernel=causal(c.di_processor))
                if c.monitor and c.inputs:
                    monitor = gain
                    if c.processor is not None:
                        kernel = causal(c.processor)[0]
            else:
                plan.add("guitar", self.clip(c.dry), 0, gain, kernel=causal(c.di_processor))
        probe = self.tape("probe", c.probe[1] if c.probe else None)
        self.owner.publish(plan, n, c.sr, c.outputs, c.volume, transport=(1, c.pos, 0, 0, False),
                           finish=True, ins=c.inputs, trim=c.trim, reamp=reamp, wet=reamp and c.wet,
                           repeat=c.repeat, wet_only=c.wet_only, tape=self.tape("take", c.input),
                           probe=(c.probe[0], probe) if probe else None, monitor=monitor, filter=kernel)

    def publish(self):
        p, c = self.player, self.cap
        if p is not None:
            bus = p.src[1].get("studio", (None,))[0]
            # Live click edits replace the immutable bus without seeking the transport.
            clicks = p.src[1].get("click", (None,))[0]
            key = (p._transport_revision, settings(p), p.volume, p.loop, id(p.loop_intro), p.single_lap,
                   clicks if isinstance(clicks, render.ClickBus) else None,
                   id(p.periodic), id(p.ticks), mix_key(bus), getattr(p, "voice", None))
        else:
            key = (c.volume, c.wet, c.monitor, c.repeat, c.send_gain, c.with_mix, c.take_gain, id(c.input),
                   id(c.probe), c.processor, c.di_processor, mix_key(c.mix))
        if key == self.key:
            return
        self.used = set()
        if p is not None:
            self.playback(p)
        else:
            self.recording(c)
        self.key = key
        for k in self.clips.keys() - self.used:
            del self.clips[k]

    def locate(self, anchor=None):
        self.serial += 1
        self.anchor = anchor
        self.publish()

    def poll(self):
        from .audio_devices import monitor
        self.owner.collect()
        stats = self.owner.stats()
        if stats[0] == self.stats[0]:
            return
        monitor.underruns += stats[2]-self.stats[2]
        monitor.drops += stats[3]-self.stats[3]
        monitor.cpu = self.owner.cpu()
        self.stats = stats
        values, peaks = self.owner.state()
        revision, pos, played, laps, done, intro, delay, origin, flags, dac, start = values
        if revision != self.serial:
            return
        p, c = self.player, self.cap
        if p is not None:
            p.pos, p.frames_played, p.laps, p.done = pos, played, laps, bool(done)
            p.loop_intro_pos = None if intro < 0 else intro
            p.master_peak, p.click_peak = tuple(peaks[2:4]), (peaks[6],)*2
            p.dry, p.bad = stats[2], stats[5]
            if p._source_clock is not None and dac:
                blocks = p._audible_blocks
                blocks.append((dac/1e9, max(0, pos-start)/p.sr, start/p.sr, p._source_clock, intro < 0))
                while len(blocks) > 8:
                    blocks.popleft()
            if p.eq_tap is not None and not self.bus and pos > 0:
                window = np.empty((8192, 2), np.float32)
                self.owner.spectrum(window)
                p.eq_tap.clear()
                p.eq_tap.append(window)
        else:
            for item in self.tapes.values():
                item[3] = item[1].read(item[3], item[2])
            c.pos, c.delay, c.origin = pos, delay, None if origin < 0 else origin
            c.overrun |= bool(stats[2] or stats[3])
            c.peaks = tuple(max(v, old*.94) for v, old in zip((peaks[0], peaks[1], max(peaks[2:4])), c.peaks))
            c.clipped = [bool(flags & (1 << i)) for i in range(3)]
        if self.bus:
            b = self.bus
            b.channel.peak = tuple(peaks[4:6])
            at = 0 if b.repeat_count else b.intro
            b.cursor = pos if pos <= len(b.base) else at + (pos-at) % (len(b.base)-at)

    def sync(self):
        try:
            self.poll()
            self.publish()
        except Exception:
            self.timer.stop()
            logging.getLogger("countin").exception("Could not update native transport")
            if self.player is not None:
                self.player.stop()

    def start(self):
        self.publish()
        render._live_streams.add(id(self))
        if self.player is not None:
            self.player._control = self
        if QCoreApplication.instance() and QThread.currentThread() == QCoreApplication.instance().thread():
            self.timer = QTimer(interval=12)
            self.timer.timeout.connect(self.sync)
            self.timer.start()

    def close(self):
        if self.closed:
            return
        self.closed = True
        render._live_streams.discard(id(self))
        if self.timer is not None:
            self.timer.stop()
            self.timer = None
        if self.player is not None and self.player._control is self:
            self.player._control = None
        self.poll()
        if self.player is not None and hasattr(self.owner, "intervals"):
            gaps, peak = self.owner.intervals()
            calls, late, underruns, drops, maximum, errors = self.stats
            logging.getLogger("countin").info(
                "Play audio engine=Rust calls=%d input_overflows=%d output_underflows=%d "
                "late=%d max_ms=%.3f errors=%d gap_2x=%d max_interval_ms=%.3f",
                calls, drops, underruns, late, maximum / 1e6, errors, gaps, peak / 1e6)
        self.clips.clear()
        self.tapes.clear()
