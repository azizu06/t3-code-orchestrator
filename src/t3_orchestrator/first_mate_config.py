"""Paths, config loading and toolchain lookups shared by the `first-mate` commands."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from t3_orchestrator import ownership
from t3_orchestrator.config import REPO_ROOT, config_dir, hierarchy_path, load_hierarchy
from t3_orchestrator.t3_client import T3Client, T3Error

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
