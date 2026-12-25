# t3-code-orchestrator

**Talk to one T3 Code thread. It runs the crew.**

[![CI status](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml)

Local scripts and role contracts for running an agent team inside T3 Code. You talk to one First Mate thread (`hub`). It turns requests into contracted tasks for persistent Second Mates and single-job Crew Mates, verifies evidence before reporting anything done, and leaves watching, bounded recovery and plan switching to local scripts that spend zero model tokens.

<img alt="Illustration: each agent thread is a line. Hub assigns checkout-bug to backend, backend launches crew-1, crew-1 hits 429 and moves to Codex with its worktree intact, and the checked result returns to hub." src="docs/assets/demo-loop.svg" width="720">

<sub>Illustration.</sub>

## What it looks like

You send a plain request in your Hub thread. You never touch the worker threads unless one needs your decision.

```text
You:   Update get_release_banner() in src/release_info.py according to the
       instructions inside that file, and add a passing unittest.

Hub:   Task dispatched to backend. Waiting for the report.

Hub:   What should RELEASE_CODENAME be? The crew needs it to implement
       get_release_banner() returning "Release: <codename>".

You:   Use the release codename 'aurora-1'.

Hub:   Done. src/release_info.py updated with RELEASE_CODENAME='aurora-1'
       and tests/test_release_info.py added. 1 test passed, verified
       independently.
```

Behind that chat, Hub wrote a contract in SQLite, sent it to the `backend` Second Mate, routed the worker's missing-codename question up to you and back down, waited for the Crew Mate to pass the test, and checked the test itself before replying done. That transcript comes from an isolated T3 Code `0.1.17` run.

## What it does

- **Runs a three-level crew from one thread.** `first-mate init` creates or adopts your Hub and Second Mate threads in T3 Code, installs role contracts for First Mate, Second Mate and Crew Mate, and caps delegation depth at three levels.
- **Tracks every task in one SQLite ledger.** Each task carries a validated contract with `done_when` checks, `allowed_scope`, `effects` and `retry_limit` stored in `handoffs.sqlite` with mode `0600`. A worker's `DONE` stays `reported` until the parent checks the evidence and delivers it.
- **Watches, recovers and switches plans with zero model tokens.** `first-mate watch` reads live T3 state, continues interrupted workers on the same thread, moves quota-hit threads to an eligible plan without silently dropping to a weaker tier, replaces dead workers only after the old run stops, and escalates `BLOCKED` at the retry limit.
- **Runs on a schedule and rebuilds after restarts.** `first-mate schedule install` sets up an opt-in repeating watcher on macOS `launchd` and Linux `systemd` or `cron`, and `first-mate start` restores a fresh Hub or Second Mate thread from disk and live T3 state.

## Quick start

```sh
git clone https://github.com/azizu06/t3-code-orchestrator.git
cd t3-code-orchestrator
./install.sh
~/.local/bin/first-mate demo
```

`first-mate demo` runs the contract gate, quota failover and parent verification loop offline against a fake T3 with zero setup and zero tokens. Keep the clone where it is, since `install.sh` links its commands into `~/.local/bin`.

To preview live setup without changing T3 or writing files:

```sh
~/.local/bin/first-mate init --project /path/to/repo --second-mates backend,ops
```

To keep `first-mate watch` running every minute after you enable watching, preview and install the repeating schedule:

```sh
~/.local/bin/first-mate schedule install          # dry run
~/.local/bin/first-mate schedule install --apply  # macOS launchd, Linux systemd or cron
```

### Set up with your agent

Paste this into your coding agent. It follows [AGENTS.md](AGENTS.md), which covers requirements, dry runs, live opt-ins, scheduling and rollback.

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

The recording runs the real commands against invented stand-in fixtures. `first-mate demo` uses the built-in fake T3, `agent-route --pick` reads invented `quota-axi` output, and `first-mate status --offline` reads an invented local ledger. [`scripts/demo/show.py`](scripts/demo/show.py) narrows the `agent-route` output to fit the terminal window.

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

All eight protocol verbs (`TASK`, `ACK`, `UPDATE`, `ASK`, `ANSWER`, `BLOCKED`, `DONE`, `FAILED`) share one task ID and move between adjacent levels, or directly between First Mate and a Crew Mate on small one-off tasks. When a Crew Mate asks a question, it climbs until a level with authority answers, and the answer returns down the same path. See [commands](docs/commands.md#a-handoff).

## How recovery works

When `first-mate watch` spots a failed or stalled worker, it runs a bounded five-step ladder with one idempotent request ID per task and attempt. Automatic continue, plan switching and worker replacement are each opt-in.

1. Classify the error: quota, transient provider or server error, stuck, crashed, waiting on a person, finished unreported, or task failure.
2. Continue the same T3 thread when `auto_continue` is on so conversation history and worktree edits stay intact.
3. On a quota error when `auto_plan_switch` is on, move that thread to an eligible alternate provider and continue it. When `quota-axi` and `dispatch-rules.json` exist, switching follows `agent-route` quota ranking and floors. Otherwise it follows `plan_preference` or live catalog order, and it never silently drops to a weaker model tier.
4. If the thread cannot be continued or switched and `auto_replace` is on, stop the old run, confirm it is terminal and archived, and launch a replacement in the same worktree with the original contract and permission mode.
5. At `retry_limit`, escalate one `BLOCKED` wake up to the parent and First Mate with a sanitized summary and one recommendation.

Full failure classes, T3 tool details, cross-session deduplication and single-owner switch arbitration live in [recovery](docs/recovery.md) and [T3 capabilities](docs/t3-capabilities.md).

## What it will not do

- Never restarts a failed task with `effects: external`. The parent checks what already happened first.
- Never restarts or answers a worker waiting on a human question or a T3 permission approval.
- Never reports a task finished without an `Evidence:` line and parent verification on that exact report revision.
- Role contracts instruct workers never to send external messages, submit forms, spend money, merge PRs, delete data or publish without an explicit human approval quote and bounded scope, and scripts validate approval quotes on `TASK` contracts.
- Never discards uncommitted or unlanded worktree edits.
- Never enables thread creation, watching, scheduling, auto-continue, plan switching, replacement or `full-access` runtime mode without opt-in.
- Never lets `first-mate watch` and `plan-failover` both switch the same thread.

## Make it yours

| Change | Where |
| --- | --- |
| Opt-ins, `runtime_mode`, `plan_preference`, `plan_switch_owner` and watcher timeouts | `first-mate.json` |
| Hub and Second Mate thread IDs, group ID and `managed_failover_roles` | `hierarchy.json` |
| Model tiers, efforts and quota floors for `agent-route` | `dispatch-rules.json` |
| Floors and model exclusions for the optional delegation hook | `delegate-guard.json` |
| Dated quiet windows for Hub reports | `quiet-windows.json` |
| Single-owner map for recurring jobs | `routine-owners.json` |

Config lives in `~/.config/t3-orchestrator/`. `install.sh` skips `first-mate.json` and `hierarchy.json` so a fresh install never adopts placeholder IDs. Run `first-mate init --apply` to write them, or inspect [`examples/config/`](examples/config).

Pause all watching, launches, answers and recovery at any time with `touch ~/.config/t3-orchestrator/disabled`. Remove the repeating watcher schedule with `first-mate schedule remove`, or undo setup and schedule together with `first-mate init --undo`. See [configuration](docs/configuration.md).

## Requirements and verification

- Python 3.11 or newer and Node 22.13 or newer.
- Tested against T3 Code `0.1.17`. Live `/mcp` commands verify server identity and required tools before mutating anything.
- The `first-mate` CLI, `/mcp` client, SQLite ledger, watcher, schedule installer and offline test suite work on macOS and Linux. Legacy `plan-failover` bundle checks target macOS.
- The optional [`quota-axi`](docs/quota-axi.md) command on `PATH` enables quota-aware `first-mate` plan switching, `agent-route --pick`, `plan-failover` and `t3-delegate-guard`. Without it, `first-mate` uses `plan_preference` or live catalog order while keeping the model tier floor.

What has been verified:

- **Live on isolated T3 Code `0.1.17`:** real agents acting from the role files across three consecutive runs covering a plain end-to-end Hub to Second Mate to Crew Mate task, a worker question climbing to Hub and returning down, and a deliberately interrupted worker continued by `first-mate watch`, plus watcher-driven cross-provider plan switching and full watcher-driven worker replacement keeping uncommitted worktree files and permission mode intact.
- **End to end with `FakeT3Client`:** all spec scenarios in [`tests/test_first_mate_e2e.py`](tests/test_first_mate_e2e.py) plus schedule installation, tier-preserving switching and single-owner arbitration in [`tests/test_gaps_schedule_tier_ownership.py`](tests/test_gaps_schedule_tier_ownership.py).

See [T3 capabilities](docs/t3-capabilities.md) and [limits](docs/limits.md) for script and agent boundaries.

## Relationship to FirstMate

This project borrows architecture ideas and T3 `/mcp` protocol patterns from [kunchenguid/firstmate](https://github.com/kunchenguid/firstmate), MIT licensed, Copyright (c) 2026 Kun Chen, see [NOTICES.md](NOTICES.md). It targets T3 Code only and keeps the footprint small. If you want tmux or multi-terminal backends, multi-host supervision outside T3 Code, or the full FirstMate runtime, use `kunchenguid/firstmate`.

## Development

```sh
python3 tests/run_all.py
sh scripts/demo/record.sh    # rebuild demo.gif (needs vhs)
sh scripts/motion.sh         # rebuild social-preview.png (needs rsvg-convert)
```

Tests run under an isolated temporary `HOME` with invented data. The hero animation is a self-contained SVG in [`docs/assets/demo-loop.svg`](docs/assets/demo-loop.svg). More: [commands](docs/commands.md), [recovery](docs/recovery.md), [operations](docs/operations.md).

---

[MIT license](LICENSE). Attribution in [NOTICES.md](NOTICES.md). An independent project, not affiliated with or endorsed by T3 Code or FirstMate.
