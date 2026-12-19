"""The editable timeline uses source seconds across playback, persistence and MIDI conversion."""

import json
from dataclasses import replace
from pathlib import Path

import mido
import numpy as np
import pytest

from countin.core import daw, render, tempo, zones


@pytest.mark.parametrize("middle", [60., 240.])
def test_brief_octave_error_needs_a_return_to_the_original_clock(middle):
    beats = np.r_[np.arange(0., 8., .5), np.arange(8., 16., 60 / middle), np.arange(16., 24., .5)]
    sections = [tempo.Section(0., 120., "4/4", 0.),
                tempo.Section(8., middle, "4/4", 8., certain=False),
                tempo.Section(16., 120., "4/4", 16.)]
    proposed = tempo.refine(sections, beats, 24.)
    assert [s.bpm for s in proposed] == pytest.approx([120.] * len(proposed))
    grid = tempo.bars(proposed, beats, 0., 24.)
    assert [v for bar in grid for v in bar.beats] == pytest.approx(np.arange(0., 24., .5))
    for options in (dict(fixed=True), dict(meter_manual=True), dict(certain=True, meter_known=True)):
        explicit = [sections[0], replace(sections[1], **options), sections[2]]
        assert tempo.refine(explicit, beats, 24.) == explicit


def test_short_seams_and_repeated_half_steps_have_one_tick_per_pulse():
    base = tempo.Section(0., 120., "4/4", 0.)
    for at in (8.03, 8.25):
        sections = [base, replace(base, start=at, anchor=at)]
        beats = np.r_[np.arange(0., 8.1, .5), at, at + .5, np.arange(9., 16., .5)]
        grid = tempo.bars(sections, beats, 0., 16.)
        ticks = [t for b in grid for t in b.beats]
        assert min(np.diff(ticks)) > .38 and max(np.diff(ticks)) < .62
        assert all(b.start == b.beats[0] and b.end == c.start for b, c in zip(grid, grid[1:]))
        manual = [replace(s, fixed=True) for s in sections]
        assert at in [b.start for b in tempo.bars(manual, beats, 0., 16.)]


def test_drum_tempo_uses_whole_section_and_ignores_silence():
    sr = 8000
    samples = np.zeros((sr * 32, 1), dtype="float32")
    samples[::4000] = .8
    samples[12*sr:20*sr] = 0
    sections = [tempo.Section(0., 122., "4/4", 0.)]
    beats = np.arange(0., 32., .5)

    def drums(a, b):
        return samples[round(a*sr):round(b*sr)], sr

    assert tempo.refine(sections, beats, 32., drums)[0].bpm == pytest.approx(120., abs=.3)
    samples.fill(0.)
    assert tempo.refine(sections, beats, 32., drums) == sections


def test_grid_comparison_finds_drift_at_equal_bpm_without_overwriting():
    section = tempo.Section(0., 120., "4/4", 0., fixed=True)
    original = tempo.bars([section], [], 0., 30.)
    shifted = tempo.bars([replace(section, shift=.08)], [], 0., 30.)
    assert not tempo.grid_differences(original, original)
    assert tempo.grid_differences(shifted, original)[0][1:] == pytest.approx((120, 120, .08))
    assert shifted[0].start == .08 and original[0].start == 0


def test_comparison_matches_fallback_for_seams_ties_and_partial_windows(monkeypatch):
    native = tempo.tone.native
    if native is None:
        pytest.skip("Rust extension not built")
    original = tempo.bars([tempo.Section(0., 120., "4/4", 0.)], [], 0., 30.)
    changed = tempo.bars([tempo.Section(0., 120., "4/4", .25),
                          tempo.Section(10., 171., "4/4", 10.)], [], .25, 30.)
    actual = tempo.grid_differences(changed, original)
    assert actual and actual[0][3] == .25
    monkeypatch.setattr(tempo.tone, "native", None)
    assert actual == tempo.grid_differences(changed, original)


def test_whole_song_groups_pulses_and_only_identifies_supported_meter():
    beats = np.r_[np.arange(1, 17, .5), np.arange(17, 33, 2/3), np.arange(33, 49, 2/9)]
    downs = np.r_[np.arange(1, 17, 2.), np.arange(17, 33, 2.), np.arange(33, 49, 4/3)]
    sections = tempo.propose(beats, downs, 49, 1, "4/4")
    assert [s.meter for s in sections] == ["4/4", "3/4", "6/8"]
    assert [s.start for s in sections] == pytest.approx([0, 17, 33])
    assert [s.bpm for s in sections] == pytest.approx([120, 90, 90])
    two_pulses = tempo.propose(np.arange(0, 32, .5), np.arange(0, 32), 32, 0, "4/4")
    assert not any(s.meter_known for s in two_pulses)


def test_temporary_half_beat_fill_keeps_bar_15_in_phase_and_no_new_tempo_at_17():
    # Eighth notes in a fill, then a run of offbeats instead of quarter notes.
    p = 60 / 127.5
    slots = np.r_[np.arange(53), np.arange(53, 57.5, .5), np.arange(57.5, 75), np.arange(75, 96)]
    beats = slots * p + np.where(slots % 1, .004, 0)
    sections = [
        tempo.Section(0, 127.4, "4/4", 0., meter_known=True),
        tempo.Section(48*p, 122.1, "4/4", 48*p, certain=False),
        tempo.Section(63.5*p, 128.2, "4/4", 63.5*p),
    ]
    refined = tempo.refine(sections, beats, 96*p)
    assert len(refined) == 1
    assert refined[0].bpm == pytest.approx(127.5, abs=.02)
    grid = tempo.bars(refined, beats, 0., 96*p)
    assert grid[14].beats == pytest.approx(np.arange(56, 60) * p, abs=.005)
    assert grid[16].start == pytest.approx(64*p, abs=.005)
    assert [t for bar in grid for t in bar.beats] == pytest.approx(np.arange(96) * p, abs=.005)


def test_offbeat_run_across_automatic_section_seam_requires_return_and_consistent_evidence():
    beats = np.arange(80, dtype=float) * .5
    beats[24:48] -= .25
    beats[48:] -= .0025
    sections = [tempo.Section(0., 120., "4/4", 0.), tempo.Section(11.75, 120., "4/4", 11.75)]
    grid = tempo.bars(sections, beats, 0., 40.)
    assert [t for b in grid for t in b.beats] == pytest.approx(np.arange(80) * .5, abs=.003)
    assert all(b.start == b.beats[0] and b.end == c.start for b, c in zip(grid, grid[1:]))
    assert grid[-1].end == 40.
    assert tempo.bars(sections, beats[:45], 0., 22.)[6].start == 11.75
    for change in [dict(fixed=True), dict(meter_manual=True), dict(meter="3/4")]:
        manual = [sections[0], replace(sections[1], **change)]
        assert tempo.bars(manual, beats, 0., 40.)[6].start == 11.75
    beats[34] += .09
    assert tempo.bars(sections, beats, 0., 40.)[6].start == 11.75


def test_jitter_correction_requires_a_full_run_of_drum_attacks():
    sr = 8000
    pulses = np.arange(24) * .5
    detected = pulses.copy()
    detected[12] += .066
    sections = [tempo.Section(0., 120., "4/4", 0.)]
    audio = np.zeros((sr * 12, 1), dtype="float32")
    audio[::sr // 2] = .8

    def drums(a, b):
        return audio[round(a * sr):round(b * sr)], sr

    def clicks():
        return [t for b in tempo.bars(sections, detected, 0., 12., drums) for t in b.beats]

    assert clicks() == pytest.approx(pulses, abs=.004)
    audio[6 * sr] = 0.
    assert clicks() == pytest.approx(detected)


def test_refinement_keeps_tempo_meter_and_manual_boundaries():
    beats = np.r_[np.arange(0., 16., .5), np.arange(16., 64., .4)]
    sections = [
        tempo.Section(0., 120., "4/4", 0.),
        tempo.Section(16., 150., "4/4", 16.),
        tempo.Section(32., 150., "3/4", 32.),
        tempo.Section(44., 150., "3/4", 44., fixed=True),
        tempo.Section(56., 150., "3/4", 56., meter_manual=True),
    ]
    assert tempo.refine(sections, beats, 64.) == sections


def test_cached_drums_can_veto_a_merge_but_missing_or_silent_drums_cannot(tmp_path, monkeypatch):
    import soundfile as sf
    from countin.core import stemcache

    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path)
    folder = tmp_path / "cached"
    folder.mkdir()
    sr = 8000
    beats = np.arange(0., 16., .5)
    sections = [tempo.Section(t, 120., "4/4", t) for t in (0., 8.)]

    def drums(start, end):
        return stemcache.drum_excerpt({None: "cached"}, sr, 16*sr, start, end)

    assert len(tempo.refine(sections, beats, 16., drums)) == 1
    samples = np.zeros(16*sr, dtype="float32")
    samples[:8*sr:1000] = .5  # Sixteenths at 120 BPM, then silence.
    sf.write(folder / "drums.flac", samples, sr)
    assert len(tempo.refine(sections, beats, 16., drums)) == 1
    samples[8*sr::800] = .5  # A competing 150 BPM pulse in the second excerpt.
    sf.write(folder / "drums.flac", samples, sr)
    assert tempo.refine(sections, beats, 16., drums) == sections


@pytest.mark.parametrize("anchor", [0., 6.])
def test_automatic_grid_recovers_after_fill_but_ignores_single_offbeat(anchor):
    section = tempo.Section(0., 120., "4/4", anchor)
    beats = np.r_[0., .5, 1., 1.5, 1.75, 2., 2.24, 2.73, 3.23, 3.74, 4.24, 4.73, 5.23]
    if anchor:
        beats = 6 - beats[::-1]

    def times(detected):
        grid = tempo.bars([section], detected, 0., 6.1)
        return np.array([t for b in grid for t in b.beats])

    shifted = times(beats)
    if anchor:
        shifted = 6 - shifted[::-1]
    np.testing.assert_allclose(shifted[:10], [0., .5, 1., 1.5, 2., 2.73, 3.23, 3.74, 4.24, 4.73])
    np.testing.assert_allclose(times([0., .5, 1., 1.7, 2., 2.5, 3., 4., 6.]), np.arange(0, 6.1, .5))


def test_section_seam_uses_one_automatic_downbeat_and_keeps_manual_grids():
    a = tempo.Section(0., 120., "4/4", 0.)
    b = tempo.Section(2.002, 120., "4/4", 2.002)
    beats = np.arange(0., 4., .5)
    grid = tempo.bars([a, b], beats, 0., 4.)
    assert [bar.start for bar in grid] == [0., 2.002]
    assert grid[0].beats == [0., .5, 1., 1.5]
    assert grid[0].end == grid[1].start and grid[1].accent
    manual = [replace(s, fixed=True, meter_manual=True) for s in (a, b)]
    assert [bar.start for bar in tempo.bars(manual, beats, 0., 4.)] == [0., 2., 2.002]


def test_editing_a_tapped_span_preserves_adjacent_pulses_and_shift_is_local():
    evidence = np.arange(0, 24, .5)
    original = [tempo.Section(0, 120, "4/4", 0)]
    old = tempo.bars(original, evidence, 0, 24)
    split = tempo.split(original, 7.3, 24)
    assert tempo.bars(split, evidence, 0, 24) == old
    # Playback time is continuous across the loop seam. The source plays at 85%.
    taps = np.arange(7) * (60 / 90 / .85) + 7.75
    assert tempo.tapped_bpm(taps[:2], .85) is None
    bpm = tempo.tapped_bpm(taps, .85)
    assert bpm == pytest.approx(90)
    sections = tempo.edit_span(original, 8, 16, 24, bpm=bpm, grid=old)
    new = tempo.bars(sections, evidence, 0, 24)
    assert [x for b in new for x in b.beats if x < 8 or x >= 16] == pytest.approx(
        [x for x in evidence if x < 8 or x >= 16])
    assert [x for b in new for x in b.beats if 8 <= x < 16] == pytest.approx(np.arange(8, 16, 2/3))
    sections[1] = replace(sections[1], shift=.125)
    shifted = tempo.bars(sections, evidence, 0, 24)
    assert [x for b in shifted for x in b.beats if 8 <= x < 16] == pytest.approx(np.arange(8, 16, 2/3) + .125)
    free = zones.mapped(zones.Zone(0, 0, manual=True, free=True), shifted, 9.127, 10.583)
    assert zones.zone_clicks(shifted, [free], 0)[0].time == pytest.approx(9.127)
    again = zones.mapped(free, old, *zones.bounds(shifted, free))
    assert zones.bounds(old, again) == pytest.approx((9.127, 10.583))


def test_mixed_meter_click_wav_and_midi_use_the_same_source_beats(tmp_path):
    from countin import gui
    from countin.verify import find_onset

    sections = [tempo.Section(0, 120, "4/4", 1, fixed=True),
                tempo.Section(9, 90, "3/4", 9, fixed=True),
                tempo.Section(15, 90, "6/8", 15, fixed=True)]
    bars = tempo.bars(sections, [], 1, 19.3)
    t = gui.Track(Path("fixture.wav"), bpm=120, t0=1, duration=19.3, bars=bars, sections=sections)
    s = gui.Settings("even", 1, "4/4", None, 0, click_all=True, click_voice="stick")
    clicks = gui.clicks_for(t, s)
    grid = daw.grid([], bars, None, 1, .5, "4/4", -1)
    speed, sr = .85, 16000
    wav = render.click_track(clicks, sr, grid.start, round(26 * sr), speed=speed)
    daw.write_tempo(tmp_path / "tempo.mid", grid, "4/4", speed, [(15., "Compound")])
    daw.write_clicks(tmp_path / "click.mid", grid, clicks, "4/4", speed)
    sigs, notes = [], []
    for file, events in (("tempo.mid", sigs), ("click.mid", notes)):
        at = 0.
        for msg in mido.MidiFile(tmp_path / file):
            at += msg.time
            if file == "tempo.mid" and msg.type == "time_signature":
                events.append((msg.numerator, msg.denominator, at))
            if file == "click.mid" and msg.type == "note_on":
                events.append(at)
            if msg.type == "marker":
                assert at == pytest.approx(16 / speed, abs=.001)
    assert [(n, d) for n, d, _ in sigs] == [(4, 4), (3, 4), (6, 8)]
    assert [at for _, _, at in sigs] == pytest.approx([0., 10 / speed, 16 / speed], abs=.001)
    expected = np.r_[np.arange(-1, 9, .5), np.arange(9, 15, 2/3), np.arange(15, 19.3, 2/3)]
    assert notes == pytest.approx((expected + 1) / speed, abs=.001)
    accent, _ = render.load_samples(sr)
    for source in (3., 11., 15.):
        at = (source + 1) / speed
        assert find_onset(wav, accent, round(at * sr), int(.01 * sr)) / sr == pytest.approx(at, abs=1/sr)


def test_legacy_pause_times_and_undo_survive_new_song_map(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from countin import gui
    from countin.core import analyze, songs

    app = QApplication.instance() or QApplication([])
    fmt, org, name = QSettings.defaultFormat(), app.organizationName(), app.applicationName()
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    app.setOrganizationName("Count-In tests")
    app.setApplicationName("Tempo memory")
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs-tempo-dev")
    legacy = tmp_path / "songs" / "song.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"bpm": 120, "t0": 1, "speed": 85, "meter": "4/4", "bpm_manual": True,
                                  "zones": [{"first": 2, "last": 3, "beats": 3, "manual": True}],
                                  "dismissed": [1], "fill": False, "loop": [7., 9.], "markers": [[7., "verse"]]}))
    old_contents = legacy.read_bytes()
    w = gui.Window()
    try:
        beats, downs = np.arange(1, 21, .5), np.arange(1, 21, 2.)
        analysis = analyze.Analysis(beats, downs, 120, 1, 1., 1., 1., 4)
        def reopen():
            t = w.current = gui.Track(Path("old.wav"), analysis, duration=21, key="song",
                                      bars=zones.bars_from(beats, downs, 21),
                                      sections=[tempo.Section(0, 120, "4/4", 1)])
            w._restore_song(t)
            w._regrid()
            w.undo_base = w._edit_state()
            return t
        t = reopen()
        assert zones.bounds(t.bars, t.zones[0]) == pytest.approx((5., 9.))
        assert t.dismissed_times == [(3., 5.)]
        w._split_section(7.)
        w._shift_section(1, .137)
        w._undo()
        assert len(t.sections) == 2 and t.sections[1].shift == 0 and t.t0 == 1.
        w._undo(redo=True)
        w._save_song()
        t = reopen()
        assert t.sections[1].shift == pytest.approx(.137)
        assert zones.bounds(t.bars, t.zones[0]) == pytest.approx((5., 9.))
        assert (w.speed, w.loop, t.markers, t.dismissed_times) == (85, (7., 9.), [(7., "verse")], [(3., 5.)])
        assert legacy.read_bytes() == old_contents
    finally:
        w.close()
        app.setOrganizationName(org)
        app.setApplicationName(name)
        QSettings.setDefaultFormat(fmt)


def test_grid_cache_and_drum_pages(tmp_path, monkeypatch):
    import soundfile as sf
    from countin.core import analyze, songs, stemcache
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "songs")
    monkeypatch.setattr(stemcache, "folder", lambda: tmp_path)
    sr, length = 8000, 8000*20
    beats = np.arange(.1, 20, .5)
    a = analyze.Analysis(beats, beats[::4], 120., .1, 1., 1., 1., 4)
    def load():
        reader = stemcache.DrumReader({None: "source"}, sr, length, lambda: None)
        legacy = tempo.candidates(beats, beats[::4], 20., .1, "4/4")
        return songs.proposed_grid("hash", a, sr, length, "4/4", reader, legacy), reader
    load()
    (tmp_path / "source").mkdir()
    audio = np.random.default_rng(42).normal(0, .05, (length, 2)).astype(np.float32)
    sf.write(tmp_path / "source" / "drums.flac", audio, sr)
    grid, reader = load()
    assert reader.page is not None
    reference = stemcache.drum_excerpt({None:"source"}, sr, length, 4., 12.)
    assert np.array_equal(reader(4., 12.)[0], reference[0])
    cached, reader = load()
    assert grid == cached and reader.page is None
    (tmp_path / "grid-dev" / "hash.json").write_text("{}", encoding="utf-8")
    assert load()[1].page is not None
    a.beats[3] += .003
    assert load()[1].page is not None


def test_reopening_reuses_analysis_and_keeps_tempo_overrides(tmp_path, monkeypatch):
    from PySide6.QtCore import QEvent, QSettings
    from PySide6.QtWidgets import QApplication, QPushButton
    import soundfile as sf

    from countin import gui
    from countin.core import analyze, songs, timeline
    from countin.i18n import _

    app = QApplication.instance() or QApplication([])
    fmt, org, name = QSettings.defaultFormat(), app.organizationName(), app.applicationName()
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    app.setOrganizationName("Count-In tests")
    app.setApplicationName("Analysis cache")
    monkeypatch.setattr(songs, "folder", lambda: tmp_path / "song-settings")
    monkeypatch.setattr(gui, "ensure_assets", lambda _w: True)
    monkeypatch.setattr(gui.Window, "_start_separation", lambda _w, *args: None)
    monkeypatch.setattr(gui.Window, "_auto_zones", lambda _w: None)
    detections = []
    beats = np.arange(1., 16., .5)

    def detect(pcm, sr):
        detections.append((len(pcm), sr))
        return beats, beats[::4], np.ones(900)

    monkeypatch.setattr(analyze, "detect", detect)
    song = tmp_path / "song.wav"
    sf.write(song, .2 * np.sin(2 * np.pi * 110 * np.arange(16 * 8000) / 8000), 8000)
    windows = []

    def open_song(path):
        window = gui.Window()
        windows.append(window)
        window.models_warm = True
        window.resize(1250, 850)
        window.show()
        window.open_files([path])
        # Wait for the worker, then deliver its queued result to the GUI.
        assert window.analysis_pool.waitForDone(15_000), "analysis timed out"
        app.processEvents()
        assert window.pcm is not None, window.current.error
        assert window.current.tonal is not None and window.wave.env is not None
        return window

    try:
        first = open_song(song)
        track = first.current
        original = track.proposed.copy()
        edited = tempo.edit_span(track.sections, 0, 6, track.duration, bpm=103, meter="3/4")
        edited = tempo.edit_span(edited, 8, 10, track.duration, bpm=142)
        edits = (timeline.Edit(12., 13., .75),)
        track.edits = edits
        track.zones = [zones.Zone(0, 0, manual=True, start=4.2, end=5.8, count_in=True)]
        first._set_map(edited, t0=1.35, markers=[(3., "Verse")])
        first._song_changed()
        first.close()

        renamed = song.with_name("renamed.wav")
        song.rename(renamed)
        reopened = open_song(renamed)
        track = reopened.current
        assert detections == [(128000, 8000)]
        assert track.sections == edited and track.proposed == original and track.t0 == 1.35
        assert reopened.lane.overrides and reopened.reset_tempo_map_b.isEnabled()
        assert not reopened.beat_note.isHidden()
        reopened.beat_note.menu().popup(reopened.beat_note.mapToGlobal(reopened.beat_note.rect().bottomLeft()))
        app.processEvents()
        assert reopened.grid_comparison.isVisible()
        assert "BPM" in reopened.grid_comparison.toPlainText()
        reopened.beat_note.menu().close()
        assert track.sections == edited

        reopened._edit_tempo_section(0, reopened.wave.mapToGlobal(reopened.wave.rect().center()))
        reset_section = next(b for b in reopened.findChildren(QPushButton) if b.text() == _("Сбросить участок"))
        assert reset_section.isEnabled()
        reset_section.click()
        assert track.sections[0].bpm == original[0].bpm and track.sections[0].meter == original[0].meter
        assert track.bars[0].accent and track.bars[0].start == track.t0 == 1.35
        assert track.sections[tempo.index(track.sections, 8)].bpm == 142
        partially_reset = track.sections.copy()
        reopened.reset_tempo_map_b.click()
        assert track.sections == original and track.t0 == track.analysis.first_downbeat
        assert track.markers == [(3., "Verse")] and track.edits == edits
        assert [(z.start, z.end, z.count_in) for z in track.zones] == [(4.2, 5.8, True)]
        assert not reopened.lane.overrides and not reopened.reset_tempo_map_b.isEnabled()
        assert reopened.grid_comparison.isHidden()
        reopened._flush_song()
        assert tempo.from_json(songs.load(track.key)["sections"], track.duration) == original
        reopened._undo()
        assert track.sections == partially_reset and track.t0 == 1.35
        assert track.bars[0].accent and track.bars[0].start == track.t0

        reopened.close()
        sf.write(renamed, np.zeros(16 * 8000), 8000)
        changed = open_song(renamed)
        assert len(detections) == 2 and not changed.lane.overrides
    finally:
        for window in windows:
            window.close()
            window.deleteLater()
        app.sendPostedEvents(None, QEvent.DeferredDelete)
        app.setOrganizationName(org)
        app.setApplicationName(name)
        QSettings.setDefaultFormat(fmt)


@pytest.mark.parametrize("delta", [-.045, .004])
@pytest.mark.parametrize("duration", [11., 36.])
def test_fitted_first_pulse_owns_the_accent_at_the_intro_seam(delta, duration):
    first = 6.
    beats = np.arange(first + delta, duration, .5)
    sections = [tempo.Section(0., 110., "4/4", first, certain=False),
                tempo.Section(first + delta, 120., "4/4", first + delta)]
    fitted = tempo.refine(sections, beats, duration, downs=beats[::4])
    bars = tempo.bars(fitted, beats, first, duration)
    assert fitted[0].bpm == pytest.approx(120.)
    assert bars[0].accent and bars[0].beats[0] == first
    assert bars[0].beats[1] == pytest.approx(first + delta + .5)
    assert len(bars[0].beats) == 4


def test_short_intro_preserves_manual_and_pickup_boundaries():
    beats = np.arange(1.96, 7., .5)
    for flags in [dict(fixed=True), dict(meter_manual=True), dict(shift=.02), dict(pickup_start=.5)]:
        sections = [tempo.Section(0., 110., "4/4", 2., **flags),
                    tempo.Section(1.96, 120., "4/4", 1.96)]
        assert tempo.refine(sections, beats, 7., downs=beats[::4]) == sections


def test_sustained_rate_change_does_not_average_the_intro_with_the_verse():
    pulses = np.r_[np.arange(24)*.48, 24*.48 + np.arange(80)*.5]
    sections = [tempo.Section(0., 120., "4/4", 0.)]
    fitted = tempo.refine(sections, pulses, 52., downs=pulses[::4])
    assert [s.bpm for s in fitted] == pytest.approx([125., 120.])
    assert [s.start for s in fitted] == pytest.approx([0., 24*.48])
    for kwargs in (dict(fixed=True), dict(shift=.02), dict(meter_manual=True), dict(pickup_start=.03)):
        locked = [replace(sections[0], **kwargs)]
        assert tempo.refine(locked, pulses, 52., downs=pulses[::4]) == locked
    assert tempo.refine(sections, pulses, 52., downs=pulses[::4] + .22) == sections


def test_bar_phase_recovery_preserves_pulses_and_ignores_an_isolated_fill():
    pulses = np.arange(128) * .5
    sections = [tempo.Section(0., 120., "4/4", 0.)]
    downs = np.r_[pulses[:32:4], pulses[33::4]]
    fitted = tempo.refine(sections, pulses, 64., downs=downs)
    assert [s.start for s in fitted] == [0., 16.5]
    bars = tempo.bars(fitted, pulses, 0., 64.)
    assert [t for bar in bars for t in bar.beats] == pytest.approx(pulses)
    assert any(bar.start == 16.5 and bar.accent for bar in bars)
    noisy = pulses[::4].copy()
    noisy[8] += .5
    assert tempo.refine(sections, pulses, 64., downs=noisy) == sections


def test_echoes_cannot_add_extra_beats_to_a_verified_intro():
    beats = np.arange(0., 34., .5)
    noisy = np.sort(np.r_[beats, np.arange(.12, 7.9, .25)])
    sections = [tempo.Section(0., 200., "4/4", 0., certain=False),
                tempo.Section(8., 120., "4/4", 8.)]
    fitted = tempo.refine(sections, noisy, 34., downs=beats[::4])
    assert fitted[0].bpm == pytest.approx(120.)
    grid = tempo.bars(fitted, noisy, 0., 34.)
    assert [bar.start for bar in grid[:5]] == pytest.approx([0., 2., 4., 6., 8.])
    assert all(len(bar.beats) == 4 for bar in grid[:4])


def test_sparse_intro_between_consistent_pulses_needs_independent_bar_support():
    beats = np.arange(0., 36., .3)
    sections = [tempo.Section(0., 200., "4/4", 0.),
                tempo.Section(1.8, 175., "4/4", 1.8, certain=False),
                tempo.Section(8.4, 200., "4/4", 8.4)]
    sparse = np.delete(beats, [1, 2, 3, 5, 7, 9])
    sparse = np.sort(np.r_[sparse, 3.52, 4.57, 5.21])
    fixed = tempo.refine(sections, sparse, 36., downs=beats[::4])
    assert [s.start for s in fixed] == [0., 8.4]
    assert fixed[0].bpm == pytest.approx(200.)
    assert len(tempo.refine(sections, sparse, 36., downs=beats[1::4])) == 3


def test_integer_attack_envelope():
    if not hasattr(tempo.tone.native, "attacks_i16"):
        pytest.skip("optional Rust extension")
    samples = np.random.default_rng(174).integers(-32768, 32768, (96001, 2), dtype=np.int16)
    for hop, lag, scale in [(220, 2, 0.), (110, 3, 1e5), (480, 2, 1e5)]:
        np.testing.assert_array_equal(tempo.tone.native.attacks_i16(samples, hop, lag, scale),
                                      tempo._attacks(samples.astype("f") / 32768, hop, lag, scale))
