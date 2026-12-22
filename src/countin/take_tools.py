"""Non-destructive punch, comp and stereo double renders for aligned performances."""
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

import numpy as np
import soundfile as sf

from . import take_editor as editor
from .i18n import _


def combine(base, donor, left, right, rate, *, double=False, spread=100):
    if base.shape != donor.shape or not 0 <= left < right <= len(base):
        raise ValueError(_("Проверьте файл дубля"))
    if double:
        sources = np.column_stack((base.mean(axis=1), donor.mean(axis=1)))
        pan = min(1., max(-1., spread/100))
        return sources @ np.array([[1+pan, 1-pan], [1-pan, 1+pan]], dtype="f")*.5
    out = base.copy()
    out[left:right] = donor[left:right]
    edge = min((right-left)//2, round(rate*.005))
    if edge:
        fade = np.linspace(0,1,edge, dtype="f")[:, None]
        for span, gain in [(slice(left, left+edge), fade), (slice(right-edge, right), 1-fade)]:
            out[span] = base[span]*(1-gain) + donor[span]*gain
    return out


def read_aligned(path):
    from .takes import aligned
    audio, rate = sf.read(path, dtype="float32", always_2d=True)
    shift = int(editor.notes(path).get("shift", 0))
    if shift:
        audio = aligned(audio, -round(shift*rate/1000), len(audio))
    return audio, rate


def compose(job, base, donor, bounds, double=False, spread=100):
    speed, offset = editor.timing(base)
    if (base == donor or base.parent != donor.parent or editor.timing(donor) != (speed, offset)
            or editor.notes(base).get("timeline") != editor.notes(donor).get("timeline")):
        raise ValueError(_("Нужны разные дубли одного фрагмента с одинаковой скоростью."))
    x, sr = read_aligned(base)
    job.check_cancel()
    y, rate = read_aligned(donor)
    if sr != rate or editor.wet_only(base) != editor.wet_only(donor) or x.shape != y.shape:
        raise ValueError(_("Длина, входы и частота дублей должны совпадать."))
    if double and not editor.wet_only(base) and x.shape[1] > 1:
        x, y = x[:,1:], y[:,1:]
    data = combine(x, y, *bounds, sr, double=double, spread=spread)
    prefix = "take-wet" if double or editor.wet_only(base) else "take"
    job.check_cancel()
    with NamedTemporaryFile(dir=base.parent, suffix=".part", delete=False,
                            prefix=f"{prefix}-v2-{speed}-{round(offset*1e6)}-") as f:
        tmp = Path(f.name)
    try:
        sf.write(tmp, data, sr, format="WAV", subtype="FLOAT")
        path = tmp.with_suffix(".wav")
        editor.save_notes(path, timeline=editor.notes(base).get("timeline", {}),
                          sources=[base.name, donor.name], region=list(map(int,bounds)),
                          name="Double" if double else "Comp", spread=spread if double else None)
        tmp.replace(path)
        return path
    finally:
        tmp.unlink(missing_ok=True)


def batch(job, path, programs, config, route, gain, trim, bounds, completed=None):
    import rtmidi
    from .takes import open_session, save_take
    if not (route.wet and route.send and config.get("port")) or editor.wet_only(path):
        raise ValueError(_("Проверьте MIDI-выход, DI, Send и возврат Wet."))
    if not programs or len(programs)>16 or any(not 0<=n<=127 for n in programs):
        raise ValueError("PC 0…127")
    speed, offset = editor.timing(path)
    lo, hi = bounds
    audio, rate = read_aligned(path)
    dry = audio[lo:hi,0].copy()
    del audio
    music = np.zeros((len(dry),2), np.float32)
    port = rtmidi.MidiOut()
    port.open_port(port.get_ports().index(config["port"]))
    results = [] if completed is None else completed
    try:
        for program in programs:
            job.check_cancel()
            port.send_message([0xc0 + config["channel"]-1, program])
            job.cancelled.wait(.6)
            job.check_cancel()
            stream, cap = open_session(route, music, rate, 0., trim, (dry,rate), gain,
                                       configure=lambda c: c.capture_next())
            try:
                deadline = time.monotonic() + len(dry)/rate + 6
                while stream.active:
                    if hasattr(stream, "control"):
                        stream.control.poll()
                    job.check_cancel()
                    if time.monotonic() > deadline:
                        raise ValueError(_("Аудиопоток остановлен. Проверьте интерфейс."))
                    job.cancelled.wait(.02)
            finally:
                stream.close()
            job.check_cancel()
            if cap.overrun or cap.recorded != cap.lap or not np.any(cap.input):
                raise ValueError(_("Проверьте MIDI-выход, DI, Send и возврат Wet."))
            target = save_take(path.parent, cap, cap.sr, cap.lap, speed=speed, offset=offset+lo/rate)
            editor.save_notes(target, source=editor.notes(path).get("source",path.name),
                              timeline=editor.notes(path).get("timeline",{}), name=f"PC {program}",
                              chain=dict(pc=program, send_db=gain, route=asdict(route)))
            results.append(target)
    finally:
        port.close_port()
    return results
