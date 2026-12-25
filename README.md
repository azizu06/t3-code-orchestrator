<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <img alt="t3-code-orchestrator. Keep your T3 Code agent team working when a plan runs out." src="docs/assets/hero-light.svg" width="100%">
</picture>
</p>

<p align="center">
  <a href="https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml"><img alt="CI status" src="https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-5b4bdb"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="AGENTS.md">Agent setup</a> ·
  <a href="docs/configuration.md">Configuration</a>
</p>

Local scripts that run beside T3 Code. When a subscription plan runs low, they move your agent threads to one with quota left, keep a record of who owns each task and show what needs you. Routing, switching and monitoring make no model calls of their own.

<p align="center">
  <img alt="Illustration: the Hub thread's plan runs low, plan-failover switches it to another plan, the Hub hands a task to the backend thread and it comes back done with evidence." src="docs/assets/demo-loop.gif" width="600">
  <br><sub>Illustration. <a href="docs/assets/demo-loop.mp4">MP4</a></sub>
</p>

- **Switches plans.** `plan-failover` moves your Hub and team threads off a plan that is low or out, between turns. You [turn it on](AGENTS.md#5-turn-on-live-switching) after a dry run.
- **Picks a plan per job.** `agent-route --pick` ranks eligible plans and shows the quota left on each.
- **Tracks handoffs.** You talk to one Hub thread. It gives work to Second Mate threads, and a task only counts as done with an `Evidence:` line.
- **Shows what is stuck.** `mate-status` flags open questions, failed turns and lost reports.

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
Set up t3-code-orchestrator for me. Clone https://github.com/azizu06/t3-code-orchestrator and follow its AGENTS.md. Run the offline checks and dry runs first. Ask me before you schedule anything, turn on live switching or edit my hooks.
```

## The real commands

<p align="center">
  <img alt="Terminal recording: agent-route ranks eligible plans and shows the quota left on each, plan-failover previews moving two threads off a plan at 6 percent, and mate-status lists four roles" src="docs/assets/demo.gif" width="720">
</p>

This recording runs the real commands, and [`scripts/demo/show.py`](scripts/demo/show.py) shortens and reformats their output. The quota readings, threads and T3 app behind them are invented stand-ins.

## How it works

Your agents run inside T3 Code, and the scripts run beside it on the same machine.

```mermaid
flowchart LR
    quota[quota-axi] -->|plan levels| route[agent-route]
    quota --> failover[plan-failover]
    failover -->|sets model| t3[T3 Code]
    db[(T3 database)] -->|read only| status[mate-status]
    message[mate-message] -->|records| ledger[(ledger)]
```

A handoff from the Hub to a Second Mate:

```mermaid
sequenceDiagram
    participant H as Hub
    participant L as mate-message
    participant M as Second Mate
    H->>L: TASK checkout-bug
    Note over L: reserved in the ledger
    H->>M: send the built message
    M->>L: DONE with an Evidence line
    M->>H: send the built reply
```

## Compared with plain T3 Code

| | T3 Code 0.1.17 | With the orchestrator |
| --- | --- | --- |
| A plan runs out | You switch the model | Switches on its own once you [enable and schedule it](AGENTS.md#5-turn-on-live-switching) |
| Choosing a plan for a job | You choose | `agent-route --pick` ranks them using live quota |
| Delegation checks | No quota-floor hook | An optional [pre-tool hook](docs/operations.md#delegation-hook) rejects bad targets and spent plans |
| Work sent between threads | Messages | `mate-message` logs each task, and a DONE needs evidence |
| Scheduled jobs | T3 scheduled tasks | Also checks no job runs in two schedulers |

## Requirements and compatibility

- Python 3.11 or newer and Node 22.13 or newer.
- Tested with T3 Code 0.1.17. Live commands stop safely on a version they can't verify.
- Live plan switching needs the T3 Code desktop app on macOS. Offline checks also run on Linux.
- Quota checks need a [`quota-axi` command](docs/quota-axi.md), which isn't part of this repo.
- Plans covered: Claude, Devin, Codex, Antigravity and Grok. See [limits](docs/limits.md), including what can bypass the checks.

## Development

```sh
python3 tests/run_all.py
python3 scripts/art.py       # banner and social image
sh scripts/demo/record.sh    # terminal recording, needs vhs
sh scripts/motion.sh         # animation, needs Node and ffmpeg
```

Tests run under a temporary `HOME` with invented data. The animation source is [`motion/index.html`](motion/index.html), built with [HyperFrames](https://github.com/heygen-com/hyperframes). More: [commands](docs/commands.md), [configuration](docs/configuration.md), [operations](docs/operations.md).

---

[MIT license](LICENSE). An independent project, not affiliated with T3 Code.
