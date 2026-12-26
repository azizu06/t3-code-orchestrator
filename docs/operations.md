# Operations

Installing, pairing `/mcp`, dry runs, live opt-ins, scheduling and rollback are in [AGENTS.md](../AGENTS.md). Recovery rules are in [recovery.md](recovery.md).

## Delegation hook

`install.sh` and `first-mate init` do not edit your provider hook files automatically. To enable `t3-delegate-guard`, add it as a `PreToolUse` command hook using its full path in `~/.claude/settings.json` for Claude Code or `~/.codex/hooks.json` for Codex (pass `--codex` there):

```json
{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "/full/path/to/.local/bin/t3-delegate-guard"}]}]}}
```

When `opt_ins.hooks_enabled` is `true` in `first-mate.json`, `first-mate doctor` checks whether `t3-delegate-guard` is linked and registered in those files.

`t3-delegate-guard` rejects mismatched targets, excluded models and plans under their floor. When it cannot confirm a quota or a call, it warns and lets the call through.

## Hub dispatch budget and sleep limit

`t3-delegate-guard --hub-guard` is a second, opt-in `PreToolUse` hook. Add it beside the first one (add `--codex` for Codex):

```json
{"matcher": "*", "hooks": [{"type": "command", "command": "/full/path/to/.local/bin/t3-delegate-guard --hub-guard"}]}
```

- **Hub budget.** In the thread named `hub` in `hierarchy.json`, it counts shell commands, file edits, browser and GUI calls since the last message a person typed. Dispatch, thread reads, file reads, `first-mate`, `mate-*`, `quota-axi` and `agent-route` are free. From call 5 it warns and names the Second Mate that owns the work. After call 12 it blocks.
- **Hub queue.** A `t3_thread_send` with `mode: "queue"` requires a `WAITS-BECAUSE:` line naming the result, file, tab or live system it depends on. Start a separate `delegate_task` for independent work. To get a reminder when a send returns `delivery: "queued"`, also register the same command under `PostToolUse` with a matcher for the T3 send tool, such as `mcp__t3-code__t3_thread_send`.
- **Override.** `t3-delegate-guard --hub-override "<reason>"` logs the reason to `t3-delegate-guard/hub-overrides.jsonl` in the state directory and allows 12 more calls until the next user message. If the log cannot be written, it allows none.
- **Sleep limit.** In every T3 thread it rejects a single in-turn wait over 600 seconds, such as `sleep 43200`, a Python `time.sleep`, or a sleep or `wait_agent` tool call. Use T3's `schedule_task` or a completion wake.
- **Everyone else.** Second Mates, Crew Mates and native subagents have no call budget.

Set `hub_budget` (`warn`, `block`) and `max_sleep_seconds` in `delegate-guard.json`. To match calls to owners by topic, add `"domains": {"<role>": ["word", ...]}` to `hierarchy.json`; without it the warning names a role only when the call mentions it, and otherwise lists all of them. The `disabled` and `advisory` files in `delegate-guard/` apply to this mode too. If T3's database or the hierarchy file cannot be read, calls pass.

## Install as a Python package

If you install the Python package into a virtual environment with `python3 -m pip install -e .`, copy the starter configs you need from `examples/config/` (skipping `first-mate.json` and `hierarchy.json`, which `first-mate init --apply` creates) into `~/.config/t3-orchestrator/` and set `T3_ORCHESTRATOR_BIN_DIR` to the bin directory containing the installed entrypoints so `agent-dispatch` and `plan-worker` can find sibling commands.
