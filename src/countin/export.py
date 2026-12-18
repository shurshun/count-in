import numpy as np
from dataclasses import replace
from pathlib import Path
from .core.tone import MIX, apply_curve, mix_eq
from tempfile import TemporaryDirectory
from .core import io, render as rd, tempo, timeline, zones as zn
from .i18n import _
from .jobs import Job
from .loop_audio import (
    clicks_for, count_pattern, edit_clock, edited_clicks, edited_downbeat, song_clicks_for,
    song_grid_beats,
)
from .preview import _thin_lead
from .separation import PART_NAMES, _covers, _stems, backing_mix
from .session import Settings, Track


def source_revision(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def find_zones(t: Track, pcm: np.ndarray, sr: int, st: dict[str, np.ndarray] | None, s: Settings,
               backing: np.ndarray | None = None) -> list[zn.Zone]:
    """Pauses: bars that go quiet once the turned-down stems are taken out (backing, when already made)."""
    if backing is not None:
        return zn.zones_from(zn.quiet_bars(backing, sr, t.bars, t.ref_db, s.threshold))
    levels = backing_levels(pcm, sr, t.bars, t.ref_db, st, s.levels)
    return zn.zones_from(zn.quiet_from_levels(*levels, s.threshold))


def backing_levels(pcm, sr, bars, ref, stems, levels, check=None):
    if not stems or not levels:
        return zn.pause_levels(pcm, sr, bars, ref)

    def mixed(span):
        if check:
            check()
        return backing_mix(pcm[span], {k: v[span] for k, v in stems.items()}, levels)

    silent = all(levels.get(k) == -np.inf for k in PART_NAMES)
    subtract = [(pcm, 1.)] if silent else [(stems[k], 1 - 10 ** (db / 20)) for k, db in levels.items()]
    if check:
        check()
    return zn.pause_levels(pcm, sr, bars, ref, mix=mixed, subtract=subtract)


def export_zones(t, pcm, sr, st, s):
    if s.fill and t.bars and t.zones_key is None:
        found = find_zones(t, pcm, sr, st, s)
        kept = [z for z in t.zones or [] if z.kept]
        t.zones = zn.merge(kept, [z for z in found if not any(i in t.dismissed for i in range(z.first, z.last + 1))])


def target_path(song: Path, s: Settings, info: io.AudioInfo) -> Path:
    """Where the saved file goes: the output folder from the preferences, optionally Artist/Year - Album."""
    folder = s.out_root
    if folder and s.group:
        folder = io.organized_dir(folder, info.tags, *s.group)
    out = io.output_path(song, s.fmt or info.format, s.levels, folder, s.speed, s.semis)
    return out.with_name(f"{out.stem}_stage{out.suffix}") if s.split else out


def export_audio(t, source):
    if source is not None and t.info is not None and t.source_revision is not None:
        if t.source_revision != source_revision(t.path):
            raise ValueError(_("Исходный файл изменился. Откройте песню заново перед экспортом."))
        return source, t.info
    return io.decode(t.path, stereo_mix=bool(t.info and t.info.source_channels))


class FileMix:
    """Supply bounded blocks from the playback mixer. Only the file sink limits entire hits."""

    def __init__(self, song, parts, sr, clicks, s, check):
        from .native_audio import impulse, stereo

        dsp = rd.tone.native
        self.check = check
        self.channels = 2 if s.click_pan and not s.split else song.shape[1]
        self.stream = song if isinstance(song, rd.StreamTrack) else None
        self.pad, starts = rd.click_positions(clicks, sr)
        self.shape = (self.pad + len(song), 2 if s.split else self.channels)
        click = stereo(10 ** (s.click_bus_db/20), 0 if s.split else s.click_pan, self.channels)
        plan = dsp.MixPlan(self.shape[0], 0, (1., 1.), click)

        def clip(x):
            if isinstance(x, rd.StreamTrack):
                return x.batch.clip(x.lane)
            return dsp.Clip(x)

        silent = all(s.levels.get(k) == -np.inf for k in PART_NAMES)
        if not silent:
            plan.add("music", clip(song), self.pad, (1., 1.))
            for name, data in parts.items():
                gain = 10 ** (s.levels.get(name, 0.) / 20)
                pan = s.pans.get(name, 0)
                curve = s.eq.get(name) if gain else None
                if gain != 1 or pan or curve:
                    plan.add("music", clip(data), self.pad, stereo(gain, pan, self.channels),
                             True, impulse(sr, curve))
            if curve := s.eq.get(MIX):
                plan.master(impulse(sr, curve)[0])
        # ClickBus pools waveforms by voice and gain, even for a long metronome.
        hits = rd.ClickBus(zip(clicks, starts), sr)
        self.tail = 0
        samples = {}
        for events, _, tail in hits.lanes:
            self.tail = max(self.tail, tail)
            for at, hit in events:
                if id(hit) not in samples:
                    samples[id(hit)] = dsp.Clip(hit[:, None])
                plan.hit(at, samples[id(hit)], False)
        floor = 10 ** (-rd.LIMIT_DB / 20) if s.limit_click else 1.
        self.engine = dsp.Offline(plan, self.channels, s.split, rd.CEILING, floor)
        # Two nested, centred FIRs can each look one FFT hop past their radius.
        self.lookahead = 2 * (32768 + 1024) if s.eq else 0

    @property
    def clipped(self):
        return self.engine.clipped

    def __iter__(self):
        for start in range(0, self.shape[0], 65536):
            end = min(self.shape[0], start + 65536)
            if self.check:
                self.check()
            if self.stream is not None:
                needed = max(0, end - self.pad + self.tail + self.lookahead)
                rd._wait_stretch(self.stream.batch, min(len(self.stream), needed), self.check)
            yield self.engine.read(end - start)


def _file_mix(t, s, mix, parts, sr, clock, start, end, span, cached, memo, check):
    from .preview import audio_key, stretch_preview
    if span:
        a, b = clock.output_at(start), clock.output_at(end)
        if round(b*sr) <= round(a*sr):
            raise ValueError(_("В выделении нет аудио для экспорта."))
        entry = clock.source_at(a)
        sec = t.sections[tempo.index(t.sections, entry)] if t.sections else None
        meter, period = (sec.meter, sec.period) if sec else (s.meter, 60 / t.bpm)
        clicks = count_pattern(s, 0., period / clock.rate_at(entry), meter) if s.count_enabled else []
        origin = round(a*sr) / sr
        clicks.extend(replace(c, time=c.time-origin) for c in song_clicks_for(t, s, clock) if a <= c.time < b)
    elif clock:
        clicks = [c for c in edited_clicks(t, s, clock) if c.time < clock.length]
    else:
        clicks = [replace(c, time=c.time/s.speed) for c in clicks_for(t, s) if c.time < end]
    if not span and not clock and t.t0 >= end:
        raise ValueError(f"downbeat {t.t0:.3f} s is past the end of the song")
    if t.extra is not None and len(t.extra) == round(t.duration*sr):
        mix = mix + t.extra[round(start*sr):round(end*sr)]
        memo = None
    if s.pre_roll == "trim" and not span and not clock:
        cut = max(0, min(int(rd.leading_silence(mix, sr)*sr), int(t.t0*sr)))
        if cut:
            mix = mix[cut:]
            parts = {k:x[cut:] for k,x in parts.items()}
            clicks = [replace(c,time=c.time-cut/sr/s.speed) for c in clicks]
            start += cut/sr
            memo = None
    key = audio_key(mix, cached, t.extra, sr, 0, len(mix), s, t.edits, t.fade_key)
    if memo and not span and not s.suppress_lead and memo[0] == key:
        mix, parts = memo[1:3]
    else:
        mix, parts = timeline.fade_tracks(mix, parts, sr, round(start * sr), t.fades)
        if clock or s.speed != 1 or s.semis:
            mix, parts = stretch_preview(mix, dict(sorted(parts.items())), clock, sr, start, end,
                                         s.speed, s.semis, check, urgent=True, stream_at=0.)
    if s.pre_roll == "trim" and not span and clock:
        cut = min(int(rd.leading_silence(mix, sr)*sr), int(edited_downbeat(t, clock)*sr))
        if cut > 0:
            mix = mix[cut:]
            parts = {k:x[cut:] for k,x in parts.items()}
            clicks = [replace(c,time=c.time-cut/sr) for c in clicks]
    return FileMix(mix, parts, sr, clicks, s, check)


def save_job(job: Job, t: Track, s: Settings, cached, span=None, destination: Path | None = None,
             source=None, lead=None, memo=None):
    """Writes the track. Returns (track, saved path, (0, stems) when separated or None, clipped samples)."""
    job.report(_("{name}: чтение", name=t.path.name))
    pcm, info = export_audio(t, source)
    full, st = None, None
    if s.needs_stems:
        full = cached if _covers(cached, 0, len(pcm)) else (0, _stems(job, pcm, info.sr,
            _("{name}: разделение", name=t.path.name), song=t.path, info=info, stem_keys=t.stem_keys)[0])
        st = full[1]
    export_zones(t, pcm, info.sr, st, s)
    sr = info.sr
    clock = edit_clock(t, s, len(pcm) / sr) if span or t.edits else None
    start, end = (round(at * sr) / sr for at in span) if span else (0., len(pcm) / sr)
    i, j = round(start * sr), round(end * sr)
    part = {name: samples[i:j] for name, samples in st.items()} if span and st else st
    mix = pcm[i:j] if span else pcm
    if s.suppress_lead:
        from .core.lead_guitar import cached_lead

        guitar = st["guitar"]
        estimate = lead[1] if lead is not None and lead[0] is guitar else cached_lead(guitar, sr, job.check_cancel)
        mix, part = mix - estimate[i:j], {**part, "guitar": part["guitar"] - estimate[i:j]}
    if rd.tone.native is not None and mix.dtype == np.float32 and mix.shape[1] in (1, 2):
        job.report(_("{name}: запись", name=t.path.name))
        if part is None and _covers(cached, i, j) and cached[0] == 0 and (s.speed != 1 or s.semis):
            part = {k:v[i:j] for k,v in cached[1].items()}
        r = _file_mix(t, s, mix, part or {}, sr, clock, start, end, span, cached, memo,
                      getattr(job, "check_cancel", None))
        pcm_out = r
    else:
        if s.eq:
            mix, part = mix_eq(mix, part, sr, s.eq, job.check_cancel)
        if s.levels or s.pans:
            mix = backing_mix(mix, part, s.levels, s.pans)
        if t.extra is not None and len(t.extra) == len(pcm):
            mix = mix + t.extra[i:j]
        mix = timeline.faded(mix, sr, i, t.fades)
        if curve := s.eq.get(MIX):
            mix = apply_curve(mix, sr, curve, job.check_cancel)
        job.report(_("{name}: запись", name=t.path.name))
        if s.speed != 1.0 or s.semis:
            job.report(_("{name}: замедление", name=t.path.name))
        if s.click_pan and not s.split and mix.shape[1] == 1:
            # Panning a click requires two output channels even for a mono recording.
            mix = np.repeat(mix, 2, axis=1)
        click_mix = dict(limit_click=s.limit_click and not s.split, volume_db=s.click_bus_db, click_pan=0 if s.split else s.click_pan)
        if span:
            a, b = clock.output_at(start), clock.output_at(end)
            if round(b * sr) - round(a * sr) < 1:
                raise ValueError(_("В выделении нет аудио для экспорта."))
            entry = clock.source_at(a)
            section = t.sections[tempo.index(t.sections, entry)] if t.sections else None
            meter, period = (section.meter, section.period) if section else (s.meter, 60 / t.bpm)
            clicks = count_pattern(s, 0., period / clock.rate_at(entry), meter) if s.count_enabled else []
            origin = round(a * sr) / sr
            clicks.extend(replace(c, time=c.time - origin) for c in song_clicks_for(t, s, clock) if a <= c.time < b)
            mix, = clock.audio([mix], sr, start, end, s.semis)
            r = rd.render(mix, sr, clicks, 0., **click_mix)
        elif t.edits:
            mix, = clock.audio([mix], sr, 0, clock.duration, s.semis)
            r = rd.render(mix, sr, edited_clicks(t, s, clock), edited_downbeat(t, clock), s.pre_roll, **click_mix)
        else:
            r = rd.render(mix, sr, clicks_for(t, s), t.t0, s.pre_roll, speed=s.speed, semis=s.semis, **click_mix)
        pcm_out = r.pcm
        if s.split:  # stage mix: the click alone on the left, the music in mono on the right
            pcm_out = np.stack([r.click, (r.pcm - r.click[:, None]).mean(axis=1)], axis=1)
    out = destination or target_path(t.path, s, info)
    out.parent.mkdir(parents=True, exist_ok=True)
    if s.normalize:
        if isinstance(pcm_out, FileMix):
            data = np.empty(pcm_out.shape, np.float32)
            at = 0
            for block in pcm_out:
                data[at:at+len(block)] = block
                at += len(block)
            pcm_out = data
        pcm_out = rd.normalize(pcm_out, info.sr)
    if out.resolve() == t.path.resolve() or (out.exists() and out.samefile(t.path)):
        raise ValueError(_("Выберите имя, отличное от исходного файла."))
    with TemporaryDirectory(dir=out.parent, prefix=".count-in-export-") as tmp:
        staged = Path(tmp) / out.name
        io.encode(pcm_out, info, staged, tags_from=t.path, rate=s.output_rate, bits=s.output_bits, kbps=s.mp3_kbps)
        if hasattr(job, "check_cancel"):
            job.check_cancel()
        job.report(_("Сохраняю готовый файл"))
        staged.replace(out)
    return t, out, full, r.clipped


def multitrack_dir(song: Path, s: Settings, info: io.AudioInfo) -> Path:
    """The folder of a multitrack export, where the backing track would go."""
    out = target_path(song, s, info)
    tag = (f"_{round(s.speed * 100)}pct" if s.speed != 1.0 else "") + (f"_{s.semis:+g}st" if s.semis else "")
    return out.parent / f"{song.stem}_multitrack{tag}"


def export_job(job: Job, t: Track, s: Settings, cached, what: dict, source=None, lead=None, destination: Path | None = None):
    """Multitrack for a DAW in one folder: the parts (or the whole song) as WAV, the click grid and the tempo
    map as MIDI, all starting on bar 1. Parts come at full level; the whole song, when parts are off, has the
    turned-down parts taken out. Returns (track, folder, (0, stems) when separated or None, 0)."""
    from .core import daw, stems

    job.report(_("{name}: чтение", name=t.path.name))
    pcm, info = export_audio(t, source)
    full, st = None, None
    if what["parts"] or s.needs_stems:
        full = cached if _covers(cached, 0, len(pcm)) else (0, _stems(job, pcm, info.sr,
            _("{name}: разделение", name=t.path.name), song=t.path, info=info, stem_keys=t.stem_keys)[0])
        st = full[1]
    export_zones(t, pcm, info.sr, st, s)
    if s.suppress_lead:
        pcm, st = _thin_lead(job, pcm, st, info.sr, lead)
    clicks = clicks_for(t, s)
    clock = edit_clock(t, s, len(pcm) / info.sr) if t.edits else None
    audio_start = min(t.t0, rd.leading_silence(pcm, info.sr)) if s.pre_roll == "trim" else min(t.t0, 0.0)
    earliest = min([audio_start] + [c.time for c in clicks])
    markers = t.markers
    if clock:
        clicks = edited_clicks(t, s, clock)
        start_out = min([clock.output_at(audio_start)] + [c.time for c in clicks])
        start_source = clock.source_at(start_out)
        earliest = min(earliest, start_source)
        markers = [(clock.output_at(at), name) for at, name in markers if clock.contains(at)]
    g = daw.grid(song_grid_beats(t), t.bars, t.zones if s.fill else None, t.t0, 60.0 / t.bpm, s.meter,
                 earliest)
    folder = destination or multitrack_dir(t.path, s, info)
    pcm, st = timeline.fade_tracks(pcm, st, info.sr, 0, t.fades)
    if s.eq:
        pcm, st = mix_eq(pcm, st, info.sr, s.eq, job.check_cancel)
    backing = backing_mix(pcm, st, s.levels, s.pans) if st and (s.levels or s.pans) else pcm
    name = t.path.stem
    if what.get("clickwav") and name.casefold() == "click":
        name += "_backing"
    tracks = daw.parts(pcm, st) if what["parts"] else {name: backing}
    # The linear mix filter distributes over all music tracks, including "other".
    if curve := s.eq.get(MIX):
        for key in tracks:
            tracks[key] = apply_curve(tracks[key], info.sr, curve, job.check_cancel)
    job.report(_("Сборка дорожек"))
    def write_track(path, samples):
        if s.output_rate and s.output_rate != info.sr:
            import soxr
            samples = soxr.resample(samples, info.sr, s.output_rate)
        daw.write_wav(path, samples, s.output_rate or info.sr)

    with daw.staged_export(folder) as stage:
        for name, x in zip(tracks, daw.place(list(tracks.values()), info.sr, g, s.speed, s.semis, clock=clock)):
            job.report(_("{name}: запись", name=f"{name}.wav"))
            write_track(stage / f"{name}.wav", x)
        if what.get("clickwav"):
            start, end, speed = (clock.output_at(g.start), clock.length, 1.0) if clock else (g.start, t.duration, s.speed)
            n = round(max(end - start, 0) / speed * info.sr) + info.sr
            click = rd.click_track(clicks, info.sr, start, n, volume_db=s.click_bus_db, speed=speed)[:, None]
            if s.click_pan:
                click = click * stems.balanced(1., s.click_pan, 2)
            write_track(stage / "click.wav", click)
        if what["click"]:
            daw.write_clicks(stage / "click.mid", g, clicks, s.meter, 1.0 if clock else s.speed, clock=clock)
        if what["tempo"]:
            daw.write_tempo(stage / "tempo.mid", g, s.meter, 1.0 if clock else s.speed, markers, clock=clock)
    return t, folder, full, 0
