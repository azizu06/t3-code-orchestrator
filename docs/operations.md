# Operations

Installing, configuring, dry runs, live switching, scheduling and rollback are all in [AGENTS.md](../AGENTS.md).

## Delegation hook

`install.sh` does not register `t3-delegate-guard` for you. Add it as a `PreToolUse` command hook, using its full path, in `~/.claude/settings.json` for Claude Code or `~/.codex/hooks.json` for Codex (pass `--codex` there):

```json
{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "/full/path/to/.local/bin/t3-delegate-guard"}]}]}}
```

It rejects mismatched targets, excluded models and plans under their floor. When it cannot confirm a quota or a call, it warns and lets the call through.

## Install as a Python package

If you prefer installing the Python package into a virtual environment with `python3 -m pip install -e .`, also copy `examples/config/*.json` into `~/.config/t3-orchestrator/` and set `T3_ORCHESTRATOR_BIN_DIR` to the bin directory containing the installed entrypoints so `agent-dispatch` and `plan-worker` can locate sibling commands.
