# Operations

Installing, pairing `/mcp`, dry runs, live opt-ins, scheduling and rollback are in [AGENTS.md](../AGENTS.md). Recovery rules are in [recovery.md](recovery.md).

## Delegation hook

`install.sh` and `first-mate init` do not edit your provider hook files automatically. To enable `t3-delegate-guard`, add it as a `PreToolUse` command hook using its full path in `~/.claude/settings.json` for Claude Code or `~/.codex/hooks.json` for Codex (pass `--codex` there):

```json
{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "/full/path/to/.local/bin/t3-delegate-guard"}]}]}}
```

When `opt_ins.hooks_enabled` is `true` in `first-mate.json`, `first-mate doctor` checks whether `t3-delegate-guard` is linked and registered in those files.

`t3-delegate-guard` rejects mismatched targets, excluded models and plans under their floor. When it cannot confirm a quota or a call, it warns and lets the call through.

## Install as a Python package

If you install the Python package into a virtual environment with `python3 -m pip install -e .`, copy the starter configs you need from `examples/config/` (skipping `first-mate.json` and `hierarchy.json`, which `first-mate init --apply` creates) into `~/.config/t3-orchestrator/` and set `T3_ORCHESTRATOR_BIN_DIR` to the bin directory containing the installed entrypoints so `agent-dispatch` and `plan-worker` can find sibling commands.
