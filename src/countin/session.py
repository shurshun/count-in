import numpy as np
from dataclasses import dataclass, field, replace
from pathlib import Path
from .core.tone import Curve, needs_stems
from .core import analyze as an, io, tempo, timeline, zones as zn


@dataclass(frozen=True)
class GuitarProImport:
    sections: tuple[tempo.Section, ...]
    first: float
    bpm_manual: bool
    markers: tuple[tuple[float, str], ...] = ()


@dataclass(eq=False)
class Track:
    path: Path
    analysis: an.Analysis | None = None
    info: io.AudioInfo | None = field(default=None, kw_only=True)
    source_revision: tuple | None = field(default=None, kw_only=True)
    stem_keys: dict = field(default_factory=dict, kw_only=True)
    bpm: float = 120.0
    bpm_manual: bool = False  # set by the BPM field, ×2/÷2 or Tap; a meter change then keeps it
    t0: float = 0.0
    duration: float = 0.0
    error: str | None = None
    bars: list[zn.Bar] = field(default_factory=list)  # whole-song bars from the detected downbeats
    zones: list[zn.Zone] | None = None  # pauses that get the hi-hat; None until searched
    zones_key: tuple | None = None  # (levels, threshold) the search ran with
    search_levels: dict | None = None  # each part's lowest level on this track; pauses are searched with these
    auto_done: bool = False  # the silence threshold was fitted to this track's separated backing
    bar_db: list | None = None  # level of each bar against the song (zones.bar_levels); sets the hi-hat level
    ref_db: float | None = None  # level of the whole song (zones.level_db)
    covered: set = field(default_factory=set)  # bars under the pauses as last shown
    dismissed: set = field(default_factory=set)  # bars whose pause the user removed; a search never brings them back
    tonal: tuple | None = None  # (tonic pitch class, minor, confidence) from analyze.detect_key
    key: str | None = None  # the file's content hash; what the user set is kept under it (core/songs.py)
    markers: list = field(default_factory=list)  # (song time, name) of the song's sections
    extra: np.ndarray | None = None  # the player's own guitar, EQ'd and lined up with the song; preview and save mix it in
    sections: list[tempo.Section] = field(default_factory=list)
    proposed: list[tempo.Section] = field(default_factory=list)
    legacy_proposed: list[tempo.Section] = field(default_factory=list, kw_only=True)
    proposed_bars: list[zn.Bar] = field(default_factory=list, kw_only=True)
    dismissed_times: list = field(default_factory=list)
    energy: np.ndarray | None = None  # cumulative mean-square energy in ~10 ms blocks for changed bar edges
    edits: tuple[timeline.Edit, ...] = ()
    cut_fade_ms: float = 5.0
    saved_loops: tuple[timeline.Loop, ...] = ()
    guitar_import: GuitarProImport | None = None
    legacy_guitar_import: bool = False  # older song files did not record marker ownership
    fades: tuple[timeline.Fade, ...] = ()
    hide_cuts: bool = False
    fx: tuple | None = field(default=None, repr=False, kw_only=True)

    @property
    def fade_key(self):
        return (self.cut_fade_ms, self.fades) if self.fades else self.cut_fade_ms


COUNT_VOICE_DEFAULT = "hihat"


METRONOME_VOICE_DEFAULT = "hihat"


@dataclass
class Settings:
    style: str  # even, buildup, midi
    bars: int
    meter: str
    pattern: Path | None
    volume_db: float
    levels: dict[str, float] = field(default_factory=dict)  # stem -> dB, only turned-down stems
    pre_roll: str = "keep"
    fmt: str | None = None  # None follows the source
    out_root: Path | None = None  # None: next to the source
    group: tuple[bool, bool, bool] | None = None  # (artist, year, album) folders under out_root
    fill: bool = True  # hi-hat in the pauses, found automatically
    click_all: bool = False  # a click on every beat outside enabled pause fills
    click_voice: str = METRONOME_VOICE_DEFAULT
    click_db: float = 0.0  # song click level, independent of the count-in
    fill_build: bool = False  # optionally leads into the entry in eighths
    speed: float = 1.0  # playback and export speed, pitch kept (0.8 = 20% slower)
    semis: float = 0.0  # transposition in semitones, tempo kept
    split: bool = False  # backing track with the click alone on the left and the music in mono on the right
    normalize: bool = False  # the saved backing track at −14 LUFS, peaks at most −1 dB
    output_rate: int = 0
    output_bits: int = 0
    mp3_kbps: int = 320
    limit_click: bool = True
    threshold: float = zn.QUIET_DB  # dB below the song average that counts as a pause
    count_voice: str = COUNT_VOICE_DEFAULT
    practice: timeline.Edit | None = None
    training: tuple[float, float, int] | None = None
    suppress_lead: bool = False
    loop_span: tuple[float, float] | None = None
    fill_voice: str = "hihat"
    fill_db: float = 0.
    count_enabled: bool = True
    fill_bars: int | None = None  # None keeps individual count-in flags from older songs.

    pans: dict[str, int] = field(default_factory=dict)
    eq: dict[str, Curve] = field(default_factory=dict)
    train_step: int = 5
    train_limit: int = 100
    click_bus_db: float = 0.
    click_pan: int = 0
    gap: tuple | None = None

    @property
    def needs_stems(self):
        return bool(self.levels or self.pans or self.suppress_lead or needs_stems(self.eq))


def preview_settings(s: Settings) -> Settings:
    """Remove export settings and live mixer controls from the playback render identity."""
    return replace(s, levels={}, pans={}, eq={}, click_bus_db=0., click_pan=0, threshold=0., fmt=None, out_root=None, group=None,
                   pre_roll="keep", split=False, normalize=False, suppress_lead=False,
                   output_rate=0, output_bits=0, mp3_kbps=320, limit_click=True)
