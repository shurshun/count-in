"""Install the optional out-of-process effects host with uv on a user's computer."""
# /// script
# requires-python = ">=3.12"
# ///
from pathlib import Path
import os
import subprocess
import sys


def install():
    if sys.platform == "darwin":
        base = Path.home()/"Library"/"Application Support"
    elif os.name == "nt":
        base = Path(os.environ["APPDATA"])
    else:
        raise SystemExit("This host requires macOS or Windows.")
    root = base/"Count-In"/"PluginHost-1"
    if not root.exists():
        subprocess.run(["uv","venv","--python","3.12",str(root)],check=True)
    python = root/("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(["uv","pip","install","--python",str(python),"--only-binary",":all:",
                    "pedalboard==0.9.26","numpy==2.5.5"],check=True)


if __name__ == "__main__":
    install()
