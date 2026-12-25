# Commands

## Front command: `first-mate`

`first-mate` is the unified CLI for hierarchy setup, task contracts, zero-token supervision, bounded recovery and session restarts.

| Subcommand | Purpose |
| --- | --- |
| `first-mate init` | Check requirements, preview opt-ins (dry run by default), install role files (`roles/*.md`), initialize `handoffs.sqlite` (`0600`), and optionally create or adopt Hub and Second Mate threads. Supports `--apply`, `--undo` (also removes any managed watcher schedule), `--install-schedule`, `--interactive`, `--runtime-mode`, and `--json`. |
| `first-mate doctor` | Verify Python, Node, T3 CLI, config validity, role files, ledger `0600` permissions, watcher schedule status, single-owner switch arbitration, live T3 `/mcp` capability gate, thread bindings, and optional hook registration. |
| `first-mate start --role <role>` | Rebuild session state for a fresh or restarted First Mate (`hub`) or Second Mate from disk and live T3 state (project root, bound roles, open tasks, unread reports with exact `--revision`, open questions with text, unresolved incidents, queued wakes). |
| `first-mate status` | One-screen summary of T3 reachability, actual automation opt-in state (`OFF`, `ON (...)`, or `PAUSED`), repeating schedule status, tasks waiting on a person, in-flight work, and failed/blocked tasks. Also lists role threads and delegated Crew Mates that never entered the ledger, roles `plan-failover` cannot route, and a parallelism line (running Crew Mates, ready work, limiting factor). |
| `first-mate task create` | Create a contracted task in `handoffs.sqlite` (validates `goal`, `done_when`, `allowed_scope`, `effects`, `delivery`, `retry_limit`, depth `<= 2`, and optional `approval_quote`). |
| `first-mate task launch` | Assign a Second Mate task to its bound thread or launch a contracted Crew Mate thread (auto-resolves `project_id` from `first-mate.json` when omitted; gated by `opt_ins.create_threads`, default `runtime_mode: approval-required`). |
| `first-mate task ack\|update\|ask\|blocked\|done\|fail` | Record typed protocol envelopes on the task. `done` requires at least one non-empty `Evidence:` line. |
| `first-mate task answer` | Route an answer back down the `ASK` path and reply to the pending T3 question request. |
| `first-mate task verify` | Record parent verification on an exact `--revision` (`--passed`, `--failed`, or `--run-checks` for executable `command`/`file` checks). |
| `first-mate task deliver` | Mark a `verified` task `delivered` to the person. Refuses `reported` or unverified tasks. |
| `first-mate task list\|show` | Inspect tasks, attempts and recorded envelopes. |
| `first-mate watch` | Run one zero-token supervision cycle (`--report-only` by default unless opted in or `--apply`). |
| `first-mate schedule install\|status\|remove` | Preview (dry-run by default), install (`--apply`), inspect, or remove the repeating `first-mate watch` schedule on macOS (`launchd`) and Linux (`systemd` user timer or `cron`). |
| `first-mate recover <task_id>` | Inspect or run the five-step recovery ladder for one task (honors `opt_ins` unless overridden). |
| `first-mate wake list\|ack` | List or acknowledge queued wakes for a role. |
| `first-mate incidents` | Inspect open and cleared watcher incidents with their trigger cause (`--open-only`, `--json`). |
| `first-mate demo` | Run an offline end-to-end demo (contract gate, quota failover, verification) on `FakeT3Client` with zero tokens. |

## Supporting commands

All fifteen lower-level commands remain available and share config and state under `~/.config/t3-orchestrator/` and `~/.local/state/t3-orchestrator/`.

| Command | Role |
| --- | --- |
| `agent-route` | Deterministic model and effort selection from task difficulty or three-axis score, plus `--pick` quota ranking and `--check-rules` / `--repair-rules`. |
| `agent-plan` | Splits a brief into parallel pieces with one planner call, checks the plan with code, prints launch calls for ready pieces and logs results. See [planning.md](planning.md). |
| `t3-delegate-guard` | Pre-tool hook for Claude Code, Codex, Devin, and `acp-mcp-call` shell calls. Validates targets, `T3-PIN` lines, policy exclusions, and fresh quota floors. `--hub-guard` applies the [Hub dispatch budget and sleep limit](operations.md#hub-dispatch-budget-and-sleep-limit). |
| `plan-failover` | Quota rotation and single-shot limit recovery for managed Hub and Second Mate threads via the local T3 bundle (macOS). Supports `--dry-run`, `--watch-active`, and `--check-adapter`. |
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

## A handoff

`first-mate task` validates contracts, records every envelope in `handoffs.sqlite`, and enforces parent verification before delivery.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#ededea', 'primaryTextColor': '#141413', 'primaryBorderColor': '#77776f', 'lineColor': '#77776f', 'actorLineColor': '#77776f', 'signalColor': '#77776f', 'signalTextColor': '#77776f', 'noteBkgColor': '#ededea', 'noteTextColor': '#141413', 'noteBorderColor': '#77776f'}}}%%
sequenceDiagram
    participant H as First Mate (hub)
    participant S as Second Mate
    participant C as Crew Mate
    participant L as handoffs.sqlite
    H->>L: task create (contract validated)
    H->>S: TASK checkout-bug
    S->>C: TASK checkout-bug-fix
    C->>L: ACK, then DONE + Evidence
    Note over L: state = reported (unverified)
    S->>L: task verify checkout-bug-fix --verifier backend --revision rev --passed
    Note over L: child state = verified
    S->>H: DONE + checked Evidence
    H->>L: task verify checkout-bug --verifier hub --revision rev --passed
    H->>L: task deliver checkout-bug --summary "Checkout bug fixed and verified"
    Note over L: state = delivered
```
