# Commands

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

## A handoff

`mate-message` builds each message and reserves it in the ledger. The thread that called it does the sending.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#ededea', 'primaryTextColor': '#141413', 'primaryBorderColor': '#77776f', 'lineColor': '#77776f', 'actorLineColor': '#77776f', 'signalColor': '#77776f', 'signalTextColor': '#77776f', 'noteBkgColor': '#ededea', 'noteTextColor': '#141413', 'noteBorderColor': '#77776f'}}}%%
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
