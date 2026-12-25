# Bounded Recovery and Supervision

`first-mate watch` and `first-mate recover` supervise T3 Code threads without spending model tokens. They read live T3 state over `/mcp`, compare it against `handoffs.sqlite`, and act only within explicit opt-ins and retry limits.

## Failure classes

Before taking any recovery action, `classify_worker_state` maps thread status, errors and pending requests into one of these non-healthy classes:

| Class | Signals | Behavior |
| --- | --- | --- |
| `waiting_human_question` | pending T3 question from `t3_pending_request` | Never restarts and never auto-answers. Climbs an `ASK` envelope and queues a wake up to the parent and Hub. |
| `waiting_human_approval` | pending `approval_request` activity items or `pendingRequestCount > 0` | Never restarts and never attempts approval. Queues a grouped Hub wake for the human to act in T3 Code. |
| `quota` | run or activity error matches `QUOTA_RE` (`quota`, `rate limit`, `usage limit`, `429`, `credits exhausted`, `out of credits`, `insufficient_quota`, `capacity limit`) | Moves the same thread to an eligible alternate provider via `t3_thread_configure` and continues it when `auto_plan_switch` is on (using `agent-route` ranking and quota floors when `quota-axi` and `dispatch-rules.json` exist, otherwise `plan_preference` or catalog order, never dropping to a weaker model tier); falls back to replacement if T3 refuses and `auto_replace` is on. |
| `transient` | error matches `TRANSIENT_RE` (`timeout`, `timed out`, `500`/`502`/`503`/`504`, `bad gateway`, `service unavailable`, `connection reset`, `econnreset`, `etimedout`, `overloaded`, `temporarily unavailable`, `network error`) | Continues the same thread with a deterministic `clientRequestId` when `auto_continue` is on, up to `retry_limit`. |
| `crashed` | thread status `interrupted`, `cancelled`, `rolled_back`, or error matching `CRASH_RE` (`sigkill`, `sigterm`, `sigsegv`, `killed`, `crashed`, `oom`, `out of memory`, `process exited unexpectedly`, `server restarted`, `interrupted`, `cancelled`) | Continues the same thread when `auto_continue` is on, up to `retry_limit`; replaces only if T3 refuses continuation and `auto_replace` is on. |
| `stuck` | `status == "running"` longer than `stuck_after_secs` | Interrupts the active run, confirms terminal state, then continues or replaces under the same retry limit. |
| `task_failure` | any other failed run or error text | Continues the same thread when `auto_continue` is on up to `retry_limit`, then escalates `BLOCKED` to the parent and Hub with sanitized evidence. |
| `finished_unreported` | thread `completed` or `idle` with a `latestRunId` while task is still `assigned` or `active` | Continues the same thread (asking it to report `DONE` with evidence) when `auto_continue` is on, up to `retry_limit`. |

When T3 itself is unreachable (`T3UnreachableError`, `js/t3-mcp.mjs` exit `1`), the watcher returns `status: "unknown"` (`t3_reachable: false`) and restarts nothing. Unreachable is never treated as dead.

## The five-step ladder

Every recovery step uses one deterministic request ID per task and attempt (`fm-<task_id>-a<attempt_no>-<action>`):

1. **Classify and reconcile.** Inspect live thread state, pending requests and latest run error. Reconcile any in-flight `pending` attempt first using `Attempt-ID:` in thread activity items or `t3_thread_list(clientRequestId=...)` so a crash between send and record never double-sends or double-launches.
2. **Continue the same thread (opt-in: `auto_continue`).** Send a short continuation message via `t3_thread_send` (`mode: "auto"`) with the attempt's `clientRequestId`. T3 preserves the conversation history and git worktree.
3. **Switch plan on quota errors (opt-in: `auto_plan_switch`).** `default_plan_selector` infers the required strength tier (`easy`, `medium`, `hard`, `top`) from the current model, then selects an unconstrained alternate provider:
   - When fresh `quota-axi` data and `dispatch-rules.json` are available, it uses `agent-route` ranking and quota floors so spent or below-floor plans are skipped.
   - Otherwise it follows `plan_preference` in `first-mate.json`, or falls back to T3's live `orchestrator_capabilities` catalog order.
   - In all modes it refuses to silently downgrade to a weaker model tier (`required_tier` floor). If no equal-or-stronger eligible plan exists, it stops and escalates `BLOCKED`.
   - Calls `t3_thread_configure` and continues the same thread. If T3 refuses the switch, falls through to step 4.
4. **Replace the worker (opt-in: `auto_replace`, only after proving the old run stopped).** Interrupt any active run (`t3_thread_interrupt`), wait until terminal (`t3_thread_wait`), archive the old thread (`t3_thread_organize`), and verify `archived == true` and `activeRunId is null`. Launch a replacement in the same `existing_worktree`, preserving the original `runtimeMode` (defaulting to `approval-required` if absent), full contract, approval quote and a progress note. Uncommitted and unlanded edits are never discarded.
5. **Escalate `BLOCKED` at `retry_limit`.** Record `BLOCKED` in the ledger and enqueue one deduplicated wake up to the parent role and First Mate with sanitized error text (secrets and local home paths stripped) and one concrete recommendation.

## Hard stops

- **`effects: external` never auto-restarts.** If a task that touches external systems fails, step 1 stops immediately and escalates `BLOCKED` so the parent can check what already happened.
- **Waiting on a person is never a failure.** Questions climb the hierarchy (`ASK` to `ANSWER`) and permission approvals surface in `first-mate status` and grouped Hub wakes for the human to act in T3 Code.
- **Active owners are not late.** An owner whose bound thread is actively running is not flagged for `overdue_ack`, and related alerts for one owner in a cycle consolidate into one wake listing event, task, owner and age. Cleared incidents remain inspectable in `incident_history` via `first-mate incidents`.
- **Off switch stops all mutations.** `touch ~/.config/t3-orchestrator/disabled` halts `first-mate init --apply`, `task launch`, `task answer`, `watch` and `recover --apply`.
- **Single switch owner per thread.** `first-mate watch` and `plan-failover` share `plan_switch_owner` (`auto`, `first-mate`, or `plan-failover`) plus a per-thread file lock (`thread_switch_lock`) so both cannot move the same thread. Under `auto`, `plan-failover` owns roles listed in `managed_failover_roles` when enabled, and `first-mate` owns everything else (including Crew Mates).
- **Opt-in gates.** `create_threads`, `watcher_enabled`, `auto_continue`, `auto_plan_switch`, `auto_replace` and `hooks_enabled` each default to `false` in `first-mate.json`. `first-mate watch --report-only` sends nothing to T3.

## Cross-session deduplication

T3 Code scopes `clientRequestId` deduplication to one auth session. Across watcher restarts or fresh sessions, `first-mate` embeds `Attempt-ID: <request_id>` in recovery prompts and `Wake-ID: <wake_id>` in wake messages, and checks live `items[]` plus `t3_thread_list(clientRequestId=...)` before sending or launching again.
