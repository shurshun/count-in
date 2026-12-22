"""Studio mix. A take is an extra input, never a stem to subtract from the song."""
from dataclasses import dataclass, field
import numpy as np

from .core.stems import balanced
from .core import render, tone
from .player import Player, stereo_peak


@dataclass
class TakeChannel:
    level: float = 1.
    pan: int = 0
    muted: bool = False
    solo: bool = False
    peak: tuple = (0., 0.)
    spread: int = 0  # Temporary Wet pan for Record playback. Keep both manual pans intact.


@dataclass
class ReampScene:
    """Local audition switches never overwrite the song's saved mixer."""
    backing: TakeChannel = field(default_factory=TakeChannel)
    reference: TakeChannel = field(default_factory=TakeChannel)
    compare: str = "mine"
    accompaniment: str = "minus"
    correction: float = 1.
    vocal_eq: tuple = ()

    def audible(self, index, mine):
        channels = self.backing, self.reference, mine
        if channels[index].muted:
            return False
        if any(c.solo for c in channels):
            return channels[index].solo
        if index == 0:
            return self.accompaniment in ("mix", "minus")
        return self.compare in ("both", "original" if index == 1 else "mine")


class LiveMix:
    """Keep the stretched tracks, reading current mixer controls for each block."""
    def __init__(self, source, channel, rate, base, stems, *, intro=0, repeat_count=False, lead=None):
        self.source, self.channel = source, channel
        self.renderer = Player()
        self.renderer.sr = rate
        self.renderer.lead = lead
        self.stems = stems.copy()
        self.scene = None
        self.pulse = self.stems.pop("pulse", (None, 0))[0]
        self.click = self.stems.pop("click", (None, 0))[0]
        self.base = base if self.click is None or isinstance(base, render.Preroll) else base-self.click
        self.intro, self.repeat_count = intro, repeat_count
        self.cursor = 0
        self.with_mix = True
        self.previous = None
        self.reference_pan = None
        self.export_eq = None

    def prime(self, start, loop):
        """Prepare the backing EQ before opening the duplex stream. No DI or Wet is consumed."""
        r = self.renderer
        r.src = self.base, self.stems
        if loop:
            r.loop = (0 if self.repeat_count else self.intro, len(self.base))
        if self.source.eq or self.source.eq_preview or (self.scene and self.scene.vocal_eq):
            self.backing(start, min(128, len(self.base)-start))
            self.cursor = 0

    @property
    def pans(self):
        if self.channel.spread:
            return {**self.source.pans, "guitar": -self.channel.spread}
        return self.source.pans

    @property
    def guitar_pan(self):
        return self.channel.spread or self.channel.pan

    def backing(self, start, count):
        r, source = self.renderer, self.source
        r.routing = source.routing
        r.pans, r.click_pan = self.pans, source.click_pan
        r.original, r.suppress_lead = source.original, source.suppress_lead
        r.eq = {} if self.export_eq is False else source.eq
        r.eq_preview = source.eq_preview if self.export_eq is None else None
        if self.export_eq is not None:
            r.original = False
        solo = set() if r.original else r.solo
        if self.scene is None and (not self.with_mix or (self.channel.solo and not solo)):
            self.cursor = 0
            return np.zeros((count, self.base.shape[1]), np.float32)
        # A multi-pass recording stores only one copy of each stretched stem.
        n = len(self.base)
        at = 0 if self.repeat_count else self.intro
        if start >= n:
            start = at + (start-at) % (n-at)
        if start+count > n:
            return np.concatenate((self.backing(start, n-start), self.backing(at, count-n+start)))
        if self.scene is not None:
            if self.export_eq is not None and count > 65536:
                result = np.empty((count, self.base.shape[1]), np.float32)
                for i in range(0, count, 65536):
                    result[i:i+65536] = self._reamp(start+i, min(65536, count-i))
                return result
            return self._reamp(start, count)
        if solo == {"click"}:
            result = np.zeros((count, self.base.shape[1]), np.float32)
        elif self.export_eq is not None:
            result = np.empty((count, self.base.shape[1]), np.float32)
            for i in range(0, count, 65536):
                end = min(i+65536, count)
                result[i:end] = r._segment(self.base, self.stems, start+i, start+end, ())
        else:
            result = r._segment(self.base, self.stems, start, start+count, ())
        if self.click is not None:
            gain = r._click_gain(solo, result.shape[1])
            if gain is not None:
                block = self.click[start:start+count]
                result[:len(block)] += block*gain
        self.cursor = start+count
        return result

    def _reamp(self, start, count):
        scene, r = self.scene, self.renderer
        stop = start+count
        out = np.zeros((count, self.base.shape[1]), np.float32)
        guitar = self.stems.get("guitar")
        r.original = False
        # Subtract the raw reference exactly once, including the unclassified residual
        # in Backing. The reference is a separate, uncoloured listening path.
        r.routing = ({**self.source.gains, "guitar": 0.}, self.source.solo)
        if scene.vocal_eq and self.export_eq is not False:
            r.eq = {**r.eq, "vocals": scene.vocal_eq}
        if scene.audible(0, self.channel) and not (r.solo and r.solo <= {"click", "guitar"}):
            music = r._segment(self.base, self.stems, start, stop, ())
            out += music * balanced(scene.backing.level, scene.backing.pan, out.shape[1])
        if guitar and scene.audible(1, self.channel):
            data, off = guitar
            lo, hi = max(start, off), min(stop, off+len(data))
            if hi > lo:
                pan = scene.reference.pan
                gain = balanced(scene.reference.level, pan, out.shape[1])
                # Ramp the reference over the same block as the take when swapping sides.
                if self.reference_pan is not None and pan != self.reference_pan and hi-lo > 1:
                    old = balanced(scene.reference.level, self.reference_pan, out.shape[1])
                    gain = np.linspace(old, gain, hi-lo, dtype=np.float32).reshape(hi-lo, -1)
                self.reference_pan = pan
                out[lo-start:hi-start] += data[lo-off:hi-off]*gain
        else:
            self.reference_pan = None
        if scene.accompaniment == "click" and self.pulse is not None and not any(
                c.solo for c in (scene.backing, scene.reference, self.channel)):
            hi = min(stop, len(self.pulse))
            if hi > start:
                gain = r._click_gain(set(), out.shape[1])
                if gain is not None:
                    out[:hi-start] += self.pulse[start:hi]*gain
        self.cursor = stop
        return out

    def mine_audible(self):
        if self.scene is not None:
            return self.scene.audible(2, self.channel)
        original = self.export_eq is None and self.source.original
        return not self.channel.muted and (self.channel.solo or not self.with_mix or original or not self.source.solo)

    def levels(self):
        # Metering runs on the UI timer rather than in PortAudio.
        if not self.cursor or not self.with_mix:
            return {}
        r = self.renderer
        solo = set() if r.original else r.solo
        scene = self.scene
        peaks = {}
        if scene is not None:
            if scene.audible(1, self.channel) and "guitar" in self.stems:
                data, offset = self.stems["guitar"]
                end = self.cursor - offset
                if 0 < end <= len(data):
                    ref = scene.reference
                    peaks["guitar"] = stereo_peak(data[max(0, end-2048):end] *
                                                  balanced(ref.level, ref.pan, data.shape[1]))
            if not scene.audible(0, self.channel):
                if scene.accompaniment == "click" and self.pulse is not None and not any(
                        c.solo for c in (scene.backing, scene.reference, self.channel)):
                    gain = r._click_gain(set(), self.pulse.shape[1])
                    if gain is not None and self.cursor <= len(self.pulse):
                        peaks["click"] = stereo_peak(self.pulse[max(0,self.cursor-2048):self.cursor]*gain)
                return peaks
        elif self.channel.solo and not solo:
            return {}
        sources = self.stems
        if scene is None and self.click is not None:
            sources = {**sources, "click": (self.click, 0)}
        for key, (part, offset) in sources.items():
            end = self.cursor-offset
            if not 0 < end <= len(part):
                continue
            gain = 1. if r.original and key != "click" else r.gains.get(key, 1.)
            if gain and (not solo or key in solo):
                pan = r.click_pan if key == "click" else r.pans.get(key)
                level = balanced(gain, None if r.original and key != "click" else pan, part.shape[1])
                if scene is not None:
                    level = level * balanced(scene.backing.level, scene.backing.pan, part.shape[1])
                peaks[key] = stereo_peak(part[max(0,end-2048):end]*level)
        return peaks

    def guitar(self, samples):
        c = self.channel
        gain = c.level if self.mine_audible() else 0.
        if self.scene is not None and self.export_eq is not False:
            gain *= self.scene.correction
        pan = self.guitar_pan
        levels = (gain*min(1., 1.-pan/100), gain*min(1., 1.+pan/100))
        if tone.native is not None and samples.dtype == np.float32 and samples.shape[1] in (1, 2):
            data, c.peak = tone.native.guitar(samples, None if self.previous is None else tuple(self.previous), levels)
            self.previous = levels
            return data
        target = np.array(levels, np.float32)
        if self.previous is not None and (target != self.previous).any():
            data = samples*np.linspace(self.previous, target, len(samples), dtype=np.float32)
        else:
            data = samples*target
        self.previous = target
        c.peak = stereo_peak(data)
        return data


class TakePlayer(Player):
    """Render both sources from the same position through a single output stream."""
    voice = (False, None)
    _previous_voice = None

    wet_only = False

    def signal(self, take, wet):
        if self.wet_only:
            return take
        return take[:, 1:] if wet else take[:, :1]

    def _voice_samples(self, take, voice):
        wet, processor = voice
        samples = self.signal(take, wet)
        return processor(samples) if processor else samples

    def select_voice(self, wet, processor, *, initial=False):
        # Publish channel selection and its matching filter together between audio blocks.
        if initial:
            self._previous_voice = None
        self.voice = wet, processor
        if self._control:
            self._control.publish()

    def _segment(self, base, stems, a, b, ticks):
        mix, take = stems["studio"]
        voice, previous = self.voice, self._previous_voice
        samples = self._voice_samples(take[a:b], voice)
        if previous is not None and previous[0] != voice[0] and b > a:
            # Blend the same frames of the two recordings, leaving the backing untouched.
            size = min(b-a, max(2, round(self.sr*.003)))
            old = self._voice_samples(take[a:a+size], previous)
            fade = np.linspace(0., 1., size, dtype=np.float32)[:, None]
            blended = old*(1.-fade) + samples[:size]*fade
            samples = np.broadcast_to(samples, (len(samples), blended.shape[1])).copy()
            samples[:size] = blended
        self._previous_voice = voice
        return np.clip(mix.backing(a, b-a) + mix.guitar(samples), -1., 1.)


def strip(w, channel, volume, eq):
    """Use the regular mixer controls without adding a take to song settings or stem export."""
    from PySide6.QtWidgets import QLabel, QPushButton
    from PySide6.QtCore import Qt
    from . import practice_view
    from .editor_controls import Fader, GainLabel, Meter, channel_strip
    from .gui import MixButton, MUTE, keep
    from .i18n import _

    name = _("Моя гитара")
    fader = Fader(name, MUTE, volume.maximum())
    label = GainLabel(fader, 59)
    meter = Meter()
    meter.setAccessibleName(name)
    mute = MixButton("M", objectName="mute", checkable=True, accessibleName=_("Убрать мою гитару"))
    solo = MixButton("S", objectName="solo", checkable=True, accessibleName=_("Соло: {part}", part=name))
    for button in (mute, solo):
        button.setToolTip(button.accessibleName())
        button.setFocusPolicy(Qt.TabFocus)
    pan = practice_view.Pan(name)
    mini = practice_view.StemWave()
    mini.hide()
    symbol = QLabel("●", alignment=Qt.AlignCenter)
    symbol.setStyleSheet("color:#54bcff;background:rgba(84,188,255,.15);border-radius:6px")
    row = channel_strip(name, fader, meter, label, mute, solo, symbol, pan, mini)
    title = row.findChild(QLabel, "channelTitle")
    title.setFixedWidth(max(72, title.fontMetrics().horizontalAdvance(name)+4))
    row.layout().addWidget(QPushButton("EQ", objectName="small", clicked=eq.open_editor,
                                      toolTip=eq.edit.toolTip()))
    w.take_strips.addWidget(row, 1)
    row.setToolTip(_("Громкость и панорама Wet доступны при мониторинге через Count-In."))
    row.hide()
    row.controls = mute, solo, pan
    previous = 0
    bottomed = False

    def level(value):
        nonlocal previous, bottomed
        channel.level = keep(value)
        if value == MUTE:
            bottomed = True
            mute.setChecked(True)
        else:
            if bottomed:
                bottomed = False
                mute.setChecked(False)
            previous = value
        fader.show_level(mute.isChecked(), label, meter)
        volume.setValue(value)

    def toggle(is_solo, enabled):
        if enabled:
            (mute if is_solo else solo).setChecked(False)
        elif not is_solo and fader.value() == MUTE:
            fader.setValue(previous)
        channel.muted = mute.isChecked()
        channel.solo = solo.isChecked()
        fader.show_level(channel.muted, label, meter)
        w._dim_channels()

    def exclusive(is_solo):
        w._set_switches(set() if is_solo else set(w.parts))
        mute.setChecked(False)
        solo.setChecked(is_solo)

    def reset():
        mute.setChecked(False)
        solo.setChecked(False)

    mute.toggled.connect(lambda on: toggle(False, on))
    solo.toggled.connect(lambda on: toggle(True, on))
    solo.shifted.connect(lambda: exclusive(True))
    mute.shifted.connect(lambda: exclusive(False))
    pan.valueChanged.connect(lambda v: setattr(channel, "pan", v))
    volume.setMinimum(MUTE)
    volume.setSpecialValueText("−∞")
    volume.valueChanged.connect(fader.setValue)
    fader.valueChanged.connect(level)
    level(0)

    def exclusive_other(is_solo):
        solo.setChecked(False)
        if not is_solo:
            mute.setChecked(True)

    return row, meter, reset, exclusive_other
