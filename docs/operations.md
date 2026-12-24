# Running it live

Before running live T3 commands:

1. Replace the placeholder thread, group, and project IDs in `~/.config/t3-orchestrator/hierarchy.json`, `hub-deliver.json`, and `routine-group.json` with your real IDs from T3 Code.
2. Put a `quota-axi` executable on `PATH`. The [quota contract](quota-axi.md) shows the JSON it has to print.

Bind the machine that is allowed to run scheduled jobs and automatic delivery:

```sh
routine-host bind
routine-host status
```

Run a dry check on your routing and T3 bindings before turning automation on:

```sh
agent-route --kind review --difficulty medium
plan-failover --check-adapter
plan-failover --dry-run
mate-status
```

Turn on unattended model rotation only after `plan-failover --dry-run` matches what you expect:

```sh
mkdir -p ~/.config/t3-orchestrator/plan-failover
touch ~/.config/t3-orchestrator/plan-failover/enable-mates
touch ~/.config/t3-orchestrator/plan-failover/enable-hub
```

To run unattended checks continuously, schedule `plan-failover --watch-active` every two minutes, `mate-status --check` every minute, and `t3-hub-deliver --scan-inbox` every few minutes with `launchd` on macOS or cron on Linux.

To pause automatic switching at any time, run `touch ~/.config/t3-orchestrator/plan-failover/disabled`. To pause Hub report delivery, run `touch ~/.local/state/t3-orchestrator/t3-hub-deliver/hold`.

## Delegation hook

`install.sh` does not register `t3-delegate-guard` for you. Add it as a `PreToolUse` command hook, using its full path, in `~/.claude/settings.json` for Claude Code or `~/.codex/hooks.json` for Codex (pass `--codex` there):

```json
{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "/full/path/to/.local/bin/t3-delegate-guard"}]}]}}
```

It rejects mismatched targets, excluded models and plans under their floor. When it cannot confirm a quota or a call, it warns and lets the call through.

## Install as a Python package

If you prefer installing the Python package into a virtual environment with `python3 -m pip install -e .`, also copy `examples/config/*.json` into `~/.config/t3-orchestrator/` and set `T3_ORCHESTRATOR_BIN_DIR` to the bin directory containing the installed entrypoints so `agent-dispatch` and `plan-worker` can locate sibling commands.
