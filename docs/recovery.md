# Bounded Recovery and Supervision

`first-mate watch` and `first-mate recover` supervise T3 Code threads without spending model tokens. They read live T3 state over `/mcp`, compare it against `handoffs.sqlite`, and act only within explicit opt-ins and retry limits.

## Failure classes

Before taking any recovery action, `classify_failure` maps thread status, errors and pending requests into one of six classes:

| Class | Signals | Action |
| --- | --- | --- |
| `waiting_human` | pending T3 question, pending `approval_request` in activity, or `state == "question"` | Never restart and never auto-answer. Escalate a one-time wake to the owner or Hub. |
| `quota` | error matches rate limit, `429`, quota exceeded, usage limit, billing, or token/credit exhaustion | Move the same thread to the next eligible plan (`t3_thread_configure`) and continue it. |
| `transient` | timeout, `502`/`503`/`504`, connection reset, overloaded, stream interrupted | Continue the same thread with a deterministic `clientRequestId`. |
| `stuck` | active run exceeds `stuck_after_secs` with no new activity | Interrupt, confirm terminal state, then follow the ladder. |
| `crashed` | `interrupted` or unexpected exit with no fatal task error | Continue the same thread once; replace if continuation fails. |
| `task_failure` | fatal contract/code/permission error or exhausted retries | Do not spin. Escalate `BLOCKED` upward with evidence. |

When T3 itself is unreachable (`T3UnreachableError`, exit `5`), the watcher records `t3_state: "unknown"` and restarts nothing. Unreachable is never treated as dead.

## The five-step ladder

Every recovery step uses one deterministic request ID per task and attempt (`fm-<task_id>-a<attempt_no>-<action>`):

1. **Classify.** Inspect live thread state, pending requests and latest run error. Reconcile any in-flight `pending` attempt first using `Attempt-ID:` in thread activity items or `t3_thread_list(clientRequestId=...)` so a crash between send and record never double-sends or double-launches.
2. **Continue the same thread.** Send a short continuation message via `t3_thread_send` (`mode: "auto"`) with the attempt's `clientRequestId`. T3 preserves the conversation history and git worktree.
3. **Switch plan on quota errors.** Pick the next eligible provider/model (using `quota-axi` when available, or T3 `orchestrator_capabilities` order otherwise), call `t3_thread_configure`, and continue the same thread. This works for First Mate, Second Mates and Crew Mates alike. If T3 refuses the switch, fall through to step 4.
4. **Replace the worker (only after proving the old run stopped).** Interrupt any active run (`t3_thread_interrupt`), wait until terminal (`t3_thread_wait`), archive the old thread (`t3_thread_organize`), and verify `archived == true` and `activeRunId is null`. Launch a replacement in the same `existing_worktree`, preserving the original `runtimeMode`, full contract, approval quote and a progress note. Uncommitted and unlanded edits are never discarded.
5. **Escalate `BLOCKED` at `retry_limit`.** Record `BLOCKED` in the ledger and enqueue one deduplicated wake up to the parent role and First Mate with sanitized error text (secrets and local home paths stripped) and one concrete recommendation.

## Hard stops

- **`effects: external` never auto-restarts.** If a task that touches external systems fails, step 1 stops immediately and escalates `BLOCKED` so the owner can check what already happened.
- **Waiting on a person is never a failure.** Questions climb the hierarchy (`ASK` -> `ANSWER`) and permission approvals surface in `first-mate status` and Hub wakes for the human to act in T3 Code.
- **Off switch stops all mutations.** `touch ~/.config/t3-orchestrator/disabled` halts `first-mate init --apply`, `task launch`, `task answer`, `watch` and `recover --apply`.
- **Opt-in gates.** `auto_continue`, `auto_plan_switch`, `auto_replace` and `create_threads` each default to `false` in `first-mate.json`.

## Cross-session deduplication

T3 Code scopes `clientRequestId` deduplication to one auth session. Across watcher restarts or fresh sessions, `first-mate` embeds `Attempt-ID: <request_id>` in recovery prompts and `Wake-ID: <wake_id>` in wake messages, and checks live `items[]` plus `t3_thread_list(clientRequestId=...)` before sending or launching again.
