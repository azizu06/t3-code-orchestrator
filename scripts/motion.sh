#!/bin/sh
# Rebuild docs/assets/demo-loop.gif and .mp4 from motion/index.html. Needs Node and ffmpeg.
set -eu
REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
OUT=$REPO/docs/assets
(cd "$REPO/motion" && DO_NOT_TRACK=1 npx -y hyperframes@0.10.58 render --output "$OUT/demo-loop.mp4" --quality standard)
ffmpeg -v error -y -i "$OUT/demo-loop.mp4" -vf "fps=12,split[a][b];[a]palettegen=max_colors=64[p];[b][p]paletteuse=dither=none" -loop 0 "$OUT/demo-loop.gif"
