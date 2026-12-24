# Configuration

All personal values live under `~/.config/t3-orchestrator/` by default. Set `T3_ORCHESTRATOR_CONFIG_DIR` and `T3_ORCHESTRATOR_STATE_DIR` to relocate config and state. Read-only helpers honor `T3CODE_HOME` when your T3 directory is not `~/.t3`, while live `plan-failover` writes and `t3-hub-deliver` projection checks reject a `T3CODE_HOME` that differs from `~/.t3` so writes and receipt verification always use the same database.

Starter examples with invented IDs are in [`examples/config/`](../examples/config):

- `hierarchy.json` defines your Hub thread ID, Second Mate role names and thread IDs, the T3 sidebar group ID, and the explicit `managed_failover_roles` allowlist. Adding a new role to `roles` documents ownership without giving it automatic switch authority until you also add it to `managed_failover_roles`.
- `routing.json` and `dispatch-rules.json` map task kinds, three-axis scores, and difficulty tiers to models, efforts, and quota floors for `agent-route`.
- `failover.json` sets an optional markdown `pause_file` for `plan-failover` and `mate-status --check`.
- `delegate-guard.json` configures per-provider quota floors, minimum runway seconds, and native model exclusions for `t3-delegate-guard`.
- `hub-deliver.json` and `quiet-windows.json` configure the Hub thread ID, digest cadence, timezone, optional pause file, and quiet windows for `t3-hub-deliver`.
- `routine-owners.json` maps every recurring job across `launchd`, Codex app, Claude app, T3 scheduled tasks, and cloud snapshots, along with `launchd_ignore_prefixes` and `launchd_owned_prefixes`.
- `routine-group.json` configures the T3 project ID and target `Routines` group for `routine-group`.
