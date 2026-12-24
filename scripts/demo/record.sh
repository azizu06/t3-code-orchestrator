#!/bin/sh
# Rebuild docs/assets/demo.gif. Needs vhs (https://github.com/charmbracelet/vhs) and jq.
set -eu
REPO=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
DEMO=$(mktemp -d)
trap 'rm -rf "$DEMO"' EXIT
python3 "$REPO/scripts/demo/fixtures.py" "$DEMO"
cd "$REPO"
env -i PATH="$DEMO/bin:$REPO/bin:$PATH" HOME="$DEMO" TERM=xterm-256color LANG=en_US.UTF-8 \
  PLAN_FAILOVER_T3_APP="$DEMO/T3Demo.app" vhs scripts/demo/demo.tape
