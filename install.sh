#!/bin/sh
# Install CLI wrappers into ~/.local/bin and copy missing example configs into ~/.config/t3-orchestrator.
set -eu

FORCE=0
if [ "${1:-}" = "--force" ]; then
  FORCE=1
elif [ "$#" -gt 0 ]; then
  echo "Usage: $0 [--force]" >&2
  exit 2
fi

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN_DIR="${T3_ORCHESTRATOR_BIN_DIR:-$HOME/.local/bin}"
CFG_DIR="${T3_ORCHESTRATOR_CONFIG_DIR:-$HOME/.config/t3-orchestrator}"

mkdir -p "$BIN_DIR" "$CFG_DIR"

if [ "$FORCE" -ne 1 ]; then
  conflicts=""
  for tool in "$REPO_DIR"/bin/*; do
    [ -f "$tool" ] || continue
    name=$(basename "$tool")
    dest="$BIN_DIR/$name"
    if [ -e "$dest" ] || [ -L "$dest" ]; then
      current=$(readlink "$dest" 2>/dev/null || true)
      if [ "$current" != "$tool" ]; then
        conflicts="$conflicts $name"
      fi
    fi
  done
  if [ -n "$conflicts" ]; then
    echo "Refusing to overwrite existing commands in $BIN_DIR:$conflicts" >&2
    echo "Remove those files, set T3_ORCHESTRATOR_BIN_DIR, or re-run with --force." >&2
    exit 1
  fi
fi

installed=0
for tool in "$REPO_DIR"/bin/*; do
  [ -f "$tool" ] || continue
  name=$(basename "$tool")
  ln -sf "$tool" "$BIN_DIR/$name"
  installed=$((installed + 1))
done

copied=0
for sample in "$REPO_DIR"/examples/config/*.json; do
  [ -f "$sample" ] || continue
  name=$(basename "$sample")
  case "$name" in
    first-mate.json|hierarchy.json) continue ;;
  esac
  if [ ! -e "$CFG_DIR/$name" ]; then
    cp "$sample" "$CFG_DIR/$name"
    copied=$((copied + 1))
  fi
done

echo "Linked $installed commands in $BIN_DIR and initialized $copied config files in $CFG_DIR."
