"""`first-mate doctor`: read-only setup, hook and routing checks."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
from typing import Any

from t3_orchestrator import ownership, plan_failover, scheduler
from t3_orchestrator.config import JS_DIR, hierarchy_path
from t3_orchestrator.first_mate_config import (
    ROLE_FILES,
    _find_t3_bin,
    _is_thread_live,
    _load_hierarchy_strict,
    _node_version,
    first_mate_config_path,
    installed_roles_dir,
    load_first_mate_config,
    off_switch_path,
)
from t3_orchestrator.ledger import default_ledger_root
from t3_orchestrator.t3_client import McpT3Client, T3Client, T3Error


def _command_runs_delegate_guard(command: str) -> bool:
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    idx = 0
    while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("/") and tokens[idx].split("=", 1)[0].isidentifier():
        idx += 1
    if idx < len(tokens) and tokens[idx] in ("env", "/usr/bin/env", "exec"):
        idx += 1
        while idx < len(tokens) and (tokens[idx].startswith("-") or ("=" in tokens[idx] and tokens[idx].split("=", 1)[0].isidentifier())):
            idx += 1
    if idx >= len(tokens):
        return False
    exe = tokens[idx]
    exe_name = Path(exe).name
    if exe_name == "t3-delegate-guard":
        return True
    if exe_name in ("sh", "bash", "zsh", "python", "python3") and idx + 1 < len(tokens):
        nxt = tokens[idx + 1]
        if not nxt.startswith("-") and Path(nxt).name == "t3-delegate-guard":
            return True
    return False


def _file_registers_delegate_guard(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("disableAllHooks") is True:
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    pre = hooks.get("PreToolUse")
    if not isinstance(pre, list):
        return False
    for entry in pre:
        if not isinstance(entry, dict) or entry.get("disabled") is True:
            continue
        sub_hooks = entry.get("hooks")
        if not isinstance(sub_hooks, list):
            continue
        for h in sub_hooks:
            if not isinstance(h, dict) or h.get("disabled") is True:
                continue
            if h.get("type") != "command":
                continue
            cmd = h.get("command")
            if isinstance(cmd, str) and _command_runs_delegate_guard(cmd):
                return True
    return False


def _hook_registration_status() -> tuple[bool, str, str]:
    guard = shutil.which("t3-delegate-guard") or str(Path.home() / ".local/bin/t3-delegate-guard")
    guard_ok = Path(guard).is_file() and os.access(guard, os.X_OK)
    if not guard_ok:
        return (
            False,
            f"t3-delegate-guard not found at {guard}",
            "Run ./install.sh to link t3-delegate-guard into ~/.local/bin",
        )
    candidates = [
        Path.home() / ".claude/settings.json",
        Path.home() / ".codex/hooks.json",
    ]
    registered_in = [str(p) for p in candidates if _file_registers_delegate_guard(p)]
    if registered_in:
        return True, f"t3-delegate-guard registered in {', '.join(registered_in)}", ""
    return (
        False,
        f"t3-delegate-guard present ({guard}) but not registered in ~/.claude/settings.json or ~/.codex/hooks.json",
        f"Add PreToolUse command hook pointing to {guard} (see docs/operations.md#delegation-hook)",
    )


def cmd_doctor(args: argparse.Namespace, client: T3Client | None = None) -> int:
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str, fix: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail, "fix": fix})

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    add(
        "python",
        "ok" if sys.version_info >= (3, 11) else "fail",
        f"Python {py_ver}",
        "" if sys.version_info >= (3, 11) else "Install Python 3.11 or newer",
    )

    nv = _node_version()
    node_ok = nv is not None and (nv[0] > 22 or (nv[0] == 22 and nv[1] >= 13))
    add(
        "node",
        "ok" if node_ok else "fail",
        f"Node v{nv[0]}.{nv[1]}" if nv else "node not found",
        "" if node_ok else "Install Node.js 22.13 or newer",
    )

    t3_bin = _find_t3_bin()
    add(
        "t3_cli",
        "ok" if t3_bin else "warn",
        t3_bin or "t3 CLI not found on PATH or ~/.t3/bin/t3",
        "" if t3_bin else "Install T3 Code and ensure 't3' is on PATH",
    )

    cfg_path = first_mate_config_path()
    loaded_cfg: dict[str, Any] | None = None
    if cfg_path.is_file():
        try:
            loaded_cfg = load_first_mate_config(strict=True)
            add("config", "ok", str(cfg_path))
        except ValueError as exc:
            add("config", "fail", str(exc), f"Repair {cfg_path} or run: first-mate init --apply --force")
    else:
        add("config", "warn", f"{cfg_path} not initialized", "Run: first-mate init --apply")
    missing_roles = [r for r in ROLE_FILES if not (installed_roles_dir() / r).is_file()]
    add(
        "role_files",
        "ok" if not missing_roles else "warn",
        f"All {len(ROLE_FILES)} role files installed" if not missing_roles else f"Missing: {', '.join(missing_roles)}",
        "" if not missing_roles else "Run: first-mate init --apply",
    )

    db = default_ledger_root() / "handoffs.sqlite"
    if db.exists():
        mode = stat.S_IMODE(os.stat(db).st_mode)
        add(
            "ledger",
            "ok" if (mode & 0o077) == 0 else "fail",
            f"{db} (mode {oct(mode)})",
            "" if (mode & 0o077) == 0 else f"Run: chmod 600 {db}",
        )
    else:
        add("ledger", "warn", f"{db} not yet created", "Run: first-mate init --apply")

    h_path = hierarchy_path()
    ids: dict[str, str] = {}
    group_id: str | None = None
    if h_path.exists():
        try:
            ids, group_id, _ = _load_hierarchy_strict(allow_missing=False)
            add("hierarchy", "ok", f"{len(ids)} role(s) in group {group_id}")
        except (OSError, ValueError) as exc:
            add(
                "hierarchy",
                "fail",
                f"{h_path} is invalid: {exc}",
                f"Repair {h_path} or run: first-mate init --apply --create-threads --force",
            )
    else:
        add("hierarchy", "warn", f"{h_path} not configured", "Run: first-mate init --apply --create-threads")

    disabled = off_switch_path().exists()
    add(
        "off_switch",
        "warn" if disabled else "ok",
        f"Paused by {off_switch_path()}" if disabled else "Active (no off-switch file)",
        f"Remove with: rm {off_switch_path()}" if disabled else "",
    )
    sched = scheduler.schedule_status()
    watcher_opted_in = bool(loaded_cfg and (loaded_cfg.get("opt_ins") or {}).get("watcher_enabled"))
    if sched["installed"]:
        state_lbl = "loaded" if sched["loaded"] else "installed (not loaded)"
        add("schedule", "ok" if sched["loaded"] else "warn", f"{sched['backend']} {state_lbl} ({sched['path']})", "" if sched["loaded"] else "Run: first-mate schedule install --apply")
    elif watcher_opted_in:
        add("schedule", "warn", f"watcher enabled but no repeating {sched['backend']} schedule installed", "Run: first-mate schedule install --apply")
    else:
        add("schedule", "info", f"not installed ({sched['backend']}; run `first-mate schedule install --apply` when ready)")

    if ids:
        owners = {r: ownership.thread_switch_owner(tid, role=r) for r, tid in ids.items()}
        summary = ", ".join(f"{r}={o}" for r, o in owners.items())
        add("switch_ownership", "ok", summary)

        stuck = _unroutable_roles()
        add(
            "failover_routes",
            "warn" if stuck else "ok",
            _describe_roles(stuck) if stuck else "Every role plan failover manages can be routed",
            "Run: plan-failover --dry-run, then set a catalog model on each named thread" if stuck else "",
        )

    if loaded_cfg and (loaded_cfg.get("opt_ins") or {}).get("hooks_enabled"):
        h_ok, h_detail, h_fix = _hook_registration_status()
        add("hooks", "ok" if h_ok else "warn", h_detail, h_fix)

    qa = shutil.which("quota-axi")
    add(
        "quota_axi",
        "ok" if qa else "info",
        qa or "not installed (plan switching uses plan_preference or tier-matched catalog order)",
        "",
    )

    if not args.offline:
        t3 = client or McpT3Client()
        try:
            st = t3.status()
            add(
                "t3_mcp",
                "ok",
                f"Connected to T3 {st.get('serverVersion')} ({st.get('toolCount', '?')} tools, env {st.get('environmentId')})",
            )
            if ids:
                missing_t = [r for r, tid in ids.items() if not _is_thread_live(t3, tid)]
                add(
                    "thread_bindings",
                    "ok" if not missing_t else "fail",
                    "All hierarchy threads verified live" if not missing_t else f"Missing in T3: {', '.join(missing_t)}",
                    "" if not missing_t else "Run: first-mate init --apply --create-threads",
                )
        except T3Error as exc:
            fix = (
                f"Run: node {JS_DIR / 't3-mcp.mjs'} login --access full-access"
                if exc.code in ("no_credential", "credential_expired", "unauthorized")
                else "Start T3 Code and check `t3 mcp url`"
            )
            add("t3_mcp", "fail", f"{exc.code}: {exc}", fix)

    failed = [c for c in checks if c["status"] == "fail"]
    report = {"ok": len(failed) == 0, "checks": checks}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for c in checks:
            tag = c["status"].upper().ljust(4)
            print(f"[{tag}] {c['name']}: {c['detail']}")
            if c["fix"]:
                print(f"       fix: {c['fix']}")
    return 0 if report["ok"] else 1


def _unroutable_roles() -> dict[str, str]:
    try:
        return plan_failover.unroutable_roles()
    except (OSError, ValueError, AttributeError) as exc:
        return {"all roles": f"failover state unreadable ({type(exc).__name__})"}


def _describe_roles(roles: dict[str, str]) -> str:
    return ", ".join(f"{role} ({reason})" for role, reason in sorted(roles.items()))
