# t3-code-orchestrator

**Keep a team of T3 Code agents working when a subscription plan runs out.**

[![CI status](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/azizu06/t3-code-orchestrator/actions/workflows/ci.yml)

Local scripts that run beside T3 Code. They move an agent thread to a plan with quota left, keep a record of who owns each task and show what needs you. Routing, switching and monitoring make no model calls of their own.

<img alt="Illustration: each agent thread is a line. The Hub's Claude plan runs low, plan-failover moves it to Devin, the Hub hands backend a task, and it comes back done with 42 tests passing." src="docs/assets/demo-loop.gif" width="720">

<sub>Illustration. <a href="docs/assets/demo-loop.mp4">MP4</a></sub>

## What it does

- **`plan-failover`** moves your Hub and team threads off a plan that is low or out, between turns. You [turn it on](AGENTS.md#5-turn-on-live-switching) after a dry run.
- **`agent-route --pick`** ranks eligible plans for a job and shows the quota left on each.
- **`mate-message`** records each handoff. A task only counts as done with an `Evidence:` line.
- **`mate-status`** flags open questions, failed turns and lost reports.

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
Set up t3-code-orchestrator for me.
Clone https://github.com/azizu06/t3-code-orchestrator
and follow its AGENTS.md.
Run the offline checks and dry runs first.
Ask me before you schedule anything,
turn on live switching or edit my hooks.
```

## Real output

<img alt="Terminal recording: agent-route ranks eligible plans and shows the quota left on each, plan-failover previews moving two threads off a plan at 6 percent, and mate-status lists four roles" src="docs/assets/demo.gif" width="720">

The recording runs the real commands, and [`scripts/demo/show.py`](scripts/demo/show.py) shortens and reformats their output. The quota readings, threads and T3 app behind them are invented stand-ins.

## Make it yours

| Change | Where |
| --- | --- |
| Which models each difficulty tries, in order, and per-model quota floors | `dispatch-rules.json` |
| Quota floors that the delegation hook enforces | `delegate-guard.json` |
| Your roles, and which ones may be switched | `hierarchy.json` |
| Quiet hours for Hub reports | `quiet-windows.json` |
| Which scheduler owns each recurring job | `routine-owners.json` |

For example, `delegate-guard.json` keeps Claude above 20 percent and never delegates to Fable:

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
flowchart LR
    quota[quota-axi] -->|plan levels| route[agent-route]
    quota --> failover[plan-failover]
    failover -->|sets model| t3[T3 Code]
    db[(T3 database)] -->|read only| status[mate-status]
    message[mate-message] -->|records| ledger[(ledger)]
```

The [handoff sequence](docs/commands.md#a-handoff) shows how a task goes out and comes back.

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
sh scripts/demo/record.sh    # terminal recording, needs vhs
sh scripts/motion.sh         # animation and social image, needs Node, ffmpeg, rsvg-convert
```

Tests run under a temporary `HOME` with invented data. The animation source is [`motion/index.html`](motion/index.html), built with [HyperFrames](https://github.com/heygen-com/hyperframes). More: [commands](docs/commands.md), [operations](docs/operations.md).

---

[MIT license](LICENSE). An independent project, not affiliated with T3 Code.
