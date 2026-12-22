# Build: uv run pyinstaller packaging/countin.spec --noconfirm --distpath build/dist --workpath build/work
# One bundle, two executables sharing its libraries: the app (Count-In) and the CLI (countin).
import os
import subprocess
import re
import sys
import tomllib
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH).parent
subprocess.run([sys.executable, str(root / "packaging" / "build_dsp.py")], check=True)
dsp = root / "build" / "dsp"
version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]

# Model weights stay out of the bundle (core/assets.py finds or downloads them), so updates stay small.
# Only the click sounds: samples/ may also hold local test tracks.
datas = [(str(p), "samples") for p in sorted((root / "samples").glob("stick_*.wav"))]
if (root / "bin").exists():
    datas.append((str(root / "bin"), "bin"))

# Window and Dock icons the app switches at run time; the ICO/ICNS below are the fixed, light build icons.
icons = root / "assets" / "icons"
datas.append((str(icons / "chevron.svg"), "assets/icons"))
datas += [(str(icons / v / "png"), f"assets/icons/{v}/png") for v in ("light", "dark")]

# MIT requires the license text to travel with every copy.
datas.append((str(root / "LICENSE"), "."))
datas.append((str(root / "packaging" / "fx_worker.py"), "."))
datas.append((str(dsp / "LICENSE-DSP.txt"), "."))

# Package metadata carries the version the update check compares against.
datas += copy_metadata("countin")
datas += copy_metadata("pyguitarpro")  # carries the legacy Guitar Pro reader's license

a = Analysis([str(root / "packaging" / f) for f in ("countin_app.py", "countin_cli.py")],
             pathex=[str(dsp), str(root / "src")], datas=datas, hiddenimports=["_countin_dsp"],
             module_collection_mode={"guitarpro": "py"},  # keep the LGPL reader as replaceable source
             excludes=["tkinter", "matplotlib", "IPython"])
if not any(Path(name).name.startswith("_countin_dsp.") for name, _, _ in a.binaries):
    raise RuntimeError("Missing Rust audio engine in PyInstaller bundle")
if sys.platform == "darwin" and os.environ.get("COUNTIN_PORTAUDIO"):
    pa = Path(os.environ["COUNTIN_PORTAUDIO"])
    dest, = [name for name, _, _kind in a.binaries if name.endswith("/libportaudio.dylib")]
    a.binaries = [(name, str(pa / "libportaudio.dylib") if name == dest else src, kind)
                  for name, src, kind in a.binaries]
    a.datas.append(("LICENSE-PortAudio.txt", str(pa / "LICENSE-PortAudio.txt"), "DATA"))
pyz = PYZ(a.pure)


def scripts_for(main: str):
    """Runtime hooks plus one entry script; a.scripts holds both entry points."""
    other = {"countin_app", "countin_cli"} - {main}
    return [s for s in a.scripts if s[0] not in other]


# Release builds get signed and notarized after the build: packaging/sign_macos.sh, the sign-macos job.
app_exe = EXE(pyz, scripts_for("countin_app"), [], exclude_binaries=True, name="Count-In", console=False,
              icon=str(icons / "light" / "windows" / "Count-In.ico") if sys.platform == "win32" else None)
cli_exe = EXE(pyz, scripts_for("countin_cli"), [], exclude_binaries=True, name="countin", console=True)
coll = COLLECT(app_exe, cli_exe, a.binaries, a.datas, name="Count-In")
if sys.platform == "darwin":
    is_dev = ".dev" in version
    url_types = {"CFBundleURLTypes": [{"CFBundleURLName": "local.countin.dev.proxy",
                                     "CFBundleURLSchemes": ["countin-dev"]}]} if is_dev else {}
    app = BUNDLE(coll, name="Count-In.app", bundle_identifier="local.countin.dev" if is_dev else "local.countin",
                 icon=str(icons / "light" / "macos" / "Count-In.icns"),
                 # The CLI is the last EXE, so PyInstaller would mark the bundle background-only.
                 info_plist={"NSMicrophoneUsageDescription": "Use the selected audio interface for guitar DI and reamping. macOS groups USB audio inputs under Microphone.",
                             "NSHighResolutionCapable": True, "LSBackgroundOnly": False, "LSMinimumSystemVersion": "14.0",
                             "CFBundleName": "Count-In Dev" if is_dev else "Count-In",
                             "CFBundleDisplayName": "Count-In Dev" if is_dev else "Count-In",
                             "CFBundleShortVersionString": re.match(r"[\d.]*\d", version).group(),  # 0.10.0rc1 -> 0.10.0
                             **url_types,
                             "CFBundleDocumentTypes": [{"CFBundleTypeName": "Audio", "CFBundleTypeRole": "Viewer",
                                                        "LSItemContentTypes": ["public.audio"]}]})
