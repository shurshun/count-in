"""Audio I/O through ffmpeg. All paths go as argv lists, so spaces and Cyrillic are safe on every OS."""

import json
import logging
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from ..i18n import _

# Output format -> file extension.
FORMATS = {"mp3": ".mp3", "flac": ".flac", "alac": ".m4a", "wav": ".wav"}

# Hide console windows spawned from the GUI on Windows.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def resource(*parts: str) -> Path:
    """Path inside the PyInstaller bundle when frozen, else inside the project root."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
    return base.joinpath(*parts)


def tool(name: str) -> str:
    exe = name + (".exe" if sys.platform == "win32" else "")
    bundled = resource("bin", exe)
    if bundled.exists():
        return str(bundled)
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"{name} not found: install it or put it into bin/")
    return found


def _run(args: list[str], stdin: bytes | memoryview | None = None, *, check_cancel=None) -> bytes:
    # Without piped input ffmpeg gets /dev/null, so it cannot eat a shell loop's stdin.
    feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    if check_cancel is None:
        p = subprocess.run(args, capture_output=True, creationflags=_NO_WINDOW, **feed)
        out, err, code = p.stdout, p.stderr, p.returncode
    else:
        check_cancel()
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=_NO_WINDOW) as p:
            try:
                while True:
                    try:
                        out, err = p.communicate(timeout=.2)
                        break
                    except subprocess.TimeoutExpired:
                        check_cancel()
            except BaseException:
                p.kill()
                p.communicate()
                raise
            code = p.returncode
    if code != 0:
        raise RuntimeError(f"{Path(args[0]).name} failed: {err.decode(errors='replace')[-800:]}")
    return out


@dataclass
class AudioInfo:
    sr: int
    channels: int
    codec: str = "mp3"
    bits: int = 0  # bit depth of a lossless source, 0 for lossy
    bitrate: int = 0  # bits per second as stored, 0 when unknown
    duration: float = 0.0
    tags: dict[str, str] = field(default_factory=dict)  # lowercase keys: artist, album, date, ...
    cover_stream: int | None = None
    source_channels: int | None = None
    unsized_covers: tuple[int, ...] = ()

    @property
    def lossless(self) -> bool:
        return self.bits > 0

    @property
    def format(self) -> str:
        """Default output format for this source."""
        return {"mp3": "mp3", "alac": "alac"}.get(self.codec, "flac")


def probe(path: str | Path, *, check_cancel=None) -> AudioInfo:
    out = _run([tool("ffprobe"), "-v", "error",
                "-show_entries", "stream=index,codec_type,codec_name,width,height,sample_rate,channels,bits_per_raw_sample,sample_fmt,bit_rate"
                ":stream_disposition=attached_pic"
                ":format=bit_rate,duration:format_tags:stream_tags",
                "-of", "json", str(Path(path).absolute())], check_cancel=check_cancel)
    data = json.loads(out)
    streams = data.get("streams") or []
    s = next((st for st in streams if st.get("codec_type") == "audio"), None)
    if s is None:
        raise RuntimeError(_("В файле нет аудиодорожки."))
    f = data.get("format", {})
    pictures = [st for st in streams if st.get("disposition", {}).get("attached_pic")]
    unsized = tuple(st["index"] for st in pictures if not st.get("width") or not st.get("height"))
    # Qt may still display a picture that this FFmpeg build cannot probe.
    cover = next((st["index"] for st in pictures if st.get("codec_name") in ("mjpeg", "png", "webp")), None)

    # FLAC and Ogg keep tags on the stream, mp3 and m4a on the container; keys vary in case.
    tags = {k.lower(): v for k, v in {**s.get("tags", {}), **f.get("tags", {})}.items()}
    codec = s["codec_name"]
    lossless = codec in ("flac", "alac") or codec.startswith("pcm_")
    bits = int(s.get("bits_per_raw_sample") or 0) or (32 if "flt" in s.get("sample_fmt", "") else 16)

    return AudioInfo(
        sr=int(s["sample_rate"]),
        channels=int(s["channels"]),
        codec=codec,
        bits=bits if lossless else 0,
        bitrate=int(s.get("bit_rate") or f.get("bit_rate") or 0),
        duration=float(f.get("duration") or 0),
        tags=tags,
        cover_stream=cover,
        unsized_covers=unsized,
    )


def cover_bytes(path: Path, index: int, check_cancel) -> bytes:
    """Read only the attached picture. The bundled ffmpeg has no image muxer."""
    data = _run([tool("ffprobe"), "-v", "error", "-max_alloc", "16777216", "-select_streams", str(index),
                 "-read_intervals", "%+#1", "-show_entries", "packet=data", "-show_data",
                 "-of", "default=nw=1", str(path.absolute())], check_cancel=check_cancel)
    # Each row is an offset, sixteen hexadecimal bytes and an ASCII preview.
    return bytes.fromhex(b"".join(line[10:49] for line in data.splitlines()
                                  if line[8:10] == b": ").decode("ascii"))


def _flac_pages(path, info, workers, check_cancel):
    """Decode seekable FLAC into one shared buffer, using independent readers."""
    from concurrent.futures import ThreadPoolExecutor
    import soundfile as sf

    try:
        source = sf.info(path)
    except (OSError, RuntimeError, ValueError):
        return None
    # Require a known, bounded sample count before allocating from a file header.
    if (source.format != "FLAC" or source.subtype not in ("PCM_16", "PCM_24")
            or (source.samplerate, source.channels) != (info.sr, info.channels)
            or not 0 < source.frames * info.channels <= (128 << 20)
            or abs(source.frames - info.sr * info.duration) > 1):
        return None
    workers = min(workers, source.frames // (8 * info.sr))
    if workers < 2:
        return None
    pcm = np.empty((source.frames, info.channels), np.float32)

    def read(start, stop):
        with sf.SoundFile(path) as reader:
            if reader.seek(start) != start:
                raise ValueError("FLAC seek failed")
            for pos in range(start, stop, 4 * info.sr):
                if check_cancel:
                    check_cancel()
                out = pcm[pos:min(stop, pos + 4 * info.sr)]
                if len(reader.read(out=out)) != len(out):
                    raise ValueError("Short FLAC page")

    edges = [i * source.frames // workers for i in range(workers + 1)]
    try:
        with ThreadPoolExecutor(workers, "countin-flac") as pool:
            for _ in pool.map(read, edges[:-1], edges[1:]):
                pass
    except (OSError, RuntimeError, ValueError):
        # A missing or broken seek table must still allow sequential decoding.
        return None
    pcm.flags.writeable = False
    return pcm


def decode(path: str | Path, *, check_cancel=None, stereo_mix=False, workers=1) -> tuple[np.ndarray, AudioInfo]:
    """Float32 PCM [n, channels] at the native rate.

    Clicks get placed on beats found in this same decoded stream, so the source's encoder delay never moves them.
    """
    info = probe(path, check_cancel=check_cancel)
    if stereo_mix and workers > 1 and info.codec == "flac" and info.channels in (1, 2):
        pcm = _flac_pages(path, info, workers, check_cancel)
        if pcm is not None:
            return pcm, info
    if stereo_mix and info.channels > 2:
        # Use the input channel layout for the downmix, including centre and surrounds.
        info.source_channels, info.channels = info.channels, 2
    raw = _run([tool("ffmpeg"), "-v", "error", "-i", str(Path(path).absolute()), "-map", "0:a:0",
                "-f", "f32le", "-acodec", "pcm_f32le", "-ac", str(info.channels), "-"], check_cancel=check_cancel)
    pcm = np.frombuffer(raw, dtype="<f4").reshape(-1, info.channels)
    # The editor uses a read-only original. Keep FFmpeg's storage alive via the view.
    return (pcm if stereo_mix else pcm.copy()), info


def _codec_args(fmt: str, info: AudioInfo, bits=0, kbps=320) -> list[str]:
    # A lossy source has no bit depth of its own; 24 bit keeps the decoded float without dither.
    bits = bits or (info.bits if info.lossless and info.bits <= 24 else 24)
    if fmt == "mp3":
        return ["-c:a", "libmp3lame", "-b:a", f"{kbps}k", "-compression_level", "0", "-id3v2_version", "3"]
    if fmt == "flac":
        return ["-c:a", "flac", "-compression_level", "8",
                "-sample_fmt", "s16" if bits == 16 else "s32", "-bits_per_raw_sample", str(bits)]
    if fmt == "alac":
        return ["-c:a", "alac", "-sample_fmt", "s16p" if bits == 16 else "s32p", "-bits_per_raw_sample", str(bits)]
    if fmt == "wav":
        return ["-c:a", "pcm_s16le" if bits == 16 else "pcm_s24le"]
    raise ValueError(f"unknown format {fmt}")


def format_of(path: str | Path) -> str:
    ext = Path(path).suffix.lower()
    for fmt, e in FORMATS.items():
        if e == ext:
            return fmt
    raise ValueError(f"unsupported output extension {ext}, use one of {', '.join(FORMATS.values())}")


RATES = (44100, 48000, 88200, 96000)
MP3_RATES = (44100, 48000)
BITRATES = (128, 192, 256, 320)


def export_rate(fmt, sr, requested):
    if fmt == "mp3":
        # MPEG-1 Layer III cannot encode a 96 kHz source at its native rate.
        return requested if requested in MP3_RATES else (44100 if sr % 44100 == 0 else 48000)
    return requested or sr


def _pipe_audio(args, blocks):
    from concurrent.futures import ThreadPoolExecutor
    from tempfile import TemporaryFile

    # stderr must drain even if the encoder exits early or reports many warnings.
    with TemporaryFile() as err, subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                                  stderr=err, creationflags=_NO_WINDOW) as process:
        broken = False
        try:
            # FileMix yields independent buffers. Allow exactly one in flight while
            # the next block is mixed, including when LAME applies back pressure.
            with process.stdin as stream, ThreadPoolExecutor(1, "countin-encode") as writer:
                pending = None
                for block in blocks:
                    if pending is not None:
                        pending.result()
                    data = memoryview(np.ascontiguousarray(block, dtype="<f4")).cast("B")
                    pending = writer.submit(stream.write, data)
                if pending is not None:
                    pending.result()
        except BrokenPipeError:
            broken = True
        except BaseException:
            process.kill()
            raise
        if process.wait() or broken:
            err.seek(max(0, err.tell()-1600))
            raise RuntimeError(f"ffmpeg: {err.read().decode(errors='replace')}")


def encode(pcm, info: AudioInfo, out: str | Path, tags_from: str | Path | None = None, *,
           rate=0, bits=0, kbps=320) -> None:
    """Write mp3 (320k, LAME tag for gapless), FLAC, ALAC or WAV by the extension of `out`. Tags and cover come from tags_from."""
    fmt = format_of(out)
    if bits not in (0, 16, 24) or kbps not in BITRATES or rate not in (0, *RATES):
        raise ValueError("Invalid audio export settings")
    if isinstance(pcm, np.ndarray):
        pcm = np.ascontiguousarray(pcm, dtype="<f4")
    args = [tool("ffmpeg"), "-v", "error", "-y",
            "-f", "f32le", "-ar", str(info.sr), "-ac", str(pcm.shape[1]), "-i", "-"]
    if tags_from:
        args += ["-i", str(tags_from), "-map", "0:a", "-map_metadata", "1"]

        # Cover art only: V matches real video, which the audio muxers reject. WAV has no cover stream.
        if fmt != "wav":
            args += ["-map", "1:v?", "-map", "-1:V?"]
            # Exclude only unreadable pictures before consuming a one-shot render stream.
            for index in info.unsized_covers:
                logging.getLogger(__name__).warning("Skipping cover stream %d without dimensions", index)
                args += ["-map", f"-1:{index}?"]
            args += ["-c:v", "copy", "-disposition:v", "attached_pic"]

    # An absolute path cannot start with "-" and pass for an option.
    target = export_rate(fmt, info.sr, rate)
    if target != info.sr:
        args += ["-ar", str(target)]
    args += [*_codec_args(fmt, info, bits, kbps), str(Path(out).resolve())]
    if isinstance(pcm, np.ndarray):
        _run(args, stdin=memoryview(pcm).cast("B"))
    else:
        _pipe_audio(args, pcm)


def output_path(song: Path, fmt: str, levels: dict[str, float], folder: Path | None = None, speed: float = 1.0,
                semis: float = 0) -> Path:
    """In folder (default: next to the source): song_countin.ext, or song_backing_guitar-off_vocals-6dB.ext when stems got turned down; a slowed one ends in _80pct."""
    parts = [f"{name}-off" if db == float("-inf") else f"{name}{db:+g}dB" for name, db in levels.items()]
    tag = "_".join(["backing", *parts]) if parts else "countin"
    if speed != 1.0:
        tag += f"_{round(speed * 100)}pct"
    if semis:
        tag += f"_{semis:+g}st"
    return (folder or song.parent) / f"{song.stem}_{tag}{FORMATS[fmt]}"


def describe(info: AudioInfo) -> str:
    """One line about the file: format, bitrate or bit depth, rate, channels, compression."""
    name = {"mp3": "MP3", "flac": "FLAC", "alac": "ALAC", "aac": "AAC", "vorbis": "Ogg Vorbis", "opus": "Opus"}
    parts = [name.get(info.codec, "WAV" if info.codec.startswith("pcm_") else info.codec.upper())]
    if info.lossless:
        parts.append(_("{n} бит", n=info.bits))
    elif info.bitrate:
        parts.append(f"{round(info.bitrate / 1000)} kbps")
    parts.append(_("{k:g} кГц", k=info.sr / 1000))
    parts.append({1: _("моно"), 2: _("стерео")}.get(info.channels) or _("{n} кан.", n=info.channels))
    if info.source_channels:
        parts[-1] = _("{n} кан. → стерео", n=info.source_channels)
    if info.lossless and info.bitrate and not info.codec.startswith("pcm_"):
        parts.append(_("сжатие до {p:.0%}", p=info.bitrate / (info.sr * info.bits * (info.source_channels or info.channels))))
    return " · ".join(parts)


_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def valid_output_name(name: str) -> bool:
    """Accept one portable file or folder name, never a relative path."""
    return bool(name and not _UNSAFE.search(name) and not name.endswith((".", " "))
                and not re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", name.split(".")[0].rstrip(), re.I)
                and len(name.encode("utf-8")) <= 255)


def safe_name(text: str) -> str:
    """A folder name valid on macOS and Windows."""
    return _UNSAFE.sub("_", text).strip().rstrip(".")[:120] or "_"


def organized_dir(root: Path, tags: dict[str, str], artist: bool, year: bool, album: bool) -> Path:
    """root/Artist/Year - Album from the source tags; levels left out are skipped."""
    d = root
    if artist:
        d /= safe_name(tags.get("album_artist") or tags.get("artist") or _("Неизвестный исполнитель"))
    y = (tags.get("date") or tags.get("year") or "")[:4]
    if album:
        a = tags.get("album") or _("Без альбома")
        d /= safe_name(f"{y} - {a}" if year and y else a)
    elif year:
        d /= safe_name(y or _("Без года"))
    return d
