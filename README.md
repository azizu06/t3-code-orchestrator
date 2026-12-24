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
  <a href="docs/commands.md">Commands</a> ·
  <a href="docs/configuration.md">Configuration</a>
</p>

Running a team of agents in T3 Code across several subscriptions gets stuck when one plan runs out. These local scripts move the thread to a plan with quota left, keep track of who owns each task, and tell you what needs attention. Routing, switching and monitoring make no model calls of their own.

![Terminal recording: agent-route ranks plans by quota left, plan-failover previews moving two threads off a plan at 6 percent, and mate-status lists four roles](docs/assets/demo.gif)

The recording runs the real commands. The quota readings, threads and T3 app behind them are invented stand-ins, built by [`scripts/demo`](scripts/demo).

## Switch plans before the team stalls

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/switching-dark.svg">
  <img alt="A thread on a plan with 6 percent left moves to a plan with 88 percent left" src="docs/assets/switching-light.svg" width="720">
</picture>
</p>

`plan-failover` moves your managed Hub and team threads to another plan when one runs low or a turn stops on its limit, and it waits for active turns and pending questions. You enable and schedule it after checking a dry run.

## One Hub, a whole team

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/team-dark.svg">
  <img alt="One Hub thread sends work to three Second Mate threads, each with Crew Mates" src="docs/assets/team-light.svg" width="720">
</picture>
</p>

You talk to one Hub thread, which hands each area of work to a long-lived Second Mate thread. Second Mates split it across short-lived Crew Mate workers.

## Handoffs on record

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/handoffs-dark.svg">
  <img alt="A task goes from the Hub to a Second Mate and a done report with evidence comes back, both recorded in a local ledger" src="docs/assets/handoffs-light.svg" width="720">
</picture>
</p>

`mate-message` reserves each task in a local SQLite ledger before it is sent. A DONE report has to carry an `Evidence:` line.

## See what is stuck

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/recovery-dark.svg">
  <img alt="Alerts for pending input, a failed latest turn, an undelivered worker result and a waiting message" src="docs/assets/recovery-light.svg" width="720">
</picture>
</p>

`mate-status` reads T3 Code's database read-only and flags stuck turns, open questions and lost reports. `mate-recovery` links a failed worker to the later run that finished the job.

## How it works

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
  <img alt="You talk to the Hub. The Hub assigns Second Mates, which run Crew Mates inside T3 Code. Local scripts route, switch plans, hand off and audit." src="docs/assets/architecture-light.svg" width="720">
</picture>
</p>

When a plan hits its limit:

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/failover-dark.svg">
  <img alt="By hand, the turn stops and the thread waits for you. With plan-failover, the next plan is picked, the model is set and one continue message is sent." src="docs/assets/failover-light.svg" width="720">
</picture>
</p>

## Compared with plain T3 Code

| | T3 Code 0.1.17 | With the orchestrator |
| --- | --- | --- |
| A plan runs out | You switch the model | Switches on its own once you [enable and schedule it](docs/operations.md) |
| Choosing a plan for a job | You choose | `agent-route --pick` ranks them by live quota |
| Delegation checks | No quota-floor hook | An optional [pre-tool hook](docs/operations.md#delegation-hook) rejects bad targets and spent plans |
| Work sent between threads | Messages | Messages with a ledger entry and evidence |
| Scheduled jobs | T3 scheduled tasks | Also checks no job runs in two schedulers |

## Quick start

```sh
git clone https://github.com/azizu06/t3-code-orchestrator.git
cd t3-code-orchestrator
./install.sh
~/.local/bin/agent-route --kind review --difficulty medium
```

The last command prints a model and effort for a review job, with no setup needed. `install.sh` links the commands into `~/.local/bin` from your clone and won't overwrite ones you already have, so keep the clone and put that folder on your `PATH`. To connect your own threads and turn on switching, follow [Running it live](docs/operations.md).

## Requirements and compatibility

- Python 3.11 or newer, and Node 22.13 or newer.
- Tested with T3 Code 0.1.17. It reads T3's internal database, so live commands stop safely on a T3 version they can't verify.
- Plan switching covers Claude, Devin, Codex, Antigravity and Grok. A Hub model you pick by hand stays until it runs out. See [limits](docs/limits.md).
- Live plan switching needs the T3 Code desktop app on macOS. The offline tests run on macOS and Linux.
- Quota checks need a [`quota-axi` command](docs/quota-axi.md) on your `PATH`.
- Native T3 calls can bypass the handoff ledger and delegation checks. See [limits](docs/limits.md).

## Development

```sh
python3 tests/run_all.py
python3 scripts/art.py
sh scripts/demo/record.sh
```

Tests run under a temporary `HOME` with invented data. `art.py` rebuilds the artwork and `record.sh` rebuilds the recording with [vhs](https://github.com/charmbracelet/vhs) and `jq`.

---

[MIT license](LICENSE). An independent project, not affiliated with T3 Code.
