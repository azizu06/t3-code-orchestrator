# t3-code-orchestrator

**Plan switching, tracked handoffs, monitoring and guardrails for a team of T3 Code agents.**

[![CI status](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml)

Local scripts that run beside T3 Code. They pick and switch plans across your subscriptions, record handoffs between your Hub and Second Mates, watch for stuck or failed work, and guard delegation and recurring jobs. Routing, switching and monitoring make no model calls of their own.

<img alt="Illustration: each agent thread is a line. The Hub's Claude plan runs low, plan-failover moves it to Devin, the Hub hands backend a task, and it comes back done with 42 tests passing." src="docs/assets/demo-loop.svg" width="720">

<sub>Illustration.</sub>

## What it does

- **Picks and switches plans.** `agent-route --pick` ranks eligible plans for a job by quota and spend priority. `plan-failover` moves your Hub and listed Second Mate threads off a plan that is low or out, between turns, once you [turn it on](AGENTS.md#5-turn-on-live-switching). Automatic switching covers only the Hub and Second Mate roles you list; workers get a plan picked when they start.
- **Tracks the hierarchy and handoffs.** `mate-message` builds handoff envelopes and logs each task in SQLite; a task only counts as done with an `Evidence:` line. The scripts track the hierarchy, they do not create the agents or make decisions for the Hub.
- **Watches for stuck, failed or unreported work.** `mate-status` flags open questions, stalls, failed turns and lost reports. `mate-recovery` lists failed workers and links a verified replacement; it never restarts or dispatches them. `t3-hub-deliver` spools and batches Hub reports around quiet windows.
- **Guards delegation and recurring jobs.** `t3-delegate-guard` rejects delegations to excluded models or plans under their floor. `routine-host`, `routine-owners` and `routine-group` bind scheduled jobs to one machine, check for duplicate owners and group routine threads.

## Quick start

```sh
git clone https://github.com/azizu06/t3-code-orchestrator.git
cd t3-code-orchestrator
./install.sh
~/.local/bin/agent-route \
  --kind review --difficulty medium
```

The last command prints a model and effort for a review job, with no setup needed. Keep the clone, since `install.sh` links its commands into `~/.local/bin`.

### Set up with your agent

Paste this into your coding agent. It follows [AGENTS.md](AGENTS.md), which covers checks, configuration and rollback.

```text
Set up t3-code-orchestrator.
Clone this repo and follow
its AGENTS.md:
https://github.com/azizu06/t3-code-orchestrator
Run offline checks and dry
runs first. Ask me before
you schedule anything, turn
on live switching or edit
my hooks.
```

## Demo

<img alt="Terminal recording: agent-route ranks eligible plans and shows the quota left on each, plan-failover previews moving two threads off a plan at 6 percent, and mate-status lists four roles" src="docs/assets/demo.gif" width="720">

`agent-route` orders plans by the spend priority `quota-axi` reports, so the fullest plan isn't always first. The recording runs the real commands, and [`scripts/demo/show.py`](scripts/demo/show.py) shortens and reformats their output. The quota readings, threads and T3 app behind them are invented stand-ins.

## Make it yours

| Change | Where |
| --- | --- |
| Which models each difficulty may use, and per-model quota floors | `dispatch-rules.json` |
| Quota floors for the optional delegation hook | `delegate-guard.json` |
| Your roles, and which ones may be switched | `hierarchy.json` |
| Dated quiet windows for Hub reports, once `quiet_windows_file` is set | `quiet-windows.json` |
| Which scheduler owns each recurring job | `routine-owners.json` |

For example, with the hook installed this `delegate-guard.json` rejects delegations to Fable, and to Claude below 20 percent:

```json
{
  "floors": {"grok": 40, "claude": 20},
  "excluded_native_models": {"claudeAgent": ["fable"]},
  "min_runway_seconds": 900
}
```

Files live in `~/.config/t3-orchestrator/`. The plans that switching covers are fixed in code. See [configuration](docs/configuration.md).

## How it works

Your agents run inside T3 Code, and the scripts run beside it on the same machine.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#ededea', 'primaryTextColor': '#141413', 'primaryBorderColor': '#77776f', 'lineColor': '#77776f', 'edgeLabelBackground': '#ededea', 'tertiaryTextColor': '#141413'}}}%%
flowchart TD
    quota[quota-axi] --> route[agent-route]
    quota --> failover[plan-failover]
    failover -->|sets model| t3[T3 Code]
    t3 --> db[(T3 database)]
    db -->|read only| status[mate-status]
    status ~~~ space["<br/><br/><br/>"]
    style space fill:none,stroke:none
```

The [handoff sequence](docs/commands.md#a-handoff) shows how a task goes out and comes back.

## Compared with plain T3 Code

| Plain T3 Code | With these scripts |
| --- | --- |
| You switch models when a plan runs out | Switching is automatic once [turned on](AGENTS.md#5-turn-on-live-switching) |
| Threads pass work as messages | Each task is logged, and done needs evidence |
| Nothing checks a plan before delegating | An optional [hook](docs/operations.md#delegation-hook) rejects spent plans |

## Requirements and compatibility

- Python 3.11 or newer and Node 22.13 or newer.
- Tested with T3 Code 0.1.17. Live commands stop safely on a version they can't verify.
- Live plan switching needs the T3 Code desktop app on macOS. Offline checks also run on Linux.
- Quota checks need a [`quota-axi` command](docs/quota-axi.md), which isn't part of this repo.
- Plans covered: Claude, Devin, Codex, Antigravity and Grok. See [limits](docs/limits.md), including what can bypass the checks.

## Development

```sh
python3 tests/run_all.py
sh scripts/demo/record.sh    # terminal recording, needs vhs
sh scripts/motion.sh         # social preview image, needs rsvg-convert
```

Tests run under a temporary `HOME` with invented data. The hero animation is a self-contained SVG in [`docs/assets/demo-loop.svg`](docs/assets/demo-loop.svg). More: [commands](docs/commands.md), [operations](docs/operations.md).

---

[MIT license](LICENSE). An independent project, not affiliated with T3 Code.
