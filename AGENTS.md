# Setup guide for agents

Follow this to install, check and, only if your user says yes, run `t3-code-orchestrator`. Steps 1 to 4 change no thread, schedule or hook: they add links and configs under your user's home, and the dry runs read quota and threads. Step 5 changes how your user's agents behave.

## Ask your user first

Get a clear yes for each of these, one at a time:

- passing `--force` to `install.sh`, which replaces existing commands of the same name
- running `routine-host bind`
- creating any `launchd`, cron or other scheduled job
- creating `enable-hub` or `enable-mates`, which turns on live model switching
- editing `~/.claude/settings.json`, `~/.codex/hooks.json` or any other hook file
- sending a handoff, or running `t3-hub-deliver` without `--dry-run`

## Requirements

| Need | Check | Needed for |
| --- | --- | --- |
| Python 3.11 or newer | `python3 -V` | everything |
| Node 22.13 or newer | `node -v` | plan switching and tests |
| T3 Code desktop app 0.1.17 | `defaults read "$(ls -d '/Applications/T3 Code'*.app)/Contents/Info" CFBundleShortVersionString` | live commands. A version that can't be verified fails closed. With two T3 apps installed, set `PLAN_FAILOVER_T3_APP` to one. |
| `git` and `sqlite3` | `command -v git sqlite3` | cloning, and finding thread IDs |
| macOS | `uname` prints `Darwin` | live plan switching. Offline checks also run on Linux. |
| A `quota-axi` command on `PATH` | `command -v quota-axi` | `agent-route --pick`, switching, quota checks. It isn't part of this repo and nothing here installs it. Your user supplies one that meets the [contract](docs/quota-axi.md). |

Missing `quota-axi` or T3 Code is fine for steps 1 to 3.

## 1. Install

```sh
git clone https://github.com/azizu06/t3-code-orchestrator.git
cd t3-code-orchestrator
./install.sh
export PATH="$HOME/.local/bin:$PATH"
```

Expected: `Linked 14 commands in <home>/.local/bin and initialized 9 config files in <home>/.config/t3-orchestrator.` and exit 0. A second run prints `initialized 0 config files`.

It links `bin/*` into `~/.local/bin`, so the clone must stay where it is. It copies missing example configs and never overwrites a config. `Refusing to overwrite existing commands` with exit 1 means you should show your user the names and ask.

## 2. Check offline

Run these before changing any config. None of them needs T3 Code, `quota-axi` or a network. `--check-adapter` starts the installed T3 app's binary to check it, without reading threads.

| Command | Expected | Exit |
| --- | --- | --- |
| `agent-route --kind review --difficulty medium` | a line starting `ROUTE v1 kind=review`. A `MULTI-PLAN:` hint may print first and is not an error. | 0 |
| `agent-route --check-rules` | `dispatch rules are valid` | 0 |
| `python3 tests/run_all.py` | ends `All Python and Node tests passed.` | 0 |
| `plan-failover --check-adapter` | with T3 Code installed: `T3 CLI bindings verified offline.` Without it: `T3 adapter unavailable.` | 0 or 1 |

## 3. Expected results before configuration

These are normal on a fresh install and are not faults to fix:

| Command | Result | Exit |
| --- | --- | --- |
| `agent-route --pick --kind review --difficulty medium` without `quota-axi` | `quota-axi was not found on PATH` or `no usable quota data` | 2 |
| `plan-failover --dry-run` with no live data | `plan-failover: check failed (RuntimeError)` or another error name in the brackets | 1 |
| `mate-status` with no T3 database | `"alerts": ["snapshot unavailable OperationalError"]` | 1 |
| `routine-host status` before binding | `Routine scheduling inactive on this host. Check routine-host status before migrating.` | 1 |

If your user only wanted an offline install, stop here and report.

## 4. Configure and dry run

Config lives in `~/.config/t3-orchestrator/`. The [configuration reference](docs/configuration.md) describes each file. Replace the invented IDs in:

- `hierarchy.json`: the sidebar group ID, the Hub and Second Mate thread IDs, and `managed_failover_roles`, the only roles that may be switched. The Hub's key must stay `hub`. `backend`, `frontend` and `ops` are examples, so rename or remove them to match your user's threads.
- `hub-deliver.json`: the Hub thread ID and time zone
- `routine-group.json`: your project and group IDs

To find IDs, ask your user, then read T3's database without writing to it. `unable to open database` means T3 Code has no data for this user yet, so stop here.

```sh
sqlite3 -readonly ~/.t3/userdata/statev2.sqlite \
  "select thread_id, project_id, title, json_extract(payload_json, '\$.group.id')
   from orchestration_v2_projection_threads where deleted_at is null"
```

Show your user the IDs you picked. Then run the dry checks, which change no thread:

| Command | Good result | Exit |
| --- | --- | --- |
| `agent-route --pick --kind review --difficulty medium` | a ranked list of plans | 0 |
| `plan-failover --check-adapter` | `T3 CLI bindings verified offline.` | 0 |
| `plan-failover --dry-run` | one line per role, either `current plan usable` or the switch it would make | 0 |
| `mate-status` | JSON with your roles under `"roles"` and an `"alerts"` list | 0 |

Show your user the `plan-failover --dry-run` output before going on.

## 5. Turn on live switching

Only after your user has seen the dry run and said yes to each item.

```sh
routine-host bind      # this machine may run scheduled jobs
routine-host status
mkdir -p ~/.config/t3-orchestrator/plan-failover
touch ~/.config/t3-orchestrator/plan-failover/enable-mates   # Second Mates
touch ~/.config/t3-orchestrator/plan-failover/enable-hub     # the Hub
```

Then schedule these jobs:

| Job | How often |
| --- | --- |
| `plan-failover --watch-active` | every 2 minutes |
| `mate-status --check` | every minute |
| `t3-hub-deliver --scan-inbox` | every 5 minutes, only if your user wants Hub reports |

On macOS, save one file per job as `~/Library/LaunchAgents/local.t3o.<job>.plist`. Jobs don't get your shell's `PATH`, so list the folders that hold `node`, `python3` and `quota-axi`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>local.t3o.plan-failover</string>
  <key>ProgramArguments</key>
  <array><string>/Users/YOU/.local/bin/plan-failover</string><string>--watch-active</string></array>
  <key>StartInterval</key><integer>120</integer>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/Users/YOU/.local/bin:/opt/homebrew/bin:/usr/bin:/bin</string></dict>
</dict></plist>
```

Load it with `launchctl bootstrap gui/$(id -u) <file>` and remove it with `launchctl bootout gui/$(id -u) <file>`.

`mate-status --check` prints nothing. It exits 0 when it ran or is paused, 1 when it couldn't read your roles and 2 on a machine that isn't bound. Delegation checks are optional and set up with the [delegation hook](docs/operations.md#delegation-hook).

## 6. Pause and roll back

| Goal | Do this |
| --- | --- |
| Pause switching | `touch ~/.config/t3-orchestrator/plan-failover/disabled` |
| Pause Hub reports | `mkdir -p ~/.local/state/t3-orchestrator/t3-hub-deliver && touch ~/.local/state/t3-orchestrator/t3-hub-deliver/hold` |
| Turn switching off | remove `enable-hub` and `enable-mates` |
| Uninstall | remove the scheduled jobs and hook entry you added, then the links in `~/.local/bin` that point into the clone, then `~/.config/t3-orchestrator` and `~/.local/state/t3-orchestrator` if your user doesn't want them |

A thread that was already switched keeps its new model until your user changes it in T3 Code.

## What each command reads and writes

State is under `~/.local/state/t3-orchestrator/`.

| Command | Reads | Writes or sends |
| --- | --- | --- |
| `agent-route` | config, `quota-axi` with `--pick` | a last-good copy of the dispatch rules in config |
| `plan-failover --dry-run` | config, `quota-axi`, T3 threads | a lock file in state |
| `plan-failover` when enabled | the same | changes thread models and sends a continue message in T3 Code |
| `mate-status` | T3's database, read-only, and local state | nothing |
| `mate-status --check` | the same | snapshots and reports in state |
| `mate-message` | config, state, the message on stdin | a ledger entry. It prints a `t3_thread_send` call and sends nothing itself. |
| `t3-hub-deliver` | config, state, T3's database | a report to the Hub thread and its queue in state |
| `routine-host bind` | the machine ID | `routine-host/owner` in state |

`agent-dispatch`, `plan-worker` and `crew-batch` start other coding CLIs and spend your user's plan quota, so run them only when asked. See [commands](docs/commands.md) and [limits](docs/limits.md).
