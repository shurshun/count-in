#!/bin/sh
# Pin the Core Audio shutdown fix for blocking playback.
set -eu
rev=628552cae0e9fefc3d035cc86ad93fa7574928cf
dir=$1
src=${2:-"$dir/source"}
if [ ! -d "$src/.git" ]; then
    git init -q "$src"
    git -C "$src" fetch --depth=1 https://github.com/PortAudio/portaudio.git "$rev"
    git -C "$src" checkout --detach FETCH_HEAD
fi
test "$(git -C "$src" rev-parse HEAD)" = "$rev"
git -C "$src" diff --quiet HEAD
cmake -S "$src" -B "$dir/build" -DCMAKE_BUILD_TYPE=Release -DPA_BUILD_SHARED_LIBS=ON -DPA_USE_JACK=OFF -DCMAKE_OSX_ARCHITECTURES=arm64
cmake --build "$dir/build" --parallel 4
cp -L "$dir/build/libportaudio.dylib" "$dir/libportaudio.dylib"
cp "$src/LICENSE.txt" "$dir/LICENSE-PortAudio.txt"
