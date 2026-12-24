# Limits and platform notes

- Tested against T3 Code `0.1.17`. Several tools read T3's internal SQLite projection tables in `~/.t3/userdata/statev2.sqlite` read-only, and `js/plan-failover-t3.mjs` imports the local T3 CLI bundle after checking its module bindings. A T3 upgrade that renames tables or CLI exports will cause `plan-failover --check-adapter` and live reads to fail closed until updated.
- Native T3 calls and provider-native subagents can bypass `t3-delegate-guard`, `mate-message`, and `agent-dispatch`. Hook coverage also depends on the provider harness. Treat local ledgers and `mate-status` as visibility and guardrails, and still verify external side effects directly.
- Live `plan-failover` execution targets the macOS T3 Code desktop bundle by default unless `PLAN_FAILOVER_T3_APP` points to a compatible bundle. `routine-owners` checks for `launchd` and the Claude desktop app, and `t3-hub-deliver` default desktop notifications via `osascript`, only run on macOS. `routine-host` works on both macOS via `ioreg` and Linux via `/etc/machine-id`, and `t3-hub-deliver` accepts a custom `T3_HUB_DELIVER_NOTIFY` command. The full offline test suite runs on both macOS and Linux in CI.
- Quota ranking and failover expect `quota-axi` on `PATH` returning its JSON provider availability schema.

## What plan switching covers

- Only the roles listed in `managed_failover_roles` are switched.
- The supported plans are Claude, Devin, Codex, Antigravity and Grok, with their model IDs set in `plan_failover.py`.
- A Hub model you picked by hand, or a Hub first seen on anything other than the preferred Claude model, is not moved for running low. It moves when the plan is exhausted or signed out, when a turn stops on a limit, or when a Grok plan runs low.
- A thread that was just switched has a 30 minute cooldown before it moves back to a preferred plan.
