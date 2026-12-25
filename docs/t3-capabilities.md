# T3 Code Script vs Agent Capabilities

Measured against T3 Code `0.1.17` on 2026-12-24 using live probes against both the running local server and an isolated `t3 serve --base-dir <tmp>` instance.

## Transports available to scripts

| Transport | Auth | OS | Surface |
| --- | --- | --- | --- |
| Streamable HTTP `/mcp` (`js/t3-mcp.mjs`) | One-time OAuth `mcp-client` token (`t3 auth pairing create`, mode `0600`, 30-day TTL) | macOS, Linux | 67 MCP tools over JSON-RPC `2025-06-18` |
| T3 CLI local session (`js/plan-failover-t3.mjs`) | Ephemeral `mcp-client` session minted and revoked per call via T3 bundle | macOS | Same 67 MCP tools |
| Read-only SQLite (`statev2.sqlite`) | Local file read | macOS, Linux | Threads, runs, subagents, messages, runtime requests, goal status |

## Capability matrix (T3 `0.1.17`)

### Callable directly by a script (no agent turn required)

Verified live via `tools/list` (67 tools) and direct calls on an isolated T3 `0.1.17` server:

| Capability | T3 MCP tool | Notes |
| --- | --- | --- |
| Verify server identity | `t3_environment_read` | Returns `environmentId` and `serverVersion`; used by the capability gate |
| Inspect available providers/models | `orchestrator_capabilities` | Lists provider instances, models, constraints, and option descriptors |
| List or create projects | `t3_project_list`, `t3_project_read`, `t3_project_create` | Used by `first-mate init` to adopt or create projects |
| Launch a thread | `t3_thread_launch` | Supports `modelSelection`, `runtimeMode`, `workspaceStrategy` (`root`, `worktree`, `existing_worktree`), `delegatedFrom`, `clientRequestId`, and idle creation (no `message`) |
| Send, queue, or steer a turn | `t3_thread_send` | `mode`: `auto`, `queue`, `steer`, `restart`; deduplicates by `clientRequestId` within one auth session |
| Read thread state and activity | `t3_thread_read`, `t3_thread_list` | Reads status, `activeRunId`, `latestRunId`, errors, `pendingRequestCount`, and `approval_request` activity items |
| Wait for a run to settle | `t3_thread_wait` | Event-driven wait on a specific run or latest run |
| Switch provider, model, or options | `t3_thread_configure` | Works on First Mate, Second Mate, and Crew Mate threads; keeps permission mode |
| Group threads | `t3_thread_group` | Groups First Mate and Second Mate threads together |
| Archive, settle, or pin | `t3_thread_organize` | Archive proves old worker is stopped and retired without deleting transcripts |
| Stop an active run | `t3_thread_interrupt`, `t3_thread_force_stop` | Interrupts active run asynchronously; confirm terminal state with `t3_thread_wait` |
| Read and answer user questions | `t3_pending_request` (`list`, `read`, `respond`) | Questions only; permission approvals are visible in `activity` as `approval_request` items and can only be answered by a human in T3 Code |
| Inspect worktrees and PR/CI | `t3_worktree_list`, `pull_request_read`, `pull_request_list`, `ci_logs` | Supports deterministic verification before marking work done |

### Requires an in-thread agent turn (not exposed to scripts)

Verified live on an isolated T3 `0.1.17` `/mcp` client: absent from `tools/list`, and calling them returns JSON-RPC error `-32602` (`Tool '<name>' not found`):

| Tool | Server gate | Why scripts cannot call it |
| --- | --- | --- |
| `delegate_task` | `actsAsCaller` | Requires a live parent thread run so T3 can attach a Subagent card and auto-wake the parent on completion |
| `task_status` | `actsAsCaller` | Scoped to the calling parent thread's delegated tasks |
| `task_cancel` | `actsAsCaller` | Scoped to the calling parent thread's delegated tasks |
| `create_threads` | `actsAsCaller` | Requires a calling thread's checkout context |
| `t3_background_wait`, `t3_worktree_status`, `t3_submit_output`, `t3_preview_*` | `readsAsCaller` / `actsAsCaller` | Bound to a live agent turn |

## How First Mate builds on this split

1. **Setup (`first-mate init`) runs deterministically in scripts.** Creating or adopting projects, launching idle First Mate and Second Mate threads, grouping them, and writing config require no model turns.
2. **Watching, continuing, plan switching, and stopping run deterministically in scripts.** The watcher reads thread status, pending questions, and errors directly via `/mcp` (and read-only SQLite when local). On transient failure it continues the same thread (`t3_thread_send` with a deterministic `clientRequestId`). On quota exhaustion it switches the thread's plan (`t3_thread_configure`) and continues — covering First Mate, Second Mates, and Crew Mates alike.
3. **Crew Mate dispatch and replacement support both paths:**
   - **Direct worker threads:** Scripts can launch or replace a Crew Mate thread directly via `t3_thread_launch` (passing `existing_worktree` to preserve uncommitted work and `delegatedFrom` for provenance), after proving any prior run stopped via `t3_thread_interrupt` + `t3_thread_wait`.
   - **Native Subagent cards (`delegate_task`):** When a parent thread wants a native T3 Subagent card, the script validates the contract, reserves the ledger entry, writes the exact `delegate_task` call payload, and wakes the parent thread to invoke it; the ledger reconciles the resulting child thread once started.
4. **Isolated live testing:** `t3 serve --base-dir <temp-dir> --host 127.0.0.1 --port <free-port> --no-browser` starts an isolated T3 `0.1.17` server with its own database and pairing tokens without touching `~/.t3`.
