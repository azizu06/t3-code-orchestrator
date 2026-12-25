"""Reconcile role bindings, handoff messages, and worker deliveries. Never writes to T3."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import sys
import time

from t3_orchestrator import crew_recovery, plan_failover, remote_access, routine_host
from t3_orchestrator.config import config_dir, inbox_dir, is_paused, load_hierarchy, runs_dir, t3_db_path
from t3_orchestrator.dispatch_guard import claim
from t3_orchestrator.handoffs import escalate, reconcile_intents
from t3_orchestrator.mate_crew import crew_activity, launch_selection, target_pin
from t3_orchestrator.mate_reports import (
    hub_reports,
    inbox_view,
    local_owners,
    read_inbox,
    role_activity,
    rotation_alerts,
    routine_groups,
)
from t3_orchestrator.mate_scan import PREFIX, TAG, audit_state_dir, inspect, reconcile, role_selection
from t3_orchestrator.route_worker import save
from t3_orchestrator.workers import external_agents

CLAUDE_MATCHER = (
    r"^(mcp__t3(?:[-_]code(?:_direct)?)?__(delegate_task|tool_call)|"
    r"mcp_call_tool|MCP:(delegate_task|tool_call)|Bash|exec|Shell)$"
)


def registered(settings, event, scripts, expected_args, state, key):
    matchers = [None, "", "*", ".*", CLAUDE_MATCHER]
    for i, group in enumerate(settings["hooks"].get(event, [])):
        if group.get("matcher") not in matchers or group.get("enabled") is False:
            continue
        for j, hook in enumerate(group["hooks"]):
            if (
                hook.get("type") != "command"
                or hook.get("async")
                or hook.get("enabled") is False
                or state.get(f"{key}:{i}:{j}", {}).get("enabled") is False
            ):
                continue
            try:
                argv = shlex.split(hook["command"])
            except (KeyError, TypeError, ValueError):
                continue
            if not argv:
                continue
            cmd = Path(argv[0])
            if cmd.name in scripts and cmd.is_absolute() and os.access(cmd, os.X_OK):
                if argv[1:] in expected_args:
                    return True
            if len(argv) >= 2 and re.fullmatch(r"python3(?:\.\d+)?", cmd.name) and shutil.which(argv[0]):
                if argv[1] == "-m" and len(argv) >= 3 and argv[2] in scripts and argv[3:] in expected_args:
                    return True
                target = Path(argv[1])
                if (
                    target.name in scripts
                    and target.is_absolute()
                    and target.is_file()
                    and os.access(target, os.R_OK)
                    and argv[2:] in expected_args
                ):
                    return True
    return False


def hook_alerts(home: Path, guard_cfg: Path | None = None):
    """Inspect hook registration without executing shell commands."""
    alerts = []
    guard = guard_cfg or (config_dir() / "delegate-guard")
    for flag in ("disabled", "advisory"):
        if (guard / flag).exists():
            alerts.append("delegation guard " + flag)
            break
    checks = (
        ("claude", ".claude/settings.json", {"t3-delegate-guard", "delegate_guard.py", "t3_orchestrator.delegate_guard"}, ([],)),
        ("codex", ".codex/hooks.json", {"t3-delegate-guard", "delegate_guard.py", "t3_orchestrator.delegate_guard"}, ([], ["--codex"])),
    )
    for provider, config_rel, scripts, expected_args in checks:
        path = home / config_rel
        if not path.exists():
            continue
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
            state = {}
            if provider == "codex":
                config_path = home / ".codex/config.toml"
                if config_path.exists() and sys.version_info >= (3, 11):
                    import tomllib

                    config_data = tomllib.loads(config_path.read_text(encoding="utf-8"))
                    if config_data.get("features", {}).get("hooks") is False:
                        alerts.append("codex hooks disabled")
                        continue
                    state = config_data.get("hooks", {}).get("state", {})
            if settings.get("disableAllHooks") or not registered(
                settings, "PreToolUse", scripts, expected_args, state, f"{path}:pre_tool_use"
            ):
                alerts.append("verify delegation hook " + provider)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
            alerts.append("verify delegation hook " + provider)
    return alerts


def snapshot(record=False):
    now = time.time()
    ids, group, _ = load_hierarchy()
    audit_root = audit_state_dir()
    db = sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        observed = set()
        result = inspect(db, ids, group, now, observed, audit_root)
        owners = local_owners(db, {role: ids[role] for role in result["roles"]})
        for name, role in result["roles"].items():
            role["activity"], alerts = role_activity(db, ids[name], name, now)
            result["alerts"].extend(alerts)
        if "hub" in result["roles"]:
            result["hub_reports"], alerts = hub_reports(db, ids["hub"], now)
            result["alerts"].extend(alerts)
        result["crew_activity"], alerts = crew_activity(db, {role: ids[role] for role in result["roles"]}, now)
        result["alerts"].extend(alerts)
        recovery = crew_recovery.inspect(
            db, {role: ids[role] for role in result["roles"]}, audit_root / "recovery", now
        )
        result["alerts"].extend(recovery.pop("alerts"))
        result["crew_recovery"] = recovery
        result["routine_groups"], alerts = routine_groups(db, config_dir() / "routine-group.json", now)
        result["alerts"].extend(alerts)
    finally:
        db.close()
    result["alerts"].extend(reconcile_intents(audit_root, observed, now, record))
    local = Counter()
    runs = runs_dir()
    for r in external_agents(runs, now):
        if r["parent_thread_id"] in owners:
            local[r["status"]] += 1
            if r["status"] == "completed":
                directory = runs / r["id"]
                meta = json.loads((directory / "meta.json").read_text())
                file = directory / "result.md"
                if (
                    not file.is_file()
                    or file.is_symlink()
                    or hashlib.sha256(file.read_bytes()).hexdigest() != meta.get("result_sha256")
                ):
                    result["alerts"].append("local result changed " + r["id"])
    result["alerts"].extend(hook_alerts(Path.home()))
    if (config_dir() / "check-t3-remote").is_file():
        issues = remote_access.check()
        result["remote_access"] = {"host_checks_passed": not issues, "issues": issues}
        result["alerts"].extend(issues)
    flags = plan_failover.failover_config_dir()
    enabled = [r for r in ("hub", "mates") if (flags / ("enable-" + r)).is_file()]
    result.update(
        local=local,
        checked=now,
        failover_flags=[] if (flags / "disabled").exists() else enabled,
    )
    if result["failover_flags"]:
        ledger = plan_failover.failover_state_dir() / "state.json"
        result["switch_reports"] = {}
        result["alerts"].extend(
            rotation_alerts(ledger, now, result["failover_flags"], set(ids.keys()), result["switch_reports"])
        )
    if result.get("hub_reports", {}).get("waiting") or result.get("switch_reports", {}).get("waiting"):
        result["inspect_pending"] = "mate-status --inbox"
    return result


def read_status(record=False):
    try:
        data = snapshot(record)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
        data = dict(checked=time.time(), alerts=["snapshot unavailable " + type(exc).__name__])
    return data


def check_once() -> int:
    audit_root = audit_state_dir()
    if (audit_root / "disabled").exists():
        return 0
    pause_file = plan_failover.load_settings().get("pause_file")
    if is_paused(pause_file):
        return 0
    if not routine_host.active():
        return 2
    with claim(audit_root, "monitor") as held:
        if held is None:
            return 0
        data = read_status(record=True)
        escalate(audit_root, inbox_dir(), data, time.time())
        save(audit_root / "status.json", data)
        return int("roles" not in data)


def cached():
    try:
        data = json.loads((audit_state_dir() / "status.json").read_text())
        if 0 <= time.time() - data["checked"] <= 150:
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"alerts": ["No fresh snapshot"]}


def main(argv=None) -> int:
    os.umask(0o077)
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["--inbox"]:
        if len(args) > 2 or (len(args) == 2 and not re.fullmatch("[0-9a-f]{8}", args[1])):
            sys.exit("Usage: mate-status --inbox [REFERENCE]")
        try:
            print(json.dumps(read_inbox(args[1] if len(args) == 2 else None), indent=2))
        except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError):
            sys.exit("Inbox unavailable or reference ambiguous. Check current bindings and report list.")
        return 0
    if args == ["--check"]:
        return check_once()
    data = read_status()
    if args[:1] == ["--reviewed"]:
        from t3_orchestrator.handoffs import review

        if len(args) != 3:
            sys.exit("Usage: mate-status --reviewed TASK CHAIN < evidence-reference")
        key, expected_chain = args[1:]
        reference = sys.stdin.read(4097).strip()
        if len(reference) > 4096 or data.get("tickets", {}).get(key, {}).get("chain") != expected_chain:
            sys.exit("Handoff unavailable or changed. Inspect current evidence.")
        try:
            review(audit_state_dir(), data, key, reference)
        except (OSError, ValueError, TypeError) as error:
            sys.exit("Review held: " + str(error))
        current = read_status().get("tickets", {}).get(key, {})
        if current.get("review") != "checked" or current.get("chain") != expected_chain:
            sys.exit("Review readback failed. Inspect handoff.")
        print("Review recorded for " + key)
        return 0
    if args == ["--record"]:
        audit_root = audit_state_dir()
        audit_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        save(audit_root / "manual-status.json", data)
    else:
        print(json.dumps(data, indent=2))
    return int("roles" not in data)



if __name__ == "__main__":
    sys.exit(main())
