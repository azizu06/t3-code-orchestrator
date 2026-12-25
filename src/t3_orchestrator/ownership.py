"""Single-owner plan-switch arbitration and per-thread locks between `first-mate` and `plan-failover`."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
from typing import Iterator

from t3_orchestrator.config import config_dir, load_hierarchy, state_dir

VALID_OWNERS = ("auto", "first-mate", "plan-failover")


def _first_mate_cfg_raw() -> dict:
    path = config_dir() / "first-mate.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _failover_cfg_dir() -> Path:
    override = os.environ.get("PLAN_FAILOVER_CONFIG_DIR")
    return Path(override).expanduser() if override else config_dir() / "plan-failover"


def plan_failover_active_for_role(role: str) -> bool:
    """Return True when legacy `plan-failover` is actively enabled for `role`."""
    fdir = _failover_cfg_dir()
    if (fdir / "disabled").exists():
        return False
    flag = fdir / ("enable-hub" if role == "hub" else "enable-mates")
    if not flag.is_file():
        return False
    try:
        _, _, managed = load_hierarchy()
    except (OSError, ValueError):
        return False
    return role in managed


def first_mate_switch_active() -> bool:
    """Return True when `first-mate` watcher + auto_plan_switch are opted in and not disabled."""
    if (config_dir() / "disabled").exists():
        return False
    cfg = _first_mate_cfg_raw()
    opt_ins = cfg.get("opt_ins") or {}
    return bool(opt_ins.get("auto_plan_switch") is True)


def thread_switch_owner(thread_id: str | None = None, *, role: str | None = None) -> str:
    """Return the sole plan-switch owner for a thread: 'first-mate', 'plan-failover', or 'none'.

    Guarantees at most one controller owns switching for any given thread:
    - Crew Mate / non-managed threads are never managed by `plan-failover` -> 'first-mate' when enabled.
    - For threads in `hierarchy.json` `managed_failover_roles`:
      * `plan_switch_owner == 'first-mate'` in `first-mate.json` (with `auto_plan_switch=true`) gives sole ownership to `first-mate`; `plan-failover` yields.
      * Otherwise, if `plan-failover` is actively enabled for that role, `plan-failover` has sole ownership; `first-mate watch` yields.
      * Otherwise, if `first-mate` `auto_plan_switch` is on, `first-mate` owns it.
    """
    resolved_role = role
    managed_roles: tuple[str, ...] = ()
    try:
        ids, _, managed_roles = load_hierarchy()
        if resolved_role is None and thread_id:
            for r, tid in ids.items():
                if tid == thread_id:
                    resolved_role = r
                    break
    except (OSError, ValueError):
        ids = {}

    cfg = _first_mate_cfg_raw()
    pref = str(cfg.get("plan_switch_owner") or "auto")
    if pref not in VALID_OWNERS:
        pref = "auto"

    fm_on = first_mate_switch_active()
    pf_on = bool(resolved_role and resolved_role in managed_roles and plan_failover_active_for_role(resolved_role))

    if resolved_role and resolved_role in managed_roles:
        if pref == "first-mate" and fm_on:
            return "first-mate"
        if pref == "plan-failover" and pf_on:
            return "plan-failover"
        if pf_on:
            return "plan-failover"
        if fm_on:
            return "first-mate"
        return "none"

    # Non-managed role (e.g. Crew Mate task thread) is never owned by plan-failover
    return "first-mate" if fm_on else "none"


@contextmanager
def thread_switch_lock(thread_id: str) -> Iterator[bool]:
    """Acquire a non-blocking per-thread advisory lock shared by `first-mate` and `plan-failover`."""
    lock_dir = state_dir() / "locks"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()[:24]
    lock_path = lock_dir / f"switch-{key}.lock"
    handle = lock_path.open("a", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()
