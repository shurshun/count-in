"""Build a portable extension for the Python running PyInstaller."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig


def build(root):
    crate = root / "native" / "audio"
    dest = root / "build" / "dsp"
    dest.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, PYO3_PYTHON=sys.executable)
    env.setdefault("CARGO_TARGET_DIR", str(root / "build" / "cargo"))
    host = subprocess.check_output(["rustc", "--print", "host-tuple"], text=True).strip()
    subprocess.run(["cargo", "build", "--locked", "--release"], cwd=crate, env=env, check=True)
    meta = json.loads(subprocess.check_output(
        ["cargo", "metadata", "--locked", "--format-version", "1", "--filter-platform", host],
        cwd=crate, env=env))
    ext = {"darwin": "lib_countin_dsp.dylib", "win32": "_countin_dsp.dll"}.get(sys.platform, "lib_countin_dsp.so")
    binary = Path(meta["target_directory"]) / "release" / ext
    module = dest / ("_countin_dsp" + sysconfig.get_config_var("EXT_SUFFIX"))
    shutil.copyfile(binary, module.with_suffix(".tmp"))
    module.with_suffix(".tmp").replace(module)
    with (dest / "LICENSE-DSP.txt").open("w", encoding="utf-8") as notices:
        for folder in ("signalsmith", "signalsmith/dsp"):
            print(folder, file=notices)
            print((crate / "vendor" / folder / "LICENSE.txt").read_text(encoding="utf-8"), file=notices)
        for dep in meta["packages"]:
            if dep["source"] is None:
                continue
            folder = Path(dep["manifest_path"]).parent
            files = [folder / "LICENSE-MIT"] if (folder / "LICENSE-MIT").is_file() else [folder / "LICENSE"]
            if (folder / "LICENSE-UNICODE").is_file():
                files.append(folder / "LICENSE-UNICODE")
            print(dep["name"], dep["version"], file=notices)
            for path in files:
                print(path.read_text(encoding="utf-8"), file=notices)
    print(module)


if __name__ == "__main__":
    build(Path(__file__).resolve().parents[1])
