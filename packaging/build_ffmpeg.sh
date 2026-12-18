#!/bin/sh
# LGPL ffmpeg/ffprobe for the bundle: audio formats only, LAME linked statically, no network, no GPL parts.
set -eu
VER=9.1
SHA256=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433
ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK=$ROOT/build/ffmpeg
LAME=$(brew --prefix lame)
mkdir -p "$WORK/lame" "$ROOT/bin"

# A folder holding only the .a files makes the linker take LAME and its mpg123 dependency statically.
install -m 644 "$LAME/lib/libmp3lame.a" "$(brew --prefix mpg123)/lib/libmpg123.a" "$WORK/lame/"
cd "$WORK"
if [ ! -d ffmpeg-$VER ]; then
  curl -fsSL -o ffmpeg.tar.xz https://ffmpeg.org/releases/ffmpeg-$VER.tar.xz
  echo "$SHA256  ffmpeg.tar.xz" | shasum -a 256 -c -
  tar xJf ffmpeg.tar.xz
fi
cd ffmpeg-$VER
./configure --prefix="$WORK/out" --disable-everything --disable-autodetect --disable-network --disable-doc \
  --disable-debug --enable-static --disable-shared --disable-ffplay \
  --enable-zlib --enable-libmp3lame --extra-cflags="-I$LAME/include -mmacosx-version-min=12.0" \
  --extra-ldflags="-L$WORK/lame -mmacosx-version-min=12.0" \
  --enable-protocol=file,pipe,fd \
  --enable-demuxer=mp3,flac,mov,wav,aiff,ogg,pcm_f32le,image2 \
  --enable-muxer=mp3,flac,ipod,mp4,wav,pcm_f32le \
  --enable-decoder=mp3,mp3float,flac,alac,aac,ac3,eac3,vorbis,opus,pcm_u8,pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,pcm_f64le,pcm_s16be,pcm_s24be,pcm_s32be,pcm_f32be,pcm_f64be,png,mjpeg \
  --enable-encoder=libmp3lame,flac,alac,pcm_s16le,pcm_s24le,pcm_f32le \
  --enable-parser=mpegaudio,flac,aac,ac3,vorbis,opus,png,mjpeg \
  --enable-filter=aresample,aformat,anull,null,format,scale \
  --enable-swresample --enable-swscale --extra-libs="-lmpg123"
make -j"$(sysctl -n hw.ncpu)" ffmpeg ffprobe
cp ffmpeg ffprobe "$ROOT/bin/"
cp COPYING.LGPLv2.1 "$ROOT/bin/FFMPEG-LICENSE.txt"
"$ROOT/bin/ffmpeg" -hide_banner -version | head -1
# The MP3 muxer needs image dimensions even when it just copies the cover.
# Without zlib, configure silently drops the requested PNG decoder.
for decoder in eac3 png mjpeg; do
  "$ROOT/bin/ffmpeg" -hide_banner -decoders | awk -v name="$decoder" '
    $2 == name { print; found = 1 }
    END { if (!found) { print "Missing decoder: " name > "/dev/stderr"; exit 1 } }'
done
