"""`first-mate init`: plan, apply and undo local setup."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any
import uuid

from t3_orchestrator import scheduler
from t3_orchestrator.config import config_dir, hierarchy_path
from t3_orchestrator.first_mate_config import (
    DEFAULT_RUNTIME_MODE,
    ROLE_FILES,
    ROLE_NAME_RE,
    ROLES_SOURCE_DIR,
    RUNTIME_MODES,
    _default_first_mate_config,
    _find_t3_bin,
    _is_thread_live,
    _load_hierarchy_strict,
    _node_version,
    _write_json,
    first_mate_config_path,
    installed_roles_dir,
    load_first_mate_config,
    off_switch_path,
)
from t3_orchestrator.first_mate_doctor import _hook_registration_status
from t3_orchestrator.ledger import TaskLedger, default_ledger_root
from t3_orchestrator.t3_client import McpT3Client, T3Client, T3Error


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

    roles_dst.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ROLE_FILES:
        src = ROLES_SOURCE_DIR / name
        dst = roles_dst / name
        if src.is_file() and (args.force or not dst.exists()):
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(dst, 0o600)
            plan["roles_installed"].append(str(dst))

    TaskLedger(default_ledger_root())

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
