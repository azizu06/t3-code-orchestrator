# Configuration

All personal values live under `~/.config/t3-orchestrator/` by default. Set `T3_ORCHESTRATOR_CONFIG_DIR` and `T3_ORCHESTRATOR_STATE_DIR` to relocate config and state. Read-only helpers honor `T3CODE_HOME` when your T3 directory is not `~/.t3`, while live `plan-failover` writes and `t3-hub-deliver` projection checks reject a `T3CODE_HOME` that differs from `~/.t3` so writes and receipt verification always use the same database.

Starter examples with invented IDs live in [`examples/config/`](../examples/config). `install.sh` copies the starter files except `first-mate.json` and `hierarchy.json` so a fresh install never adopts invented thread IDs or placeholder paths. Run `first-mate init --apply` to generate those two files from your real workspace and T3 server.

- `first-mate.json` stores your workspace `project_root` and `project_id`, optional `default_model`, default `runtime_mode` (`approval-required` by default, `full-access` opt-in), `plan_switch_owner` (`auto`, `first-mate`, or `plan-failover`), ordered `plan_preference` list (`provider:model` or `provider`), T3 group metadata, explicit opt-in booleans (`create_threads`, `watcher_enabled`, `auto_continue`, `auto_plan_switch`, `auto_replace`, `hooks_enabled`), watcher timing thresholds (`ack_timeout_secs`, `stuck_after_secs`, `review_reminder_secs`), optional `pause_file`, and paths for `roles_dir` and `off_switch`.
- `roles/` holds the installed agent-neutral role contracts (`first-mate.md`, `second-mate.md`, `crew-mate.md`, mode `0600`).
- `disabled` (when present in `~/.config/t3-orchestrator/disabled`) is the global off switch that halts `first-mate init --apply`, `task launch`, `task answer`, `watch`, and `recover --apply`.
- `t3-mcp-token` (mode `0600`) stores the local OAuth token paired by `node js/t3-mcp.mjs login`.
- `hierarchy.json` defines your Hub thread ID, Second Mate role names and thread IDs, the T3 sidebar group ID, and the explicit `managed_failover_roles` allowlist. Adding a role to `roles` documents ownership without giving it automatic switch authority until you also add it to `managed_failover_roles`. Optional `domains` maps a role to words that identify its work for the Hub dispatch budget.
- `routing.json` and `dispatch-rules.json` map task kinds, three-axis scores, and difficulty tiers to models, efforts, and quota floors for `agent-route`. An optional `"expires": "YYYY-MM-DD"` on a dispatch profile is the last local day its plan may be picked; `plan-failover` also leaves a plan once all its profiles have expired.
- `failover.json` sets an optional markdown `pause_file` for `plan-failover` and `mate-status --check`.
- `delegate-guard.json` configures per-provider quota floors, minimum runway seconds, and native model exclusions for `t3-delegate-guard`, plus `hub_budget` and `max_sleep_seconds` for `t3-delegate-guard --hub-guard`.
- `hub-deliver.json` and `quiet-windows.json` configure the Hub thread ID, digest cadence, timezone, optional pause file, and quiet windows for `t3-hub-deliver`.
- `routine-owners.json` maps every recurring job across `launchd`, Codex app, Claude app, T3 scheduled tasks, and cloud snapshots, along with `launchd_ignore_prefixes` and `launchd_owned_prefixes`.
- `routine-group.json` configures the T3 project ID and target `Routines` group for `routine-group`.
