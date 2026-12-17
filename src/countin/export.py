import numpy as np
from dataclasses import replace
from pathlib import Path
from .core.tone import MIX, apply_curve, mix_eq
from tempfile import TemporaryDirectory
from .core import io, render as rd, tempo, zones as zn
from .i18n import _
from .jobs import Job
from .loop_audio import (
    clicks_for, count_pattern, edit_clock, edited_clicks, edited_downbeat, song_clicks_for,
    song_grid_beats,
)
from .preview import _thin_lead
from .separation import _covers, _stems, backing_mix
from .session import Settings, Track


def source_revision(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def find_zones(t: Track, pcm: np.ndarray, sr: int, st: dict[str, np.ndarray] | None, s: Settings,
               backing: np.ndarray | None = None) -> list[zn.Zone]:
    """Pauses: bars that go quiet once the turned-down stems are taken out (backing, when already made)."""
    if backing is None:
        backing = backing_mix(pcm, st, s.levels) if s.levels and st else pcm
    return zn.zones_from(zn.quiet_bars(backing, sr, t.bars, t.ref_db, s.threshold))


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
    return io.decode(t.path)


def save_job(job: Job, t: Track, s: Settings, cached, span=None, destination: Path | None = None,
             source=None, lead=None):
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
    if s.eq:
        mix, part = mix_eq(mix, part, sr, s.eq, job.check_cancel)
    if s.levels or s.pans:
        mix = backing_mix(mix, part, s.levels, s.pans)
    if t.extra is not None and len(t.extra) == len(pcm):
        mix = mix + t.extra[i:j]
    if curve := s.eq.get(MIX):
        mix = apply_curve(mix, sr, curve, job.check_cancel)
    job.report(_("{name}: запись", name=t.path.name))
    if s.speed != 1.0 or s.semis:
        job.report(_("{name}: замедление", name=t.path.name))
    if s.click_pan and not s.split and mix.shape[1] == 1:
        # Panning a click requires two output channels even for a mono recording.
        mix = np.repeat(mix, 2, axis=1)
    click_mix = dict(volume_db=s.click_bus_db, click_pan=0 if s.split else s.click_pan)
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
    out = destination or target_path(t.path, s, info)
    out.parent.mkdir(parents=True, exist_ok=True)
    pcm_out = r.pcm
    if s.split:  # stage mix: the click alone on the left, the music in mono on the right
        pcm_out = np.stack([r.click, (r.pcm - r.click[:, None]).mean(axis=1)], axis=1)
    if s.normalize:
        pcm_out = rd.normalize(pcm_out, info.sr)
    if out.resolve() == t.path.resolve() or (out.exists() and out.samefile(t.path)):
        raise ValueError(_("Выберите имя, отличное от исходного файла."))
    with TemporaryDirectory(dir=out.parent, prefix=".count-in-export-") as tmp:
        staged = Path(tmp) / out.name
        io.encode(pcm_out, info, staged, tags_from=t.path)
        job.report(_("Сохраняю готовый файл"))
        staged.replace(out)
    return t, out, full, r.clipped


def multitrack_dir(song: Path, s: Settings, info: io.AudioInfo) -> Path:
    """The folder of a multitrack export, where the backing track would go."""
    out = target_path(song, s, info)
    tag = (f"_{round(s.speed * 100)}pct" if s.speed != 1.0 else "") + (f"_{s.semis:+g}st" if s.semis else "")
    return out.parent / f"{song.stem}_multitrack{tag}"


def export_job(job: Job, t: Track, s: Settings, cached, what: dict, source=None, lead=None):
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
    folder = multitrack_dir(t.path, s, info)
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
    with daw.staged_export(folder) as stage:
        for name, x in zip(tracks, daw.place(list(tracks.values()), info.sr, g, s.speed, s.semis, clock=clock)):
            job.report(_("{name}: запись", name=f"{name}.wav"))
            daw.write_wav(stage / f"{name}.wav", x, info.sr)
        if what.get("clickwav"):
            start, end, speed = (clock.output_at(g.start), clock.length, 1.0) if clock else (g.start, t.duration, s.speed)
            n = round(max(end - start, 0) / speed * info.sr) + info.sr
            click = rd.click_track(clicks, info.sr, start, n, volume_db=s.click_bus_db, speed=speed)[:, None]
            if s.click_pan:
                click = click * stems.balanced(1., s.click_pan, 2)
            daw.write_wav(stage / "click.wav", click, info.sr)
        if what["click"]:
            daw.write_clicks(stage / "click.mid", g, clicks, s.meter, 1.0 if clock else s.speed, clock=clock)
        if what["tempo"]:
            daw.write_tempo(stage / "tempo.mid", g, s.meter, 1.0 if clock else s.speed, markers, clock=clock)
    return t, folder, full, 0
