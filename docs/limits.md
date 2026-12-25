# Limits and platform notes

## T3 Code compatibility and transports

- Tested against T3 Code `0.1.17`. See [T3 capabilities](t3-capabilities.md) for the exact split between tools scripts can call directly over `/mcp` (67 tools) and in-thread caller tools (`delegate_task`, `task_status`, `task_cancel`, `create_threads`).
- `js/t3-mcp.mjs` checks `t3_environment_read` and the required `/mcp` tool list before mutating anything. `t3_thread_group` is optional so servers with Thread Groups disabled still work.
- Legacy tools (`mate-status`, `plan-failover`, `t3-hub-deliver`) also read T3's internal SQLite projection tables in `~/.t3/userdata/statev2.sqlite` read-only, and `js/plan-failover-t3.mjs` imports the local T3 CLI bundle after verifying its exports. A T3 upgrade that renames tables or CLI exports causes live reads and `plan-failover --check-adapter` to fail closed until updated.

## Enforcement boundaries

- Native T3 calls and provider-native subagents can bypass `first-mate task`, `t3-delegate-guard`, `mate-message`, and `agent-dispatch`. Hook coverage also depends on the provider harness. Treat local ledgers, hooks and watchers as guardrails and visibility, and verify external side effects directly.
- Permission approvals in T3 Code (`approval_request` activity items) can only be answered by a human in T3 Code. The watcher surfaces them and never attempts to approve them or restart the waiting thread.

## Platform support

- `first-mate` (CLI, SQLite ledger, `/mcp` client, watcher, recovery ladder), `agent-route`, `t3-delegate-guard`, `routine-host`, and the full offline test suite run on both macOS and Linux.
- Live `plan-failover` bundle execution targets the macOS T3 Code desktop bundle by default unless `PLAN_FAILOVER_T3_APP` points to a compatible bundle. `routine-owners` checks for `launchd` and the Claude desktop app, and `t3-hub-deliver` default desktop notifications via `osascript`, run on macOS (`t3-hub-deliver` also accepts `T3_HUB_DELIVER_NOTIFY`).
- `first-mate` plan switching uses `agent-route` ranking and quota floors whenever fresh `quota-axi` output and `dispatch-rules.json` are present, otherwise falls back to `plan_preference` in `first-mate.json` or T3's live catalog order, and never silently drops to a weaker model tier. The optional `quota-axi` command on `PATH` (returning the JSON schema in [quota-axi](quota-axi.md)) is also used by `agent-route --pick`, `plan-failover`, and `t3-delegate-guard`.

## What legacy `plan-failover` covers

- Only the roles listed in `managed_failover_roles` are switched by `plan-failover`, and `plan_switch_owner` in `first-mate.json` plus a per-thread file lock guarantee `plan-failover` and `first-mate watch` never both move the same thread. (`first-mate watch` handles any thread it owns, including Crew Mates, on a quota failure when `auto_plan_switch` is opted in.)
- Supported plans in `plan_failover.py`: Claude, Devin, Codex, Antigravity and Grok.
- A Hub model picked by hand, or a Hub first seen on anything other than the preferred Claude model, is not moved for running low. It moves when the plan is exhausted or signed out, when a turn stops on a limit, or when a Grok plan runs low.
- A thread that was just switched has a 30 minute cooldown before moving back to a preferred plan.
- `--watch-active` keeps checking for up to 20 minutes while a turn on a spent plan is still running, so a turn that dies between scheduled runs is moved and continued once.
- A non-hub thread on a lane's model with no effort option gets that lane's missing options when idle; options already set are kept. `first-mate status` and `first-mate doctor` name every role `plan-failover` cannot route.
- `t3-delegate-guard --hub-guard` sees only providers that run pre-tool hooks. Antigravity threads in T3 have none, so their timers and calls are not checked.
