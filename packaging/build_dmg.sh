#!/bin/bash
set -euo pipefail
app="$1"
name="$(basename "$app" .app)"
[[ "$name" == Count-In || "$name" == 'Count-In Dev' ]]
test -x "$app/Contents/MacOS/Count-In"
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
uv venv --python 3.12 "$temp/tools"
uv pip install --python "$temp/tools/bin/python" --only-binary :all: --require-hashes -r packaging/dmg-requirements.txt
swift packaging/dmg.swift "$name" assets/icons/light/png/Count-In-512.png "$temp/background@2x.png"
sips -z 400 640 "$temp/background@2x.png" --out "$temp/background.png" >/dev/null
"$temp/tools/bin/dmgbuild" -s packaging/dmg.py -D "app=$app" -D "background=$temp/background.png" "$name" "$2"
hdiutil verify "$2"
