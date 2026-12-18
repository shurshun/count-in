"""What the user set for each song (tempo, the "1", pauses, levels, speed, loop, markers), kept by the file's
content in the data folder, so a song reopens as it was left."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from .analyze import Analysis
from .assets import data_dir


def imports_dir() -> Path:
    return data_dir() / "imports"


def folder() -> Path:
    return data_dir().parent / "songs-editor-dev"


def key(song: Path, *, check_cancel=None) -> str:
    h = hashlib.sha256()
    with open(song, "rb") as f:
        while chunk := f.read(1 << 20):
            if check_cancel is not None:
                check_cancel()
            h.update(chunk)
    return h.hexdigest()[:32]


def load(k: str) -> dict | None:
    dest = folder()
    for directory in (dest, dest.with_name("songs-tempo-dev"), dest.with_name("songs")):
        try:
            state = json.loads((directory / f"{k}.json").read_text("utf-8"))
            if isinstance(state, dict):
                return state
        except (OSError, ValueError):
            continue
    return None


def save(k: str, state: dict) -> None:
    _write(folder() / f"{k}.json", state)


def _analysis_path(k: str) -> Path:
    # Bump this version when the detector, its model or the cached fields change.
    return folder().with_name("analysis-dev-v2") / f"{k}.json"


def load_analysis(k: str, sr: int, frames: int) -> tuple[Analysis, tuple[int, bool, float]] | None:
    try:
        data = json.loads(_analysis_path(k).read_text("utf-8"))
        if data["audio"] != [sr, frames]:
            return None
        rhythm = Analysis(**data["rhythm"])
        rhythm.beats = np.asarray(rhythm.beats, dtype=float)
        rhythm.downbeats = np.asarray(rhythm.downbeats, dtype=float)
        timings = (rhythm.beats, rhythm.downbeats)
        if any(x.ndim != 1 or not np.isfinite(x).all() or np.any(np.diff(x) <= 0) for x in timings):
            return None
        times = [rhythm.bpm, rhythm.first_downbeat, rhythm.confidence, rhythm.activation, rhythm.regularity,
                 rhythm.bar_agreement, rhythm.snap_ms]
        times.extend(x for x in (rhythm.alt_downbeat, rhythm.pickup_start) if x is not None)
        if (not np.isfinite(times).all() or rhythm.bpm <= 0 or type(rhythm.beats_per_bar) is not int
                or type(rhythm.manual) is not bool):
            return None
        if not isinstance(rhythm.notes, list) or not all(isinstance(note, str) for note in rhythm.notes):
            return None
        tonic, minor, confidence = data["tonal"]
        if type(tonic) is not int or not 0 <= tonic < 12 or type(minor) is not bool or not np.isfinite(confidence):
            return None
        return rhythm, (tonic, minor, confidence)
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return None


def save_analysis(k: str, sr: int, frames: int, rhythm: Analysis, tonal: tuple[int, bool, float]) -> None:
    data = {**vars(rhythm), "beats": rhythm.beats.tolist(), "downbeats": rhythm.downbeats.tolist()}
    _write(_analysis_path(k), {"audio": [sr, frames], "rhythm": data, "tonal": tonal})


def proposed_grid(key, analysis, sr, frames, meter, drums, legacy):
    """Only detector results are cached. User maps are restored separately by the editor."""
    from . import tempo

    # Bump when the grid algorithm changes, independently of beat_this.
    version = 4
    duration = frames / sr
    beats, first = analysis.beats, analysis.first_downbeat
    digest = hashlib.sha256(np.asarray(beats, dtype="<f8").tobytes())
    digest.update(np.asarray(analysis.downbeats, dtype="<f8").tobytes())
    identity = [version, sr, frames, meter, first, digest.hexdigest(), drums.revision]
    path = folder().with_name("grid-dev") / f"{key}.json"
    if key and not drums.failed:
        try:
            saved = json.loads(path.read_text("utf-8"))
            if saved["inputs"] == identity:
                raw = saved["grid"]
                if hashlib.sha256(raw.encode()).hexdigest() == saved["sha256"]:
                    sections, bars = json.loads(raw)
                    return [tempo.Section(**s) for s in sections], [tempo.Bar(**b) for b in bars]
        except (OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError):
            pass
    sections = tempo.refine(legacy, beats, duration, drums, downs=analysis.downbeats)
    bars = tempo.bars(sections, beats, first, duration, drums)
    if key and not drums.failed:
        try:
            raw = json.dumps([[vars(s) for s in sections], [vars(b) for b in bars]], allow_nan=False)
            _write(path, {"inputs": identity, "grid": raw, "sha256": hashlib.sha256(raw.encode()).hexdigest()})
        except (OSError, TypeError, ValueError):
            pass
    return sections, bars


def _write(dest: Path, data: dict) -> None:
    """Publish a complete file after closing it, including when multiple app instances save at once."""
    encoded = json.dumps(data, ensure_ascii=False)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=dest.parent, delete=False)
    path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(encoded)
        os.replace(path, dest)
    finally:
        path.unlink(missing_ok=True)
