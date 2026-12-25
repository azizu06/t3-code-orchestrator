#!/bin/sh
# Rebuild the social preview image from motion/social.svg. Needs rsvg-convert.
set -eu
REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
OUT=$REPO/docs/assets
rsvg-convert -o "$OUT/social-preview.png" "$REPO/motion/social.svg"
