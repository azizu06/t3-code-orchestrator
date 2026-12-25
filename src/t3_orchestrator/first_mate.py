"""Unified `first-mate` CLI for T3 Code hierarchy setup, supervision, recovery, and status."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

from t3_orchestrator import ownership, scheduler
from t3_orchestrator.config import (
    JS_DIR,
    REPO_ROOT,
    config_dir,
    hierarchy_path,
    load_hierarchy,
    state_dir,
    t3_db_path,
    t3_home,
)
from t3_orchestrator.contracts import ContractError, validate_contract
from t3_orchestrator.ledger import LedgerError, TaskLedger, default_ledger_root
from t3_orchestrator.protocol import ProtocolError, build_envelope
from t3_orchestrator.recovery import RecoveryOptions, recover_task
from t3_orchestrator.t3_client import (
    FakeT3Client,
    McpT3Client,
    T3Client,
    T3Error,
    T3UnreachableError,
)
from t3_orchestrator.watcher import WatchOptions, climb_question, route_answer, watch_cycle

ROLES_SOURCE_DIR = REPO_ROOT / "roles"
ROLE_FILES = ("first-mate.md", "second-mate.md", "crew-mate.md")
ROLE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
RUNTIME_MODES = ("approval-required", "auto-accept-edits", "auto", "full-access")
DEFAULT_RUNTIME_MODE = "approval-required"


def first_mate_config_path() -> Path:
    return config_dir() / "first-mate.json"


def off_switch_path() -> Path:
    return config_dir() / "disabled"


def installed_roles_dir() -> Path:
    return config_dir() / "roles"


def _default_first_mate_config() -> dict[str, Any]:
    return {
        "version": 1,
        "project_root": None,
        "runtime_mode": DEFAULT_RUNTIME_MODE,
        "plan_switch_owner": "auto",
        "plan_preference": [],
        "group": {"id": None, "name": "hub"},
        "opt_ins": {
            "create_threads": False,
            "watcher_enabled": False,
            "auto_continue": False,
            "auto_plan_switch": False,
            "auto_replace": False,
            "hooks_enabled": False,
        },
        "watcher": {
            "ack_timeout_secs": 300,
            "stuck_after_secs": 1800,
            "review_reminder_secs": 1800,
            "pause_file": None,
        },
        "roles_dir": str(installed_roles_dir()),
        "off_switch": str(off_switch_path()),
    }


def load_first_mate_config(*, strict: bool = True) -> dict[str, Any]:
    path = first_mate_config_path()
    if not path.is_file():
        return _default_first_mate_config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError(f"invalid first-mate config at {path}: {exc}") from exc
        return _default_first_mate_config()
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(f"invalid first-mate config at {path}: expected JSON object")
        return _default_first_mate_config()
    opt_ins = raw.get("opt_ins")
    if opt_ins is not None:
        if not isinstance(opt_ins, dict):
            if strict:
                raise ValueError(f"invalid first-mate config at {path}: opt_ins must be a JSON object")
            return _default_first_mate_config()
        for k, v in opt_ins.items():
            if not isinstance(v, bool):
                if strict:
                    raise ValueError(
                        f"invalid first-mate config at {path}: opt_ins.{k} must be a boolean, got {type(v).__name__}"
                    )
                return _default_first_mate_config()
    watcher = raw.get("watcher")
    if watcher is not None:
        if not isinstance(watcher, dict):
            if strict:
                raise ValueError(f"invalid first-mate config at {path}: watcher must be a JSON object")
            return _default_first_mate_config()
        for num_key in ("ack_timeout_secs", "stuck_after_secs", "review_reminder_secs"):
            if num_key in watcher:
                val = watcher[num_key]
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                    if strict:
                        raise ValueError(
                            f"invalid first-mate config at {path}: watcher.{num_key} must be a non-negative number"
                        )
                    return _default_first_mate_config()
    rm = raw.get("runtime_mode")
    if rm is not None and rm not in RUNTIME_MODES:
        if strict:
            raise ValueError(f"invalid first-mate config at {path}: invalid runtime_mode {rm!r}")
        return _default_first_mate_config()
    pso = raw.get("plan_switch_owner")
    if pso is not None and pso not in ownership.VALID_OWNERS:
        if strict:
            raise ValueError(f"invalid first-mate config at {path}: invalid plan_switch_owner {pso!r}")
        return _default_first_mate_config()
    pp = raw.get("plan_preference")
    if pp is not None and (not isinstance(pp, list) or not all(isinstance(x, str) for x in pp)):
        if strict:
            raise ValueError(f"invalid first-mate config at {path}: plan_preference must be a list of strings")
        return _default_first_mate_config()
    merged = _default_first_mate_config()
    merged.update(raw)
    if isinstance(opt_ins, dict):
        merged["opt_ins"] = {**merged["opt_ins"], **opt_ins}
    return merged


def _write_json(path: Path, data: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _node_version() -> tuple[int, int] | None:
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.check_output([node, "--version"], text=True, timeout=5).strip()
        m = re.match(r"v(\d+)\.(\d+)", out)
        return (int(m.group(1)), int(m.group(2))) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def _find_t3_bin() -> str | None:
    found = shutil.which("t3")
    if found:
        return found
    candidate = Path.home() / ".t3/bin/t3"
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


def _pick_default_selection(client: T3Client, explicit_model: str | None) -> dict[str, Any]:
    if explicit_model:
        if ":" not in explicit_model:
            raise ValueError("--model must use '<providerInstanceId>:<modelId>'")
        inst, model = explicit_model.split(":", 1)
        return {"instanceId": inst.strip(), "model": model.strip()}
    caps = client.capabilities()
    for prov in caps.get("providers") or []:
        if prov.get("constraints"):
            continue
        models = prov.get("models") or []
        if models:
            return {"instanceId": prov["providerInstanceId"], "model": models[0]["id"]}
    raise ValueError("no usable provider instance found in T3 orchestrator_capabilities")


def _ask_yes_no(prompt: str, default: bool = False) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    ans = input(f"{prompt} {suffix} ").strip().lower()
    if not ans:
        return default
    return ans in ("y", "yes")


def _safe_load_hierarchy() -> tuple[dict[str, str], str | None, tuple[str, ...]]:
    try:
        ids, group_id, managed = load_hierarchy()
        return ids, group_id, managed
    except (OSError, ValueError):
        return {}, None, ()


def _load_hierarchy_strict(*, allow_missing: bool = True) -> tuple[dict[str, str], str | None, tuple[str, ...]]:
    h_path = hierarchy_path()
    if not h_path.exists():
        if allow_missing:
            return {}, None, ()
        raise ValueError(f"hierarchy file not found at {h_path}")
    return load_hierarchy()


def _resolve_role_file(level: str) -> Path:
    if level == "first-mate":
        fname = "first-mate.md"
    elif level == "second-mate":
        fname = "second-mate.md"
    else:
        fname = "crew-mate.md"
    installed = installed_roles_dir() / fname
    return installed if installed.is_file() else (ROLES_SOURCE_DIR / fname)


def _is_thread_live(client: T3Client, thread_id: str) -> bool:
    """Verify a thread ID directly via read_thread (O(1), unaffected by list pagination)."""
    try:
        snap = client.read_thread(thread_id, limit=1, run_limit=1)
    except T3Error:
        return False
    thread = snap.get("thread") or {}
    return bool(thread.get("threadId") == thread_id and not thread.get("archived"))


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


def _clear_hierarchy_failover_roles(h_path: Path) -> bool:
    if not h_path.is_file() or h_path.suffix.lower() != ".json":
        return False
    try:
        raw = json.loads(h_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    if raw.get("managed_failover_roles") == []:
        return False
    raw["managed_failover_roles"] = []
    _write_json(h_path, raw)
    return True


def cmd_init(args: argparse.Namespace, client: T3Client | None = None) -> int:
    cfg_path = first_mate_config_path()
    h_path = hierarchy_path()
    roles_dst = installed_roles_dir()

    if args.undo:
        # Stop and remove any installed schedule FIRST, while the off switch (if present) still holds.
        sched_removed = scheduler.remove_schedule()
        cleared_failover = _clear_hierarchy_failover_roles(h_path)
        removed: list[str] = []
        for target in (cfg_path, off_switch_path()):
            if target.exists():
                target.unlink()
                removed.append(str(target))
        if roles_dst.is_dir():
            for name in ROLE_FILES:
                rf = roles_dst / name
                if rf.exists():
                    rf.unlink()
                    removed.append(str(rf))
        result = {
            "ok": True,
            "action": "undo",
            "removed": removed,
            "cleared_failover_roles": cleared_failover,
            "schedule_removed": sched_removed,
            "note": "Existing T3 threads and handoffs.sqlite were preserved.",
        }
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            extra = " Cleared managed_failover_roles." if cleared_failover else ""
            sched_note = f" Removed {sched_removed['backend']} watcher schedule." if sched_removed.get("removed") else ""
            print(f"Undo complete. Removed {len(removed)} files.{extra}{sched_note} Existing T3 threads and ledger preserved.")
        return 0

    if args.apply and off_switch_path().exists():
        raise ValueError(
            f"off switch is active ({off_switch_path()}); remove it before running `first-mate init --apply`"
        )

    if cfg_path.exists():
        try:
            existing_cfg = load_first_mate_config(strict=True)
        except ValueError as exc:
            if not args.force:
                raise ValueError(f"{exc}; repair it or pass --force to replace") from exc
            existing_cfg = _default_first_mate_config()
    else:
        existing_cfg = _default_first_mate_config()

    if h_path.exists():
        try:
            existing_ids, existing_group_id, existing_managed = _load_hierarchy_strict(allow_missing=False)
        except (OSError, ValueError) as exc:
            if not args.force:
                raise ValueError(
                    f"existing hierarchy file {h_path} is invalid ({exc}); repair it or pass --force to replace"
                ) from exc
            existing_ids, existing_group_id, existing_managed = {}, None, ()
    else:
        existing_ids, existing_group_id, existing_managed = {}, None, ()

    opt_ins = dict(existing_cfg.get("opt_ins") or {})
    flag_map = {
        "create_threads": args.create_threads,
        "watcher_enabled": args.enable_watcher,
        "auto_continue": args.enable_auto_continue,
        "auto_plan_switch": args.enable_auto_plan_switch,
        "auto_replace": args.enable_auto_replace,
        "hooks_enabled": args.enable_hooks,
    }
    any_explicit = any(v is not None for v in flag_map.values())
    if args.interactive and sys.stdin.isatty() and not any_explicit and not args.json:
        opt_ins["create_threads"] = _ask_yes_no("Create or adopt First Mate and Second Mate threads in T3?", False)
        opt_ins["watcher_enabled"] = _ask_yes_no("Enable the deterministic watcher?", False)
        opt_ins["auto_continue"] = _ask_yes_no("Enable automatic continue on failed workers?", False)
        opt_ins["auto_plan_switch"] = _ask_yes_no("Enable automatic plan switching on quota errors?", False)
        opt_ins["auto_replace"] = _ask_yes_no("Enable bounded worker replacement if switch/continue fails?", False)
        opt_ins["hooks_enabled"] = _ask_yes_no("Enable local pre-tool delegation guard hooks?", False)
    else:
        for key, val in flag_map.items():
            if val is not None:
                opt_ins[key] = bool(val)

    runtime_mode = args.runtime_mode or existing_cfg.get("runtime_mode") or DEFAULT_RUNTIME_MODE
    if runtime_mode not in RUNTIME_MODES:
        raise ValueError(f"invalid --runtime-mode {runtime_mode!r}")

    second_mates: list[str] = []
    if args.second_mates:
        for raw in args.second_mates.split(","):
            name = raw.strip()
            if not name:
                continue
            if not ROLE_NAME_RE.fullmatch(name) or name == "hub":
                raise ValueError(f"invalid second mate name {name!r}")
            if name not in second_mates:
                second_mates.append(name)

    project_root = str(Path(args.project or existing_cfg.get("project_root") or Path.cwd()).resolve())
    group_id = existing_group_id or (existing_cfg.get("group") or {}).get("id") or str(uuid.uuid4())
    group_name = args.group_name or (existing_cfg.get("group") or {}).get("name") or "hub"

    plan: dict[str, Any] = {
        "mode": "apply" if args.apply else "dry-run",
        "project_root": project_root,
        "runtime_mode": runtime_mode,
        "config_path": str(cfg_path),
        "hierarchy_path": str(h_path),
        "roles_dir": str(roles_dst),
        "group": {"id": group_id, "name": group_name},
        "second_mates": second_mates,
        "opt_ins": opt_ins,
        "off_switch": f"touch {off_switch_path()}",
        "undo": "first-mate init --undo",
        "checks": {
            "python_ok": sys.version_info >= (3, 11),
            "node_version": _node_version(),
            "t3_bin": _find_t3_bin(),
            "quota_axi_present": shutil.which("quota-axi") is not None,
        },
        "threads": {},
        "roles_installed": [],
    }
    if opt_ins.get("hooks_enabled"):
        hook_ok, hook_detail, hook_fix = _hook_registration_status()
        plan["hooks"] = {"registered": hook_ok, "detail": hook_detail, "next_step": hook_fix}

    if not args.apply:
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print("First Mate init (dry run — pass --apply to write files and apply opt-ins)")
            print(f"  Project root:  {project_root}")
            print(f"  Runtime mode:  {runtime_mode}")
            print(f"  Config file:   {cfg_path}")
            print(f"  Roles dir:     {roles_dst}")
            print(f"  Group:         {group_name} ({group_id})")
            print(f"  Second Mates:  {', '.join(second_mates) if second_mates else '(none)'}")
            print("  Opt-ins:")
            for k, v in opt_ins.items():
                print(f"    {k}: {'on' if v else 'off'}")
            print(f"  Off switch:    {plan['off_switch']}")
            print(f"  Undo command:  {plan['undo']}")
        return 0

    # Apply mode: install role files idempotently
    roles_dst.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ROLE_FILES:
        src = ROLES_SOURCE_DIR / name
        dst = roles_dst / name
        if src.is_file() and (args.force or not dst.exists()):
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(dst, 0o600)
            plan["roles_installed"].append(str(dst))

    # Initialize ledger (creates mode 0600 handoffs.sqlite)
    TaskLedger(default_ledger_root())

    # Optionally create or adopt T3 threads
    role_ids = dict(existing_ids)
    will_write_hierarchy = bool(opt_ins.get("create_threads") or (h_path.is_file() and role_ids))
    if will_write_hierarchy and h_path.suffix.lower() != ".json":
        raise ValueError(
            f"refusing to write JSON to non-JSON hierarchy file {h_path}; "
            "set T3_ORCHESTRATOR_HIERARCHY to a .json path"
        )
    if opt_ins.get("create_threads"):
        t3 = client or McpT3Client()
        if args.login and isinstance(t3, McpT3Client):
            t3.login(t3_bin=_find_t3_bin() or "t3")
        proj = t3.ensure_project(project_root, title=Path(project_root).name)
        project_id = proj["projectId"]
        selection = _pick_default_selection(t3, args.model or existing_cfg.get("default_model"))
        existing_threads = {
            t["title"]: t["threadId"]
            for t in t3.list_threads(project_id=project_id)
            if not t.get("archived") and t.get("title")
        }
        desired_roles = ["hub", *second_mates]
        for role in desired_roles:
            stored_tid = role_ids.get(role)
            if stored_tid and _is_thread_live(t3, stored_tid):
                tid = stored_tid
                action = "adopted"
            elif existing_threads.get(role):
                tid = existing_threads[role]
                action = "adopted"
            else:
                launched = t3.launch_thread(
                    {
                        "projectId": project_id,
                        "title": role,
                        "modelSelection": selection,
                        "runtimeMode": runtime_mode,
                    },
                )
                tid = launched["threadId"]
                action = "recreated" if stored_tid else "created"
            grouped = False
            try:
                t3.group_thread(tid, {"id": group_id, "name": group_name}, action="group")
                grouped = True
            except T3Error:
                grouped = False
            role_ids[role] = tid
            plan["threads"][role] = {"thread_id": tid, "action": action, "grouped": grouped}

        if opt_ins.get("auto_plan_switch"):
            managed = list(existing_managed) if existing_managed else []
            for r in desired_roles:
                if r not in managed:
                    managed.append(r)
        else:
            managed = []
        _write_json(
            h_path,
            {
                "hub": "hub",
                "group": {"id": group_id, "name": group_name},
                "roles": role_ids,
                "managed_failover_roles": managed,
            },
        )
    elif h_path.is_file() and role_ids:
        if not opt_ins.get("auto_plan_switch"):
            managed = []
        else:
            managed = list(existing_managed) if existing_managed else list(role_ids.keys())
        _write_json(
            h_path,
            {
                "hub": "hub",
                "group": {"id": group_id, "name": group_name},
                "roles": role_ids,
                "managed_failover_roles": managed,
            },
        )

    preserved_project_id = (
        existing_cfg.get("project_id")
        if existing_cfg.get("project_root") == project_root
        else None
    )
    new_cfg = {
        "version": 1,
        "project_root": project_root,
        "project_id": project_id if opt_ins.get("create_threads") else preserved_project_id,
        "default_model": args.model or existing_cfg.get("default_model"),
        "runtime_mode": runtime_mode,
        "plan_switch_owner": existing_cfg.get("plan_switch_owner") or "auto",
        "plan_preference": list(existing_cfg.get("plan_preference") or []),
        "group": {"id": group_id, "name": group_name},
        "opt_ins": opt_ins,
        "watcher": existing_cfg.get("watcher")
        or {
            "ack_timeout_secs": 300,
            "stuck_after_secs": 1800,
            "review_reminder_secs": 1800,
            "pause_file": None,
        },
        "roles_dir": str(roles_dst),
        "off_switch": str(off_switch_path()),
    }
    _write_json(cfg_path, new_cfg)
    if getattr(args, "install_schedule", False):
        plan["schedule"] = scheduler.install_schedule(
            interval_secs=int(getattr(args, "schedule_interval", 60) or 60),
            backend=getattr(args, "schedule_backend", "auto") or "auto",
            apply=True,
        )
    plan["ok"] = True

    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"First Mate initialized in {config_dir()}.")
        if plan["roles_installed"]:
            print(f"  Installed {len(plan['roles_installed'])} role file(s) in {roles_dst}.")
        for role, info in plan["threads"].items():
            print(f"  {role}: {info['action']} ({info['thread_id']})")
        if opt_ins.get("hooks_enabled"):
            h_info = plan.get("hooks") or {}
            print(f"  Hooks:      {h_info.get('detail')}")
            if h_info.get("next_step"):
                print(f"              {h_info['next_step']}")
        print(f"  Off switch: {plan['off_switch']}")
        print(f"  Undo:       {plan['undo']}")
    return 0


def cmd_doctor(args: argparse.Namespace, client: T3Client | None = None) -> int:
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str, fix: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail, "fix": fix})

    # 1. Python
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    add(
        "python",
        "ok" if sys.version_info >= (3, 11) else "fail",
        f"Python {py_ver}",
        "" if sys.version_info >= (3, 11) else "Install Python 3.11 or newer",
    )

    # 2. Node
    nv = _node_version()
    node_ok = nv is not None and (nv[0] > 22 or (nv[0] == 22 and nv[1] >= 13))
    add(
        "node",
        "ok" if node_ok else "fail",
        f"Node v{nv[0]}.{nv[1]}" if nv else "node not found",
        "" if node_ok else "Install Node.js 22.13 or newer",
    )

    # 3. T3 CLI
    t3_bin = _find_t3_bin()
    add(
        "t3_cli",
        "ok" if t3_bin else "warn",
        t3_bin or "t3 CLI not found on PATH or ~/.t3/bin/t3",
        "" if t3_bin else "Install T3 Code and ensure 't3' is on PATH",
    )

    # 4. Config & role files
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

    # 5. Ledger permissions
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

    # 6. Hierarchy config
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

    # 7. Off switch, schedule, ownership, & optional hooks check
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

    if loaded_cfg and (loaded_cfg.get("opt_ins") or {}).get("hooks_enabled"):
        h_ok, h_detail, h_fix = _hook_registration_status()
        add("hooks", "ok" if h_ok else "warn", h_detail, h_fix)

    # 8. Optional quota-axi
    qa = shutil.which("quota-axi")
    add(
        "quota_axi",
        "ok" if qa else "info",
        qa or "not installed (plan switching uses plan_preference or tier-matched catalog order)",
        "",
    )

    # 9. Live T3 /mcp capability gate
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


def _reconcile_live_threads(
    tasks: list[dict[str, Any]], client: T3Client | None, offline: bool
) -> tuple[str, dict[str, dict[str, Any]]]:
    if offline:
        return "offline", {}
    t3 = client or McpT3Client()
    live: dict[str, dict[str, Any]] = {}
    try:
        t3.status()
    except T3Error as exc:
        return f"unknown ({exc})", {}
    for task in tasks:
        tid = task.get("thread_id")
        if not tid:
            continue
        try:
            snap = t3.read_thread(tid, limit=8, run_limit=2)
            pending = t3.pending_requests(tid)
            thread = snap.get("thread") or {}
            live[task["task_id"]] = {
                "status": thread.get("status"),
                "active_run_id": thread.get("activeRunId"),
                "provider": thread.get("providerInstanceId"),
                "model": thread.get("model"),
                "questions": pending.get("questions") or [],
                "approval_count": int(pending.get("approvalCount") or 0),
            }
        except T3Error:
            live[task["task_id"]] = {"status": "unknown"}
    return "reachable", live


def cmd_start(args: argparse.Namespace, client: T3Client | None = None) -> int:
    role = args.role or "hub"
    ledger = TaskLedger(default_ledger_root())
    cfg = load_first_mate_config()
    ids, _, _ = _safe_load_hierarchy()
    all_open = ledger.list_tasks(include_terminal=False)
    if role == "hub":
        scoped = all_open
    else:
        scoped = [t for t in all_open if t["owner_role"] == role or t["parent_role"] == role]

    t3_state, live_map = _reconcile_live_threads(scoped, client, args.offline)
    wakes = ledger.pending_wakes(target_role=role)
    incidents = [
        inc for inc in ledger.open_incidents()
        if role == "hub" or any(t["task_id"] == inc.get("task_id") for t in scoped)
    ]
    role_file = installed_roles_dir() / (
        "first-mate.md" if role == "hub" else "second-mate.md"
    )
    if not role_file.is_file():
        role_file = ROLES_SOURCE_DIR / role_file.name

    open_questions: list[dict[str, Any]] = []
    for t in scoped:
        if t["state"] != "question":
            continue
        q_text = ""
        q_req = t.get("pending_request_id")
        live_qs = (live_map.get(t["task_id"]) or {}).get("questions") or []
        if live_qs:
            q_text = str(live_qs[0].get("question") or live_qs[0].get("prompt") or live_qs[0].get("text") or "")
            q_req = q_req or live_qs[0].get("requestId")
        if not q_text:
            for env in reversed(ledger.list_envelopes(t["task_id"])):
                if env.get("kind") == "ASK":
                    q_text = str(env.get("body") or "")
                    break
        enriched = dict(t)
        enriched["question_text"] = q_text
        enriched["question_request_id"] = q_req
        open_questions.append(enriched)
    unread_reports = [t for t in scoped if t["state"] == "reported"]
    blocked_or_failed = [t for t in scoped if t["state"] in ("blocked", "failed")]
    active_tasks = [t for t in scoped if t["state"] in ("pending", "assigned", "active", "verified")]

    bound_second_mates = sorted(r for r in ids if r != "hub")
    digest = {
        "role": role,
        "role_file": str(role_file),
        "project_root": cfg.get("project_root"),
        "project_id": cfg.get("project_id"),
        "bound_roles": sorted(ids.keys()),
        "second_mates": bound_second_mates,
        "t3_state": t3_state,
        "open_tasks": scoped,
        "open_questions": open_questions,
        "unread_reports": unread_reports,
        "blocked_or_failed": blocked_or_failed,
        "unresolved_incidents": incidents,
        "queued_wakes": wakes,
        "live": live_map,
    }
    if args.json:
        print(json.dumps(digest, indent=2))
        return 0

    print(f"# First Mate Session Start ({role})")
    print(f"Role contract: {role_file}")
    if cfg.get("project_root"):
        print(f"Project root:  {cfg['project_root']}")
    if ids:
        print(f"Bound roles:   {', '.join(sorted(ids.keys()))}")
    print(f"T3 server:     {t3_state}")
    print("")
    print(f"## Open tasks ({len(scoped)})")
    if not scoped:
        print("  (none)")
    for t in active_tasks + open_questions + unread_reports + blocked_or_failed:
        live_info = live_map.get(t["task_id"], {})
        live_s = f" live={live_info.get('status')}" if live_info else ""
        print(
            f"  - {t['task_id']} [{t['state']}] owner={t['owner_role']} parent={t['parent_role']}"
            f" attempts={t['attempts']}/{t['max_retries']}{live_s}"
        )
    if unread_reports:
        print(f"\n## Unread reports awaiting verification ({len(unread_reports)})")
        for t in unread_reports:
            ev = t.get("evidence") or {}
            rev = ev.get("report_revision") or "<rev>"
            summary = ev.get("report_summary") or ""
            if summary:
                print(f"  - {t['task_id']} (owner={t['owner_role']}): {summary}")
            print(
                f"    verify: first-mate task verify {t['task_id']}"
                f" --verifier {role} --revision {rev} --passed|--failed --detail \"<what you checked>\""
            )
    if open_questions:
        print(f"\n## Open questions ({len(open_questions)})")
        for t in open_questions:
            req_s = f" request={t['question_request_id']}" if t.get("question_request_id") else ""
            q_s = f" — {t['question_text']}" if t.get("question_text") else ""
            print(f"  - {t['task_id']}: ask_path={t.get('ask_path')}{req_s}{q_s}")
    if incidents:
        print(f"\n## Unresolved incidents ({len(incidents)})")
        for inc in incidents:
            print(f"  - {inc['incident_key']}: {inc['detail']}")
    print(f"\n## Queued wakes ({len(wakes)})")
    if not wakes:
        print("  (none)")
    for w in wakes:
        print(f"  - {w['wake_id']} [{w['kind']}] task={w.get('task_id') or '-'}")
        print(f"    ack after handling: first-mate wake ack {w['wake_id']}")
    return 0


def cmd_status(args: argparse.Namespace, client: T3Client | None = None) -> int:
    ledger = TaskLedger(default_ledger_root())
    cfg = load_first_mate_config()
    tasks = ledger.list_tasks(include_terminal=False)
    t3_state, live_map = _reconcile_live_threads(tasks, client, args.offline)
    wakes = ledger.pending_wakes()
    incidents = ledger.open_incidents()

    waiting_person = [
        t for t in tasks
        if t["state"] in ("question", "verified")
        or (live_map.get(t["task_id"], {}).get("approval_count", 0) > 0)
    ]
    failed = [t for t in tasks if t["state"] in ("failed", "blocked")]
    running = [t for t in tasks if t["state"] in ("pending", "assigned", "active", "reported")]

    opt_ins = cfg.get("opt_ins") or {}
    enabled_opt_ins = [k for k, v in opt_ins.items() if v is True]
    off_active = off_switch_path().exists()
    if off_active:
        automation_mode = "paused"
        status_flag = "PAUSED (off switch active)"
    elif not enabled_opt_ins:
        automation_mode = "off"
        status_flag = "OFF (all opt-ins disabled)"
    else:
        automation_mode = "on"
        status_flag = f"ON ({', '.join(enabled_opt_ins)})"
    sched = scheduler.schedule_status()

    payload = {
        "t3_state": t3_state,
        "off_switch_active": off_active,
        "automation_mode": automation_mode,
        "enabled_opt_ins": enabled_opt_ins,
        "schedule": sched,
        "opt_ins": opt_ins,
        "waiting_on_person": waiting_person,
        "running": running,
        "failed_or_blocked": failed,
        "pending_wakes": len(wakes),
        "open_incidents": len(incidents),
        "live": live_map,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    sched_label = f"{sched['backend']} ({'loaded' if sched['loaded'] else 'installed'})" if sched["installed"] else "not installed"
    print(f"First Mate Status | T3: {t3_state} | Automation: {status_flag} | Schedule: {sched_label} | Wakes: {len(wakes)} | Incidents: {len(incidents)}")
    print("")
    print(f"Waiting on person ({len(waiting_person)}):")
    if not waiting_person:
        print("  none")
    for t in waiting_person:
        print(f"  - {t['task_id']} [{t['state']}] owner={t['owner_role']}: {t['contract']['goal']}")
    print(f"\nIn flight ({len(running)}):")
    if not running:
        print("  none")
    for t in running:
        live = live_map.get(t["task_id"], {})
        model = live.get("model") or t.get("model") or "-"
        print(f"  - {t['task_id']} [{t['state']}] owner={t['owner_role']} model={model}")
    print(f"\nFailed / Blocked ({len(failed)}):")
    if not failed:
        print("  none")
    for t in failed:
        print(
            f"  - {t['task_id']} [{t['state']}] attempts={t['attempts']}/{t['max_retries']}"
            f" error={t.get('last_error_class') or '-'}"
        )
    return 0


def _run_done_when_checks(contract: dict[str, Any], cwd: Path | None) -> tuple[bool, bool, int, str]:
    results: list[str] = []
    all_ok = True
    has_manual = False
    exec_count = 0
    for check in contract.get("done_when") or []:
        kind = check.get("kind")
        val = check.get("value", "")
        if kind == "command":
            exec_count += 1
            try:
                proc = subprocess.run(val, shell=True, cwd=cwd, capture_output=True, text=True, timeout=120)
                ok = proc.returncode == 0
                results.append(f"cmd `{val}` -> exit {proc.returncode}")
            except subprocess.TimeoutExpired:
                ok = False
                results.append(f"cmd `{val}` -> timed out after 120s")
            all_ok = all_ok and ok
        elif kind == "file":
            exec_count += 1
            target = (cwd / val) if (cwd and not Path(val).is_absolute()) else Path(val)
            ok = target.exists()
            all_ok = all_ok and ok
            results.append(f"file `{val}` -> {'exists' if ok else 'missing'}")
        else:
            has_manual = True
            results.append(f"{kind} `{val}` -> manual")
    return all_ok, has_manual, exec_count, "; ".join(results) or "no executable checks"


def _format_task_message(task: dict[str, Any], contract: Any, *, attempt_request_id: str) -> str:
    task_id = task["task_id"]
    role_file = _resolve_role_file(str(task["level"]))
    lines = [
        f"[{task['parent_role']}] TASK: [id={task_id}] {contract.goal}",
        f"Attempt-ID: {attempt_request_id}",
        f"Role contract: {role_file} (read and follow first)",
        f"Allowed scope: {', '.join(contract.allowed_scope)}",
        f"Effects: {contract.effects} | Delivery: {contract.delivery} | Retry limit: {contract.retry_limit}",
        f"Done when: {', '.join(f'{x.kind}: {x.value}' for x in contract.done_when)}",
    ]
    if contract.approval_quote is not None:
        lines.append(f"Approval quote: {contract.approval_quote.quote}")
        lines.append(f"Approval scope: {contract.approval_quote.scope}")
        if contract.approval_quote.source_message_id:
            lines.append(f"Approval source: {contract.approval_quote.source_message_id}")
    lines.extend(
        [
            "Report commands:",
            f'  ACK:     first-mate task ack {task_id} --body "<starting note>"',
            f'  UPDATE:  first-mate task update {task_id} --body "<progress>"',
            f'  ASK:     first-mate task ask {task_id} --body "<question and recommendation>"',
            f'  BLOCKED: first-mate task blocked {task_id} --body "<error and recommendation>"',
            f'  DONE:    first-mate task done {task_id} --body "<summary>" --evidence "<proof>"',
        ]
    )
    return "\n".join(lines)


def cmd_task(args: argparse.Namespace, client: T3Client | None = None) -> int:
    ledger = TaskLedger(default_ledger_root())
    sub = args.task_cmd

    if sub == "create":
        if args.contract_file:
            raw_contract = json.loads(Path(args.contract_file).read_text(encoding="utf-8"))
        else:
            done_when = [{"kind": "command", "value": c} for c in (args.done_cmd or [])] + [
                {"kind": "assertion", "value": a} for a in (args.done_when or [])
            ]
            raw_contract = {
                "goal": args.goal or "",
                "done_when": done_when,
                "allowed_scope": args.scope or [],
                "effects": args.effects,
                "delivery": args.delivery,
                "retry_limit": args.retry_limit,
            }
            if args.approval_quote:
                raw_contract["approval_quote"] = {
                    "quote": args.approval_quote,
                    "scope": args.approval_scope or "",
                    "source_message_id": args.approval_source,
                }
        task = ledger.create_task(
            task_id=args.task_id,
            owner_role=args.owner,
            parent_role=args.parent,
            level=args.level,
            contract=raw_contract,
            parent_task_id=args.parent_task,
            worktree_path=args.worktree,
            branch=args.branch,
        )
        print(json.dumps(task, indent=2))
        return 0

    if sub == "launch":
        if off_switch_path().exists():
            raise ValueError(
                f"off switch is active ({off_switch_path()}); remove it before launching or assigning tasks"
            )
        cfg = load_first_mate_config(strict=True)
        opt_ins = cfg.get("opt_ins") or {}
        t3 = client or McpT3Client()
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        c = validate_contract(task["contract"], depth=int(task["depth"]))

        # Second Mate tasks assign to an existing bound thread in hierarchy.json rather than launching a new thread
        if task["level"] == "second-mate":
            ids, _, _ = _load_hierarchy_strict(allow_missing=False)
            bound_tid = ids.get(task["owner_role"])
            if not bound_tid:
                raise ValueError(
                    f"Second Mate role {task['owner_role']!r} is not bound in {hierarchy_path()}; "
                    "run `first-mate init --apply --create-threads`"
                )
            if not _is_thread_live(t3, bound_tid):
                raise ValueError(
                    f"bound thread {bound_tid!r} for role {task['owner_role']!r} is not live in T3; "
                    "run `first-mate init --apply --create-threads`"
                )
            attempt = ledger.reserve_attempt(
                args.task_id,
                "launch",
                allow_initial_launch=True,
            )
            msg = _format_task_message(task, c, attempt_request_id=attempt["request_id"])
            sent = t3.send_message(
                bound_tid,
                msg,
                mode="auto",
                client_request_id=attempt["request_id"],
            )
            ledger.bind_thread(
                args.task_id,
                thread_id=bound_tid,
                run_id=sent.get("runId"),
                worktree_path=task.get("worktree_path"),
                branch=task.get("branch"),
            )
            ledger.finish_attempt(
                args.task_id,
                attempt["attempt_no"],
                "started",
                run_id=sent.get("runId"),
                thread_id=bound_tid,
            )
            env = build_envelope(
                sender=task["parent_role"],
                target=task["owner_role"],
                sender_level=max(0, int(task["depth"]) - 1),
                target_level=int(task["depth"]),
                kind="TASK",
                task_id=args.task_id,
                body=c.goal,
                strict_adjacent=(int(task["depth"]) - max(0, int(task["depth"]) - 1) == 1),
            )
            updated = ledger.record_envelope(env)
            print(json.dumps({"task": updated, "assigned": {"threadId": bound_tid, **sent}}, indent=2))
            return 0

        if not opt_ins.get("create_threads"):
            raise ValueError(
                "creating worker threads is disabled in first-mate.json (opt_ins.create_threads=false); "
                "enable it with `first-mate init --apply --create-threads`"
            )
        project_id = args.project_id or cfg.get("project_id")
        if not project_id:
            if cfg.get("project_root"):
                proj = t3.ensure_project(str(cfg["project_root"]), title=Path(str(cfg["project_root"])).name)
                project_id = proj.get("projectId")
        if not project_id:
            raise ValueError(
                "--project-id is required when launching a new Crew Mate thread (or set project_root via `first-mate init --apply`)"
            )
        selection = _pick_default_selection(t3, args.model or cfg.get("default_model"))
        runtime_mode = args.runtime_mode or cfg.get("runtime_mode") or DEFAULT_RUNTIME_MODE
        branch = args.branch or task.get("branch")
        ws: dict[str, Any]
        if task.get("worktree_path"):
            ws = {"type": "existing_worktree", "worktreePath": task["worktree_path"]}
        elif branch:
            ws = {"type": "worktree", "branch": branch, "baseRef": args.base_ref, "startFromOrigin": False}
        else:
            ws = {"type": "root"}
        placeholder = _format_task_message(task, c, attempt_request_id="pending")
        attempt, payload = ledger.prepare_worker_launch(
            args.task_id,
            project_id=project_id,
            model_selection=selection,
            message=placeholder,
            workspace_strategy=ws,
            runtime_mode=runtime_mode,
        )
        payload["message"] = _format_task_message(task, c, attempt_request_id=attempt["request_id"])
        launched = t3.launch_thread(payload)
        ledger.bind_thread(
            args.task_id,
            thread_id=launched["threadId"],
            run_id=launched.get("runId"),
            worktree_path=task.get("worktree_path") or launched.get("worktreePath"),
            branch=branch or launched.get("branch"),
            provider_instance=selection["instanceId"],
            model=selection["model"],
        )
        ledger.finish_attempt(
            args.task_id,
            attempt["attempt_no"],
            "started",
            run_id=launched.get("runId"),
            thread_id=launched["threadId"],
        )
        env = build_envelope(
            sender=task["parent_role"],
            target=task["owner_role"],
            sender_level=max(0, int(task["depth"]) - 1),
            target_level=int(task["depth"]),
            kind="TASK",
            task_id=args.task_id,
            body=c.goal,
            strict_adjacent=(int(task["depth"]) - max(0, int(task["depth"]) - 1) == 1),
        )
        updated = ledger.record_envelope(env)
        print(json.dumps({"task": updated, "launch": launched}, indent=2))
        return 0

    if sub in ("ack", "update", "ask", "blocked", "done", "fail"):
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        kind = "FAILED" if sub == "fail" else sub.upper()
        if sub == "ask":
            res = climb_question(
                ledger,
                task_id=args.task_id,
                question=args.body,
                request_id=args.request_id,
                escalate_to_hub=bool(args.escalate_to_hub),
            )
            print(json.dumps(res, indent=2))
            return 0
        body_text = args.body
        if sub == "done" and getattr(args, "evidence", None):
            ev_lines = [f"Evidence: {e.strip()}" for e in args.evidence if str(e).strip()]
            if ev_lines:
                body_text = f"{body_text.rstrip()}\n" + "\n".join(ev_lines)
        env = build_envelope(
            sender=args.sender or task["owner_role"],
            target=args.target or task["parent_role"],
            sender_level=int(task["depth"]),
            target_level=max(0, int(task["depth"]) - 1),
            kind=kind,
            task_id=args.task_id,
            body=body_text,
            revision=args.revision,
            strict_adjacent=(int(task["depth"]) - max(0, int(task["depth"]) - 1) == 1),
        )
        updated = ledger.record_envelope(env)
        if sub == "done":
            report_rev = (updated.get("evidence") or {}).get("report_revision") or env.client_request_id
            parent_role = task["parent_role"]
            wake_msg = (
                f"[{task['owner_role']}] DONE: [id={args.task_id}] {body_text}\n"
                f"Verify: first-mate task verify {args.task_id} --verifier {parent_role} "
                f'--revision {report_rev} --passed --detail "<what you checked>"'
            )
            ledger.enqueue_wake(
                target_role=parent_role,
                incident_key=f"report-ready:{args.task_id}:{report_rev}",
                kind="report_ready",
                payload={
                    "task_id": args.task_id,
                    "owner": task["owner_role"],
                    "report_revision": report_rev,
                    "message": wake_msg,
                },
                task_id=args.task_id,
            )
        elif sub in ("blocked", "fail"):
            parent_role = task["parent_role"]
            ledger.enqueue_wake(
                target_role=parent_role,
                incident_key=f"blocked-report:{args.task_id}:{env.client_request_id}",
                kind="task_blocked",
                payload={
                    "task_id": args.task_id,
                    "owner": task["owner_role"],
                    "message": env.message,
                },
                task_id=args.task_id,
            )
        print(json.dumps(updated, indent=2))
        return 0

    if sub == "answer":
        if off_switch_path().exists():
            raise ValueError(
                f"off switch is active ({off_switch_path()}); remove it before routing answers"
            )
        t3 = client or McpT3Client()
        ids, _, _ = _safe_load_hierarchy()
        res = route_answer(
            ledger,
            t3,
            task_id=args.task_id,
            answer=args.body,
            request_id=args.request_id,
            role_threads=ids,
        )
        print(json.dumps(res, indent=2))
        return 0

    if sub == "verify":
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        if not (args.passed or args.failed or args.run_checks):
            raise ValueError("pass --passed, --failed, or --run-checks")
        detail = args.detail or ""
        if args.run_checks:
            cwd = Path(task["worktree_path"]) if task.get("worktree_path") else None
            exec_ok, has_manual, exec_count, check_summary = _run_done_when_checks(task["contract"], cwd)
            detail = f"{detail}; {check_summary}".strip("; ") if detail else check_summary
            if args.failed:
                passed = False
            elif has_manual or exec_count == 0:
                if not args.passed:
                    raise ValueError(
                        "contract includes manual done_when checks; pass --passed or --failed explicitly"
                    )
                passed = bool(exec_ok)
            else:
                passed = bool(exec_ok)
        else:
            passed = bool(args.passed) and not bool(args.failed)
        updated = ledger.verify_task(
            args.task_id,
            verifier_role=args.verifier,
            checks_passed=bool(passed),
            detail=detail,
            report_revision=args.revision,
            evidence_ref=args.ref,
        )
        print(json.dumps(updated, indent=2))
        return 0 if updated["state"] == "verified" else 1

    if sub == "deliver":
        updated = ledger.deliver_task(args.task_id, summary=args.summary)
        print(json.dumps(updated, indent=2))
        return 0

    if sub == "list":
        tasks = ledger.list_tasks(
            owner_role=args.owner,
            state=args.state,
            include_terminal=not args.open_only,
        )
        print(json.dumps(tasks, indent=2))
        return 0

    if sub == "show":
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        out = {
            "task": task,
            "attempts": ledger.list_attempts(args.task_id),
            "envelopes": ledger.list_envelopes(args.task_id),
        }
        print(json.dumps(out, indent=2))
        return 0

    raise ValueError(f"unknown task subcommand {sub!r}")


def cmd_watch(args: argparse.Namespace, client: T3Client | None = None) -> int:
    if off_switch_path().exists():
        out = {"status": "disabled", "off_switch": str(off_switch_path())}
        print(json.dumps(out, indent=2))
        return 0
    cfg = load_first_mate_config()
    opt_ins = cfg.get("opt_ins") or {}
    wcfg = cfg.get("watcher") or {}
    ids, _, _ = _safe_load_hierarchy()
    report_only = True if args.report_only else not (args.apply or opt_ins.get("watcher_enabled"))
    opts = WatchOptions(
        report_only=report_only,
        auto_continue=bool(opt_ins.get("auto_continue", False)) or bool(args.auto_continue),
        auto_plan_switch=bool(opt_ins.get("auto_plan_switch", False)) or bool(args.auto_plan_switch),
        auto_replace=bool(opt_ins.get("auto_replace", False)) or bool(args.auto_replace),
        ack_timeout_secs=float(wcfg.get("ack_timeout_secs", 300)),
        stuck_after_secs=float(wcfg.get("stuck_after_secs", 1800)),
        review_reminder_secs=float(wcfg.get("review_reminder_secs", 1800)),
        pause_file=wcfg.get("pause_file"),
        deliver_wakes=(not report_only) and (not args.no_deliver),
    )
    ledger = TaskLedger(default_ledger_root())
    t3 = client or McpT3Client()
    res = watch_cycle(ledger, t3, ids, opts=opts)
    print(json.dumps(res, indent=2))
    return 0


def cmd_recover(args: argparse.Namespace, client: T3Client | None = None) -> int:
    if args.apply and off_switch_path().exists():
        print(json.dumps({"status": "disabled", "off_switch": str(off_switch_path())}, indent=2))
        return 0
    cfg = load_first_mate_config(strict=True)
    opt_ins = cfg.get("opt_ins") or {}
    opts = RecoveryOptions(
        auto_continue=bool(opt_ins.get("auto_continue", False)) or bool(args.auto_continue),
        auto_plan_switch=bool(opt_ins.get("auto_plan_switch", False)) or bool(args.auto_plan_switch),
        auto_replace=bool(opt_ins.get("auto_replace", False)) or bool(args.auto_replace),
    )
    ledger = TaskLedger(default_ledger_root())
    t3 = client or McpT3Client()
    res = recover_task(ledger, t3, args.task_id, opts=opts, apply=bool(args.apply))
    print(json.dumps(res, indent=2))
    return 0


def cmd_wake(args: argparse.Namespace) -> int:
    ledger = TaskLedger(default_ledger_root())
    if args.wake_cmd == "list":
        print(json.dumps(ledger.pending_wakes(target_role=args.role), indent=2))
        return 0
    if args.wake_cmd == "ack":
        print(json.dumps(ledger.ack_wake(args.wake_id), indent=2))
        return 0
    raise ValueError(f"unknown wake subcommand {args.wake_cmd!r}")


def cmd_schedule(args: argparse.Namespace) -> int:
    sub = args.schedule_cmd
    if sub == "status":
        st = scheduler.schedule_status(backend=args.backend)
        if args.json:
            print(json.dumps(st, indent=2))
        else:
            state = "loaded" if st["loaded"] else ("installed" if st["installed"] else "not installed")
            print(f"Watcher schedule ({st['backend']}): {state} [{st['path']}]")
        return 0
    if sub == "remove":
        res = scheduler.remove_schedule(backend=args.backend)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            msg = "Removed" if res["removed"] else "No managed schedule found"
            print(f"{msg} ({res['backend']}: {res['path']}).")
        return 0
    if sub == "install":
        if args.apply and off_switch_path().exists():
            raise ValueError(
                f"off switch is active ({off_switch_path()}); remove it before installing a repeating schedule"
            )
        res = scheduler.install_schedule(
            interval_secs=args.interval,
            backend=args.backend,
            apply=bool(args.apply),
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res["mode"] == "dry-run":
                print(f"Watcher schedule preview ({res['backend']}, pass --apply to install):")
                print(f"  Path:     {res['path']}")
                print(f"  Command:  {res['command']}")
                print(f"  Interval: every {res['interval_secs']}s")
                print("  Remove:   first-mate schedule remove")
            else:
                print(f"Installed {res['backend']} watcher schedule at {res['path']} (every {res['interval_secs']}s, loaded={res['loaded']}).")
        return 0
    raise ValueError(f"unknown schedule subcommand {sub!r}")


def cmd_incidents(args: argparse.Namespace) -> int:
    ledger = TaskLedger(default_ledger_root())
    rows = ledger.list_incidents(include_cleared=not args.open_only, limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No incidents recorded.")
        return 0
    for inc in rows:
        status = "CLEARED" if inc.get("cleared_at") is not None else "OPEN"
        print(f"[{status}] {inc['incident_key']}: {inc['detail']}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """Zero-config offline demo on FakeT3Client showing hierarchy, recovery, and verification."""
    with tempfile.TemporaryDirectory(prefix="first-mate-demo-") as tmp:
        ledger = TaskLedger(Path(tmp))
        t3 = FakeT3Client()
        proj = t3.ensure_project("/tmp/demo-app", title="demo-app")
        hub = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})
        sm = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})
        roles = {"hub": hub["threadId"], "backend": sm["threadId"]}

        steps: list[dict[str, Any]] = []
        # 1. Contract gate refuses missing done_when
        try:
            validate_contract({"goal": "Deploy", "effects": "local", "delivery": "pr"})
        except ContractError as exc:
            steps.append({"step": "contract_gate", "result": f"refused: {exc}"})

        # 2. Launch contracted worker -> quota error -> automatic plan switch
        c = {
            "goal": "Fix API pagination",
            "done_when": [{"kind": "command", "value": "pytest tests/test_api.py"}],
            "allowed_scope": ["src/api.py", "tests/test_api.py"],
            "effects": "local",
            "delivery": "pr",
            "retry_limit": 2,
        }
        ledger.create_task(
            task_id="demo-1",
            owner_role="crew-demo-1",
            parent_role="backend",
            level="crew-mate",
            contract=c,
        )
        worker = t3.launch_thread(
            {
                "projectId": proj["projectId"],
                "title": "crew-demo-1",
                "modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol"},
                "workspaceStrategy": {"type": "worktree", "branch": "fm/demo-1"},
                "message": "Fix API pagination",
            }
        )
        ledger.bind_thread(
            "demo-1",
            thread_id=worker["threadId"],
            run_id=worker["runId"],
            worktree_path=worker["worktreePath"],
            branch=worker["branch"],
            provider_instance="codex",
            model="gpt-6.2-sol",
        )
        ledger.record_envelope(
            build_envelope(
                sender="backend", target="crew-demo-1", sender_level=1, target_level=2,
                kind="TASK", task_id="demo-1", body="Fix API pagination",
            )
        )
        ledger.record_envelope(
            build_envelope(
                sender="crew-demo-1", target="backend", sender_level=2, target_level=1,
                kind="ACK", task_id="demo-1", body="On it",
            )
        )
        t3.simulate_run_result(worker["threadId"], "failed", error="429 quota exceeded")
        w = watch_cycle(
            ledger, t3, roles,
            opts=WatchOptions(report_only=False, auto_continue=True, auto_plan_switch=True),
        )
        steps.append(
            {
                "step": "quota_failover",
                "action": w["actions"][0]["action"],
                "new_model": w["actions"][0]["model_selection"],
                "worktree_preserved": ledger.get_task("demo-1")["worktree_path"],
            }
        )

        # 3. Worker reports DONE -> parent verifies -> delivered
        t3.simulate_run_result(worker["threadId"], "completed")
        done_demo = build_envelope(
            sender="crew-demo-1", target="backend", sender_level=2, target_level=1,
            kind="DONE", task_id="demo-1", body="Fixed pagination.\nEvidence: pytest 14 passed",
        )
        ledger.record_envelope(done_demo)
        ledger.verify_task(
            "demo-1",
            verifier_role="backend",
            checks_passed=True,
            detail="pytest green",
            report_revision=done_demo.client_request_id,
        )
        delivered = ledger.deliver_task("demo-1", summary="Pagination fixed and verified.")
        steps.append({"step": "verify_and_deliver", "final_state": delivered["state"]})

        if args.json:
            print(json.dumps({"ok": True, "mode": "fake-t3-demo", "steps": steps}, indent=2))
        else:
            print("First Mate offline demo (FakeT3Client, zero tokens spent):")
            print(f"  1. Contract gate:  {steps[0]['result']}")
            print(
                f"  2. Quota recovery: {steps[1]['action']} -> "
                f"{steps[1]['new_model']['instanceId']}/{steps[1]['new_model']['model']} "
                f"(worktree preserved: {steps[1]['worktree_preserved']})"
            )
            print(f"  3. Verification:   reported -> verified -> {steps[2]['final_state']}")
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="first-mate",
        description="First Mate hierarchy, contract ledger, watcher, and recovery for T3 Code.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Check requirements, opt-ins, config, threads, and role files (dry-run by default).")
    p_init.add_argument("--apply", action="store_true", help="Write files and apply opted-in actions.")
    p_init.add_argument("--undo", action="store_true", help="Remove config and installed role files.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing role files.")
    p_init.add_argument("--interactive", action="store_true", help="Prompt interactively for opt-ins.")
    p_init.add_argument("--project", help="Workspace root directory for T3 project adoption/creation.")
    p_init.add_argument("--second-mates", help="Comma-separated Second Mate role names (e.g. backend,ops).")
    p_init.add_argument("--group-name", default="hub", help="T3 thread group name.")
    p_init.add_argument("--model", help="Explicit provider:model for new threads (e.g. codex:gpt-6.2-sol).")
    p_init.add_argument(
        "--runtime-mode",
        choices=RUNTIME_MODES,
        default=None,
        help="T3 runtimeMode for created threads (default: approval-required; full-access is opt-in).",
    )
    p_init.add_argument("--login", action="store_true", help="Run t3-mcp login before creating threads.")
    p_init.add_argument("--create-threads", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-watcher", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-auto-continue", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-auto-plan-switch", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-auto-replace", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-hooks", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--install-schedule", action="store_true", help="Install repeating watcher schedule (launchd/systemd/cron).")
    p_init.add_argument("--schedule-interval", type=int, default=60)
    p_init.add_argument("--schedule-backend", choices=scheduler.VALID_BACKENDS, default="auto")
    p_init.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check requirements, T3 MCP gate, ledger, and fixes.")
    p_doc.add_argument("--offline", action="store_true", help="Skip live T3 server probes.")
    p_doc.add_argument("--json", action="store_true")

    p_start = sub.add_parser("start", help="Session-start digest for a fresh or restarted Mate thread.")
    p_start.add_argument("--role", default="hub", help="Role name (hub or a Second Mate).")
    p_start.add_argument("--offline", action="store_true")
    p_start.add_argument("--json", action="store_true")

    p_stat = sub.add_parser("status", help="One-screen fleet summary.")
    p_stat.add_argument("--offline", action="store_true")
    p_stat.add_argument("--json", action="store_true")

    p_task = sub.add_parser("task", help="Manage contracted tasks, envelopes, verification, and delivery.")
    tsub = p_task.add_subparsers(dest="task_cmd", required=True)

    tc = tsub.add_parser("create")
    tc.add_argument("task_id")
    tc.add_argument("--owner", required=True)
    tc.add_argument("--parent", default="hub")
    tc.add_argument("--level", choices=("first-mate", "second-mate", "crew-mate"), default="crew-mate")
    tc.add_argument("--parent-task")
    tc.add_argument("--contract-file")
    tc.add_argument("--goal")
    tc.add_argument("--done-when", action="append")
    tc.add_argument("--done-cmd", action="append")
    tc.add_argument("--scope", action="append")
    tc.add_argument("--effects", choices=("none", "local", "external"), default="local")
    tc.add_argument("--delivery", choices=("report", "branch", "pr"), default="pr")
    tc.add_argument("--retry-limit", type=int, default=2)
    tc.add_argument("--approval-quote")
    tc.add_argument("--approval-scope")
    tc.add_argument("--approval-source")
    tc.add_argument("--worktree")
    tc.add_argument("--branch")

    tl = tsub.add_parser("launch")
    tl.add_argument("task_id")
    tl.add_argument("--project-id", help="Required when launching a new Crew Mate thread.")
    tl.add_argument("--model")
    tl.add_argument("--runtime-mode", choices=RUNTIME_MODES, default=None)
    tl.add_argument("--branch")
    tl.add_argument("--base-ref", default="HEAD")

    for verb in ("ack", "update", "ask", "blocked", "done", "fail"):
        tv = tsub.add_parser(verb)
        tv.add_argument("task_id")
        tv.add_argument("--body", required=True)
        tv.add_argument("--sender")
        tv.add_argument("--target")
        tv.add_argument("--revision")
        if verb == "ask":
            tv.add_argument("--request-id")
            tv.add_argument("--escalate-to-hub", action="store_true")
        if verb == "done":
            tv.add_argument(
                "--evidence",
                action="append",
                help="Appends an 'Evidence: <proof>' line to the DONE body.",
            )

    ta = tsub.add_parser("answer")
    ta.add_argument("task_id")
    ta.add_argument("--body", required=True)
    ta.add_argument("--request-id")

    tvf = tsub.add_parser("verify")
    tvf.add_argument("task_id")
    tvf.add_argument("--verifier", required=True)
    grp = tvf.add_mutually_exclusive_group()
    grp.add_argument("--passed", action="store_true")
    grp.add_argument("--failed", action="store_true")
    tvf.add_argument("--run-checks", action="store_true")
    tvf.add_argument("--detail", default="")
    tvf.add_argument("--revision", required=True)
    tvf.add_argument("--ref")

    td = tsub.add_parser("deliver")
    td.add_argument("task_id")
    td.add_argument("--summary", required=True)

    tls = tsub.add_parser("list")
    tls.add_argument("--owner")
    tls.add_argument("--state")
    tls.add_argument("--open-only", action="store_true")

    tsh = tsub.add_parser("show")
    tsh.add_argument("task_id")

    p_watch = sub.add_parser("watch", help="Run one deterministic zero-token supervision cycle.")
    p_watch.add_argument("--report-only", action="store_true")
    p_watch.add_argument("--apply", action="store_true")
    p_watch.add_argument("--auto-continue", action="store_true")
    p_watch.add_argument("--auto-plan-switch", action="store_true")
    p_watch.add_argument("--auto-replace", action="store_true")
    p_watch.add_argument("--no-deliver", action="store_true")

    p_rec = sub.add_parser("recover", help="Inspect or run the recovery ladder for one task.")
    p_rec.add_argument("task_id")
    p_rec.add_argument("--apply", action="store_true")
    p_rec.add_argument("--auto-continue", action="store_true")
    p_rec.add_argument("--auto-plan-switch", action="store_true")
    p_rec.add_argument("--auto-replace", action="store_true")

    p_wake = sub.add_parser("wake", help="List or acknowledge queued wakes.")
    wsub = p_wake.add_subparsers(dest="wake_cmd", required=True)
    wl = wsub.add_parser("list")
    wl.add_argument("--role")
    wa = wsub.add_parser("ack")
    wa.add_argument("wake_id")

    p_sched = sub.add_parser("schedule", help="Install, inspect, or remove the repeating watcher schedule (launchd/systemd/cron).")
    ssub = p_sched.add_subparsers(dest="schedule_cmd", required=True)
    si = ssub.add_parser("install")
    si.add_argument("--interval", type=int, default=60)
    si.add_argument("--backend", choices=scheduler.VALID_BACKENDS, default="auto")
    si.add_argument("--apply", action="store_true")
    si.add_argument("--json", action="store_true")
    sst = ssub.add_parser("status")
    sst.add_argument("--backend", choices=scheduler.VALID_BACKENDS, default="auto")
    sst.add_argument("--json", action="store_true")
    srm = ssub.add_parser("remove")
    srm.add_argument("--backend", choices=scheduler.VALID_BACKENDS, default="auto")
    srm.add_argument("--json", action="store_true")

    p_inc = sub.add_parser("incidents", help="Inspect open and cleared watcher incidents.")
    p_inc.add_argument("--open-only", action="store_true")
    p_inc.add_argument("--limit", type=int, default=50)
    p_inc.add_argument("--json", action="store_true")

    p_demo = sub.add_parser("demo", help="Run an offline demo against FakeT3Client (zero tokens).")
    p_demo.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None, *, client: T3Client | None = None) -> int:
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            return cmd_init(args, client=client)
        if args.cmd == "doctor":
            return cmd_doctor(args, client=client)
        if args.cmd == "start":
            return cmd_start(args, client=client)
        if args.cmd == "status":
            return cmd_status(args, client=client)
        if args.cmd == "task":
            return cmd_task(args, client=client)
        if args.cmd == "watch":
            return cmd_watch(args, client=client)
        if args.cmd == "recover":
            return cmd_recover(args, client=client)
        if args.cmd == "wake":
            return cmd_wake(args)
        if args.cmd == "schedule":
            return cmd_schedule(args)
        if args.cmd == "incidents":
            return cmd_incidents(args)
        if args.cmd == "demo":
            return cmd_demo(args)
        return 2
    except (ContractError, LedgerError, ProtocolError, T3Error, ValueError, OSError) as exc:
        print(f"first-mate: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
