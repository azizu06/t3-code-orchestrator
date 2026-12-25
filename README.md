# t3-code-orchestrator

**Talk to one T3 Code thread. It runs the crew.**

[![CI status](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml)

Local scripts and role contracts for running an autonomous agent hierarchy on top of T3 Code. You talk to one First Mate thread (`hub`). It splits work into contracted tasks for persistent Second Mates and single-job Crew Mates, verifies evidence before reporting anything done, and leaves watching, bounded recovery and plan switching to deterministic scripts that spend zero model tokens.

<img alt="Illustration: each agent thread is a line. Hub assigns checkout-bug to backend, backend launches crew-1, crew-1 hits 429 and moves to Codex with its worktree intact, and the checked result returns to hub." src="docs/assets/demo-loop.svg" width="720">

<sub>Illustration.</sub>

## What it does

- **Runs a three-level crew from one thread.** `first-mate init` creates or adopts your Hub and Second Mate threads in T3 Code, installs agent-neutral role files for First Mate, Second Mate and Crew Mate, and caps delegation depth at three levels.
- **Tracks every task in one SQLite ledger.** Each task has a validated contract with `done_when` checks, `allowed_scope`, `effects` and `retry_limit` stored in `handoffs.sqlite` (mode `0600`). A worker's `DONE` stays `reported` until the parent checks the evidence and delivers it.
- **Watches, recovers and switches plans with zero model tokens.** `first-mate watch` reads live T3 state, continues interrupted workers on the same thread, moves quota-hit threads to an eligible plan, replaces dead workers only after the old run stops, and escalates `BLOCKED` at the retry limit.
- **Rebuilds after any restart and guards delegation.** `first-mate start` restores a fresh First Mate or Second Mate thread from disk and live T3 state. Optional tools handle pre-tool delegation checks (`t3-delegate-guard`), quiet-window Hub reports (`t3-hub-deliver`) and single-host scheduling (`routine-host`, `routine-owners`, `routine-group`).

## Quick start

```sh
git clone https://github.com/azizu06/t3-code-orchestrator.git
cd t3-code-orchestrator
./install.sh
~/.local/bin/first-mate demo
```

`first-mate demo` runs the contract gate, quota failover and parent verification loop offline against a fake T3 with zero setup and zero tokens. Keep the clone where it is, since `install.sh` links its commands into `~/.local/bin`.

To preview live setup without modifying T3 or writing files:

```sh
~/.local/bin/first-mate init --project /path/to/repo --second-mates backend,ops
```

### Set up with your agent

Paste this into your coding agent. It follows [AGENTS.md](AGENTS.md), which covers requirements, dry runs, live opt-ins and rollback.

```text
Set up t3-code-orchestrator.
Clone this repo and follow
its AGENTS.md:
https://github.com/azizu06/t3-code-orchestrator
Run offline checks and dry
runs first. Ask me before
you create threads, turn on
watching or plan switching,
change runtime mode, schedule
jobs or edit my hooks.
```

## Demo

<img alt="Terminal recording: first-mate demo shows the contract gate, quota failover and verification loop offline, agent-route ranks plans by quota, and first-mate status summarizes waiting, in-flight and blocked tasks." src="docs/assets/demo.gif" width="720">

The recording runs the real commands against invented stand-in fixtures (`first-mate demo` uses the built-in fake T3, `agent-route --pick` reads an invented `quota-axi` output, and `first-mate status --offline` reads an invented local ledger). [`scripts/demo/show.py`](scripts/demo/show.py) narrows the `agent-route` output to fit the terminal window.

## How it works

You talk to the First Mate thread inside T3 Code. Local scripts own the ledger, message envelopes, watching and recovery beside it.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#ededea', 'primaryTextColor': '#141413', 'primaryBorderColor': '#77776f', 'lineColor': '#77776f', 'edgeLabelBackground': '#ededea', 'tertiaryTextColor': '#141413'}}}%%
flowchart TD
    person[Person] --> hub[First Mate: hub]
    hub -->|TASK + contract| sm[Second Mate]
    sm -->|TASK + contract| cm[Crew Mate]
    cm -->|DONE + Evidence| sm
    sm -->|Verified DONE| hub
    ledger[(handoffs.sqlite)] <--> watch[first-mate watch]
    watch -->|continue, switch, wake| t3[T3 Code /mcp]
    t3 <--> cm
    t3 ~~~ space["<br/><br/><br/>"]
    style space fill:none,stroke:none
```

All eight protocol verbs (`TASK`, `ACK`, `UPDATE`, `ASK`, `ANSWER`, `BLOCKED`, `DONE`, `FAILED`) share one task ID and move between adjacent levels (or directly between First Mate and a Crew Mate on small one-off tasks). When a Crew Mate asks a question, it climbs until a level with authority answers, and the answer returns down the same path. See [commands](docs/commands.md#a-handoff).

## How recovery works

When `first-mate watch` spots a failed or stalled worker, it runs a bounded five-step ladder with one idempotent request ID per task and attempt (automatic continue, plan switching and worker replacement are each opt-in):

1. Classify the error: quota, transient provider or server error, stuck, crashed, waiting on a person, finished unreported, or real task failure.
2. Continue the same T3 thread (when `auto_continue` is on) so conversation history and worktree edits stay intact.
3. On a quota error (when `auto_plan_switch` is on), move that thread to the next unconstrained provider in T3's live catalog via `t3_thread_configure` and continue it.
4. If the thread cannot be continued or switched (and `auto_replace` is on), stop the old run, verify it is terminal and archived, and launch a replacement in the same `existing_worktree` with the original contract and permission mode.
5. At `retry_limit`, escalate one `BLOCKED` wake up to the parent and First Mate with a sanitized summary and one recommendation.

Full rules and cross-session deduplication details live in [recovery](docs/recovery.md).

## What it will not do

- Never restarts a failed task with `effects: external`. The parent checks what already happened first.
- Never restarts or answers a worker waiting on a human question or a T3 permission approval.
- Never reports a task finished without an `Evidence:` line and parent verification on that exact report revision.
- Role files instruct workers never to send external messages, submit forms, spend money, merge PRs, delete data or publish without an explicit human approval quote and bounded scope, and scripts validate approval quotes on `TASK` contracts.
- Never discards uncommitted or unlanded worktree edits.
- Never enables thread creation, watching, auto-continue, plan switching, replacement or `full-access` runtime mode without opt-in.

## Make it yours

| Change | Where |
| --- | --- |
| Opt-ins, default `runtime_mode`, watcher timeouts and pause file | `first-mate.json` |
| Hub and Second Mate thread IDs, group ID and `managed_failover_roles` | `hierarchy.json` |
| Model tiers, efforts and quota floors for `agent-route` | `dispatch-rules.json` |
| Floors and model exclusions for the optional delegation hook | `delegate-guard.json` |
| Dated quiet windows for Hub reports | `quiet-windows.json` |
| Single-owner map for recurring jobs | `routine-owners.json` |

Config lives in `~/.config/t3-orchestrator/`. `install.sh` skips `first-mate.json` and `hierarchy.json` so a fresh install never adopts placeholder IDs. Run `first-mate init --apply` to write them, or inspect [`examples/config/`](examples/config). For example, `first-mate.json` keeps every autonomous action off until you opt in:

```json
{
  "runtime_mode": "approval-required",
  "opt_ins": {
    "create_threads": false,
    "watcher_enabled": false,
    "auto_continue": false,
    "auto_plan_switch": false,
    "auto_replace": false,
    "hooks_enabled": false
  }
}
```

Pause all watching, launches, answers and recovery at any time with `touch ~/.config/t3-orchestrator/disabled`. Undo setup with `first-mate init --undo`. See [configuration](docs/configuration.md).

## Requirements and verification

- Python 3.11 or newer and Node 22.13 or newer.
- Tested against T3 Code `0.1.17`. Live `/mcp` commands verify server identity and required tools before mutating anything.
- The `first-mate` CLI, `/mcp` client, SQLite ledger, watcher and offline test suite work on macOS and Linux. Live `plan-failover` bundle checks and macOS `launchd` checks target macOS.
- `first-mate` plan switching uses T3's live `orchestrator_capabilities` catalog order and does not call `quota-axi`. The optional [`quota-axi`](docs/quota-axi.md) command on `PATH` (supplied by you) is used by `agent-route --pick`, `plan-failover` and `t3-delegate-guard`.

What has been verified:

- **Live on isolated T3 Code `0.1.17`:** OAuth pairing (`js/t3-mcp.mjs login`), idempotent `first-mate init --apply --create-threads`, `first-mate doctor`, live model switching (`t3_thread_configure`), the live T3 replacement primitives (`t3_thread_organize` archive plus `t3_thread_launch` into `existing_worktree` preserving uncommitted files and `clientRequestId` lookup), catching an interrupted worker and continuing it once on the same thread via `first-mate watch --apply --auto-continue`, parent `task verify --run-checks` and `task deliver`, and rebuilding Hub state with `first-mate start --role hub`.
- **End to end with `FakeT3Client`:** all ten spec scenarios in [`tests/test_first_mate_e2e.py`](tests/test_first_mate_e2e.py), including automatic quota-error plan switching and full `_replace_worker` ladder replacement, plus watcher crash deduplication, retry-limit `BLOCKED` escalation, `effects: external` halt, multi-hop question/answer routing, Hub replacement rebuild, T3 unreachable unknown state, and evidence/check rejection.

See [T3 capabilities](docs/t3-capabilities.md) and [limits](docs/limits.md) for what scripts can call directly vs what requires an in-thread agent turn.

## Relationship to FirstMate

This project borrows architecture ideas and T3 `/mcp` protocol patterns from [kunchenguid/firstmate](https://github.com/kunchenguid/firstmate) (MIT, Copyright (c) 2026 Kun Chen, see [NOTICES.md](NOTICES.md)). It targets T3 Code only and keeps the footprint small. If you want tmux or multi-terminal backends, multi-host supervision outside T3 Code, or the full FirstMate runtime, use `kunchenguid/firstmate`.

## Development

```sh
python3 tests/run_all.py
sh scripts/demo/record.sh    # rebuild demo.gif (needs vhs)
sh scripts/motion.sh         # rebuild social-preview.png (needs rsvg-convert)
```

Tests run under an isolated temporary `HOME` with invented data. The hero animation is a self-contained SVG in [`docs/assets/demo-loop.svg`](docs/assets/demo-loop.svg). More: [commands](docs/commands.md), [recovery](docs/recovery.md), [operations](docs/operations.md).

---

[MIT license](LICENSE). Attribution in [NOTICES.md](NOTICES.md). An independent project, not affiliated with or endorsed by T3 Code or FirstMate.
