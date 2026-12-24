# t3-code-orchestrator

Local orchestration, quota failover, handoff ledgers, and monitoring tools built around T3 Code.

This project is unofficial and is not affiliated with T3 Code.

## What problem it solves

T3 Code lets you run threads and subagents across several model providers, yet each thread still tracks its own state and stops when a single subscription plan hits its limit. When you run several long-lived domain threads and parallel workers, you quickly hit four problems. A plan runs out while you are away and leaves the main thread stuck. A second copy of a task starts while the first is still running or after a crash. Cross-thread messages lose track of who owns an assignment or whether a human actually approved an action. Scheduled routines end up turned on in two schedulers at once.

I built `t3-code-orchestrator` to keep those checks in local scripts and SQLite ledgers outside the models. Every command uses Python's standard library and Node's built-in SQLite module, with no model calls inside the control scripts themselves.

## How it differs from plain T3 Code

Plain T3 Code gives you threads, `delegate_task`, scheduled tasks, and provider switching inside the app. This repo adds an external local control plane on top of it.

- Multi-plan routing and pre-tool checks pick a model and effort from task difficulty and fresh `quota-axi` readings, and reject mismatched targets, excluded models, or exhausted plans before `delegate_task` runs.
- Unattended quota failover rotates the Hub and configured Second Mate threads across plans when a window drops below its floor or a turn stops on a plan limit, while respecting active turns, pending questions, manual Hub picks, and cooldowns.
- Bound handoff envelopes reserve each task ID, revision slot, and optional human approval quote in a local SQLite ledger before `t3_thread_send` runs, and verify readback against T3's own database.
- Local worker dispatch and DAG batches add file locks, SHA-256 receipt checks, exclusive resource leases, and prerequisite rechecks.
- Read-only monitoring, recovery linking, host binding, and routine ownership checks inspect T3's local database and external schedulers without mutating T3 threads.

## Architecture

One Hub thread talks to the user and assigns domain work to long-lived Second Mate threads. Second Mates split work across short-lived Crew Mate workers and report back with an `Evidence:` line. Local control tools sit beside T3 Code to enforce routing, rotate models on quota limits, deliver routine reports, and audit live state.

```mermaid
flowchart TD
    User["User"] --> Hub["Hub thread (First Mate)"]
    Hub -->|"mate-message TASK"| MateA["Second Mate: backend"]
    Hub -->|"mate-message TASK"| MateB["Second Mate: frontend"]
    Hub -->|"mate-message TASK"| MateC["Second Mate: ops"]
    MateA -->|"delegate_task / agent-dispatch / crew-batch"| CrewA["Crew Mates"]
    MateB -->|"delegate_task / agent-dispatch / crew-batch"| CrewB["Crew Mates"]
    MateC -->|"delegate_task / agent-dispatch / crew-batch"| CrewC["Crew Mates"]
    MateA -->|"mate-message DONE + Evidence"| Hub
    MateB -->|"mate-message DONE + Evidence"| Hub
    MateC -->|"mate-message DONE + Evidence"| Hub

    subgraph Local["Local control scripts"]
        Router["agent-route & t3-delegate-guard"]
        Failover["plan-failover & plan-failover-t3.mjs"]
        Deliver["t3-hub-deliver & routine-owners"]
        Audit["mate-status & mate-recovery"]
    end

    T3DB[("~/.t3/userdata/statev2.sqlite")]
    Audit -. "read-only" .-> T3DB
    Failover -. "queue & configure via T3 CLI bundle" .-> Hub
    Deliver -. "queue-only reports" .-> Hub
```

## Quick start

Requirements: Python 3.11 or newer, Node 22.13 or newer for unflagged `node:sqlite` support in the JS adapter and tests, and an installed T3 Code build for live operations.

Install the CLI symlinks and starter config files:

```sh
git clone https://github.com/azizu06/t3-code-orchestrator.git
cd t3-code-orchestrator
./install.sh
```

`install.sh` checks `~/.local/bin` for conflicting commands first, symlinks the 14 commands from `bin/` into `~/.local/bin`, and copies any missing starter files from `examples/config/` into `~/.config/t3-orchestrator/`. Make sure `~/.local/bin` is on your `PATH`.

If you prefer installing the Python package into a virtual environment with `python3 -m pip install -e .`, also copy `examples/config/*.json` into `~/.config/t3-orchestrator/` and set `T3_ORCHESTRATOR_BIN_DIR` to the bin directory containing the installed entrypoints so `agent-dispatch` and `plan-worker` can locate sibling commands.

Before running live T3 commands:

1. Replace the placeholder thread, group, and project IDs in `~/.config/t3-orchestrator/hierarchy.json`, `hub-deliver.json`, and `routine-group.json` with your real IDs from T3 Code.
2. Provide a `quota-axi` executable on `PATH` for `agent-route --pick`, `plan-failover`, and `t3-delegate-guard` quota checks. `quota-axi` is an external CLI outside this repository. Any adapter that prints the JSON shape below for `--json` works:

```json
{
  "generatedAt": "2026-01-01T00:00:00Z",
  "providers": [
    {
      "provider": "codex",
      "state": {"status": "fresh", "refreshedAt": "2026-01-01T00:00:00Z"},
      "quotaSemantics": {
        "effectiveAvailability": [
          {
            "scope": "all_models",
            "status": "known",
            "effectivePercentRemaining": 75,
            "selection": {"spendPriority": 50}
          }
        ]
      },
      "windows": []
    }
  ]
}
```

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

## Configuration

All personal values live under `~/.config/t3-orchestrator/` by default. Set `T3_ORCHESTRATOR_CONFIG_DIR` and `T3_ORCHESTRATOR_STATE_DIR` to relocate config and state. Read-only helpers honor `T3CODE_HOME` when your T3 directory is not `~/.t3`, while live `plan-failover` writes and `t3-hub-deliver` projection checks reject a `T3CODE_HOME` that differs from `~/.t3` so writes and receipt verification always use the same database.

Starter examples with invented IDs are in `examples/config/`:

- `hierarchy.json` defines your Hub thread ID, Second Mate role names and thread IDs, the T3 sidebar group ID, and the explicit `managed_failover_roles` allowlist. Adding a new role to `roles` documents ownership without giving it automatic switch authority until you also add it to `managed_failover_roles`.
- `routing.json` and `dispatch-rules.json` map task kinds, three-axis scores, and difficulty tiers to models, efforts, and quota floors for `agent-route`.
- `failover.json` sets an optional markdown `pause_file` for `plan-failover` and `mate-status --check`.
- `delegate-guard.json` configures per-provider quota floors, minimum runway seconds, and native model exclusions for `t3-delegate-guard`.
- `hub-deliver.json` and `quiet-windows.json` configure the Hub thread ID, digest cadence, timezone, optional pause file, and quiet windows for `t3-hub-deliver`.
- `routine-owners.json` maps every recurring job across `launchd`, Codex app, Claude app, T3 scheduled tasks, and cloud snapshots, along with `launchd_ignore_prefixes` and `launchd_owned_prefixes`.
- `routine-group.json` configures the T3 project ID and target `Routines` group for `routine-group`.

## Command list

| Command | Role |
| --- | --- |
| `agent-route` | Deterministic model and effort selection from task difficulty or three-axis score, plus `--pick` quota ranking and `--check-rules` / `--repair-rules`. |
| `t3-delegate-guard` | Pre-tool hook for Claude Code, Codex, Devin, and `acp-mcp-call` shell calls. Validates targets, `T3-PIN` lines, policy exclusions, and fresh quota floors. |
| `plan-failover` | Quota rotation and single-shot limit recovery for managed Hub and Second Mate threads with no model calls. Supports `--dry-run`, `--watch-active`, and `--check-adapter`. |
| `agent-dispatch` | Locked multi-plan CLI worker dispatcher with SHA-256 replay protection, exclusive resource leases, and single-slot Antigravity locking. |
| `plan-worker` | Bounded Grok and Gemini CLI worker runner that strips metered API keys and writes checksummed receipts. Uses provider non-interactive approval flags, so only run scoped trusted tasks with it. |
| `crew-batch` | Bounded DAG scheduler for up to 3 concurrent read-only local analyses with dependency acceptance checks and rechecks on completion. Passes `--read-only` to `agent-dispatch` so only CLIs with enforced read-only modes run. |
| `prompt-intake` | Narrow `UserPromptSubmit` hook that splits simple public explanation or calculation prompts while blocking private or mixed requests. |
| `mate-message` | Builds deterministic `t3_thread_send` JSON envelopes for Hub and Second Mate handoffs, reserves intent slots in SQLite, and checks `--source` human approval quotes. |
| `mate-status` | Read-only T3 SQLite status and audit snapshot, `--inbox` report viewer, `--reviewed` closeout attestation, and `--check` minute monitor with debounced escalation. |
| `mate-recovery` | Lists failed or interrupted T3 subagents for a role and links a verified later completion with a SHA-256 proof. Never dispatches workers. |
| `t3-hub-deliver` | Durable spool, deduplication ledger, credential and amount scrubber, quiet window checks, digest batcher, and SQLite projection reconciler for Hub reports. |
| `routine-owners` | Read-only ownership checker across `launchd`, Codex app, Claude app, T3 scheduled tasks, and cloud snapshots. |
| `routine-group` | Moves newly bound T3 scheduled-task threads into a configured `Routines` group once while preserving manual moves. |
| `routine-host` | Binds scheduled automation to a machine's local hardware or `/etc/machine-id` fingerprint so copied configs cannot double-run on another host. |

## Tests

Run the full Python and Node test suite from a clean clone under a temporary `HOME`:

```sh
python3 tests/run_all.py
```

The runner isolates `HOME`, strips live `T3_ORCHESTRATOR_*` and `T3CODE_*` environment variables, runs the Python unit and subprocess tests with invented fixtures, and runs both Node adapter contract suites in `tests/test_plan_adapter.mjs` and `tests/test_plan_catalog.mjs`. No live T3 server, provider quota, or private repo is needed.

## Limits and platform notes

- Tested against T3 Code `0.1.17`. Several tools read T3's internal SQLite projection tables in `~/.t3/userdata/statev2.sqlite` read-only, and `js/plan-failover-t3.mjs` imports the local T3 CLI bundle after checking its module bindings. A T3 upgrade that renames tables or CLI exports will cause `plan-failover --check-adapter` and live reads to fail closed until updated.
- Native T3 calls and provider-native subagents can bypass `t3-delegate-guard`, `mate-message`, and `agent-dispatch`. Hook coverage also depends on the provider harness. Treat local ledgers and `mate-status` as visibility and guardrails, and still verify external side effects directly.
- Live `plan-failover` execution targets the macOS T3 Code desktop bundle by default unless `PLAN_FAILOVER_T3_APP` points to a compatible bundle. `routine-owners` checks for `launchd` and the Claude desktop app, and `t3-hub-deliver` default desktop notifications via `osascript`, only run on macOS. `routine-host` works on both macOS via `ioreg` and Linux via `/etc/machine-id`, and `t3-hub-deliver` accepts a custom `T3_HUB_DELIVER_NOTIFY` command. The full offline test suite runs on both macOS and Linux in CI.
- Quota ranking and failover expect `quota-axi` on `PATH` returning its JSON provider availability schema.

## License

MIT. See [LICENSE](LICENSE).
