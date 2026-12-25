# Setup guide for agents

Follow these steps in order to install, verify and, with your user's approval, enable `t3-code-orchestrator`. Steps 1 to 3 modify no T3 threads, schedules or hooks. Steps 4 and 5 change live T3 threads and automation.

## Ask your user first

Get an explicit yes for each action before running it:

- passing `--force` to `install.sh` or `first-mate init`
- running `node js/t3-mcp.mjs login` to pair a local T3 `/mcp` token
- passing `--create-threads` to `first-mate init --apply`
- setting `--runtime-mode full-access` (default is `approval-required`)
- turning on `--enable-watcher`, `--enable-auto-continue`, `--enable-auto-plan-switch`, or `--enable-auto-replace`
- creating any `launchd` or cron schedule, or running `routine-host bind`
- editing `~/.claude/settings.json`, `~/.codex/hooks.json` or any hook file
- creating `enable-hub` or `enable-mates` for `plan-failover`, or running `t3-hub-deliver` without `--dry-run`

## Requirements

| Need | Check | Needed for |
| --- | --- | --- |
| Python 3.11+ | `python3 -V` | all commands |
| Node 22.13+ | `node -v` | `/mcp` client, plan switching, tests |
| T3 Code `0.1.17` | `command -v t3 \|\| test -x ~/.t3/bin/t3` | live `first-mate` commands (server identity and tool gate fail closed on mismatches) |
| `git` | `command -v git` | clone and worktree tasks |
| `quota-axi` (optional) | `command -v quota-axi` | quota-aware `first-mate` plan switching, `agent-route --pick`, `plan-failover`, and `t3-delegate-guard`. Supplied by the user per [docs/quota-axi.md](docs/quota-axi.md). Without `quota-axi`, `first-mate` plan switching uses `plan_preference` in `first-mate.json` or T3's live catalog order without downgrading tiers. |

Missing T3 Code or `quota-axi` is fine through step 2.

## 1. Install

```sh
git clone https://github.com/azizu06/t3-code-orchestrator.git
cd t3-code-orchestrator
./install.sh
export PATH="$HOME/.local/bin:$PATH"
```

Done when stdout prints `Linked 16 commands in <home>/.local/bin and initialized 8 config files in <home>/.config/t3-orchestrator.` and exits `0`.

`install.sh` symlinks `bin/*` into `~/.local/bin`, so keep the clone in place. It skips `first-mate.json` and `hierarchy.json` so placeholder IDs are never adopted. If it exits `1` with `Refusing to overwrite existing commands`, show the conflicting names to your user and ask before passing `--force`.

## 2. Check offline and preview init

Run these before touching T3 Code:

| Command | Expected | Exit |
| --- | --- | --- |
| `first-mate demo` | prints steps 1 to 3 ending `reported -> verified -> delivered` | 0 |
| `first-mate doctor --offline` | `python` and `node` are `[OK]`; uninitialized config/hierarchy are `[WARN]` | 0 |
| `agent-route --kind review --difficulty medium` | line starting `ROUTE v1 kind=review` | 0 |
| `python3 tests/run_all.py` | ends `All Python and Node tests passed.` (Node's fake MCP test binds a loopback port on `127.0.0.1`) | 0 |
| `first-mate init --project /path/to/workspace --second-mates backend,ops` | prints dry-run plan with `runtime_mode: approval-required`, all opt-ins off, off switch and undo, without writing files | 0 |

Show the dry-run plan to your user. If they only asked for an offline install and dry run, stop here and report.

## 3. Authenticate T3 `/mcp`

Ask your user first, then pair a local `0600` OAuth token against the running T3 server:

```sh
node js/t3-mcp.mjs login --access full-access
node js/t3-mcp.mjs status
```

Expected: JSON with `"ok": true`, `"serverVersion"`, and `"toolCount"`. Exit `1` means T3 is unreachable or transport failed; exit `3` means OAuth or tool refusal; exit `4` means credentials are missing/invalid or the capability gate refused.

## 4. Apply setup and verify live

After your user confirms which opt-ins they want, run `first-mate init --apply` with only those flags:

```sh
first-mate init --apply \
  --project /path/to/workspace \
  --second-mates backend,ops \
  --create-threads
```

Add `--enable-watcher`, `--enable-auto-continue`, `--enable-auto-plan-switch`, `--enable-auto-replace`, `--enable-hooks`, or `--runtime-mode <mode>` only for options your user approved. Running `first-mate init --apply` twice adopts existing live threads without creating duplicates.

Verify live state before scheduling anything:

| Command | Expected | Exit |
| --- | --- | --- |
| `first-mate doctor` | all checks `[OK]` (or `[INFO]` for optional `quota-axi`) | 0 |
| `first-mate start --role hub` | prints `T3 server: reachable` and installed role contract path | 0 |
| `first-mate status` | prints `T3: reachable`, real automation state (`OFF`, `ON (...)`, or `PAUSED`), schedule status, and task queues | 0 |
| `first-mate watch --report-only` | JSON with `"status": "ok"`, `"wakes": {"sent": []}`, and zero T3 mutations | 0 |

Load the installed role contracts from `~/.config/t3-orchestrator/roles/` (`first-mate.md`, `second-mate.md`, `crew-mate.md`) in the corresponding T3 threads.

## 5. Schedule automation (optional, ask first)

`first-mate watch` runs one cycle per invocation. To keep supervision running automatically, preview and install the opt-in repeating schedule only after your user has reviewed `first-mate watch --report-only` and said yes:

```sh
first-mate schedule install               # dry-run preview (macOS launchd, Linux systemd user timer or cron)
first-mate schedule install --apply       # installs and loads the 60s repeating watcher
first-mate schedule status
```

To remove the repeating watcher schedule at any time, run `first-mate schedule remove` (or `first-mate init --undo`, which also removes it). For multi-host setups running legacy recurring jobs, bind the host first:

```sh
routine-host bind
routine-host status
```

Recommended intervals:

| Job | Command | Interval |
| --- | --- | --- |
| Hierarchy watcher | `first-mate schedule install --apply` (`first-mate watch --apply`) | every 60 seconds |
| Legacy Hub/Mate plan failover (macOS) | `plan-failover --watch-active` | every 120 seconds (needs `enable-hub` / `enable-mates`; `plan_switch_owner` prevents overlap with `first-mate watch`) |
| Hub digest delivery (optional) | `t3-hub-deliver --scan-inbox` | every 300 seconds |

Delegation guard hooks are optional and never auto-edited by `install.sh` or `first-mate init`. See [docs/operations.md](docs/operations.md#delegation-hook).

## 6. Pause, undo, and rollback

| Goal | Command |
| --- | --- |
| Pause all `first-mate` mutations immediately | `touch ~/.config/t3-orchestrator/disabled` |
| Resume after pause | `rm ~/.config/t3-orchestrator/disabled` |
| Remove repeating watcher schedule | `first-mate schedule remove` |
| Undo `first-mate init` (keeps T3 threads and `handoffs.sqlite`, removes managed watcher schedule, clears `managed_failover_roles`) | `first-mate init --undo` |
| Pause legacy `plan-failover` | `touch ~/.config/t3-orchestrator/plan-failover/disabled` |
| Pause `t3-hub-deliver` | `mkdir -p ~/.local/state/t3-orchestrator/t3-hub-deliver && touch ~/.local/state/t3-orchestrator/t3-hub-deliver/hold` |
| Uninstall | unload any scheduled jobs, remove any hook entry you added, remove the `~/.local/bin` symlinks into this clone, and optionally remove `~/.config/t3-orchestrator` and `~/.local/state/t3-orchestrator` |

## Exit codes

- `first-mate`: `0` success (or cleanly paused on `watch`/`recover`), `1` refusal, failed check, or error, `2` CLI usage error.
- `js/t3-mcp.mjs`: `0` success, `1` transport/unreachable or runtime error, `2` CLI usage error, `3` tool or OAuth refusal, `4` credential, contract, or capability gate refusal, `7` ambiguous mutation outcome (reconcile before retry).

## What each command reads and writes

State lives under `~/.local/state/t3-orchestrator/`.

| Command | Reads | Writes or sends |
| --- | --- | --- |
| `first-mate init` (dry run) | config, local toolchain checks | nothing |
| `first-mate init --apply` | config, T3 `/mcp` (if `--create-threads`) | `first-mate.json`, `roles/*.md` (`0600`), `handoffs.sqlite` (`0600`), `hierarchy.json` and idle T3 threads (if `--create-threads`) |
| `first-mate doctor` | config, ledger permissions, T3 `/mcp` | nothing |
| `first-mate start` / `status` | `handoffs.sqlite`, T3 `/mcp` | nothing |
| `first-mate task create` / `ack` / `update` / `done` / `verify` / `deliver` | config, `handoffs.sqlite` | `handoffs.sqlite` |
| `first-mate task launch` / `answer` | config, `handoffs.sqlite`, T3 `/mcp` | `handoffs.sqlite` and T3 thread launch or message |
| `first-mate watch --report-only` | config, `handoffs.sqlite`, T3 `/mcp` | sends nothing to T3; records incidents and pending wakes locally in `handoffs.sqlite` |
| `first-mate watch --apply` / `recover --apply` | config, `handoffs.sqlite`, T3 `/mcp` | `handoffs.sqlite` and opted-in T3 continue, configure, archive, replace, or wake calls |
| `first-mate wake ack` | `handoffs.sqlite` | marks wake acknowledged in `handoffs.sqlite` |
| `agent-plan plan` | config, brief, tracked file names, T3 `/mcp`, `devin models`, `quota-axi` | `plans/`, `model-table.json`; spends quota on one planner call |
| `agent-plan next` / `done` | `plans/`, T3 SQLite (read-only), `quota-axi`, free memory | `plans/`, `model-outcomes.jsonl`; prints launch calls and sends nothing |
| `plan-failover` / `t3-hub-deliver` / `mate-status` | config, T3 SQLite/CLI, `quota-axi` | see [docs/commands.md](docs/commands.md) |

`agent-dispatch`, `plan-worker` and `crew-batch` start coding CLIs that spend quota; run them only when asked.
