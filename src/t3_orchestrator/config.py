"""Shared path resolution, hierarchy config, and pause helpers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
JS_DIR = REPO_ROOT / "js"


def config_dir() -> Path:
    override = os.environ.get("T3_ORCHESTRATOR_CONFIG_DIR")
    return Path(override).expanduser() if override else Path.home() / ".config/t3-orchestrator"


def state_dir() -> Path:
    override = os.environ.get("T3_ORCHESTRATOR_STATE_DIR")
    return Path(override).expanduser() if override else Path.home() / ".local/state/t3-orchestrator"


def t3_home() -> Path:
    override = os.environ.get("T3CODE_HOME")
    return Path(override).expanduser() if override else Path.home() / ".t3"


def t3_db_path() -> Path:
    return t3_home() / "userdata/statev2.sqlite"


def local_bin_dir() -> Path:
    override = os.environ.get("T3_ORCHESTRATOR_BIN_DIR")
    return Path(override).expanduser() if override else Path.home() / ".local/bin"


def atomic_write_json(path: Path, data: Any, *, indent: int | None = None, sort_keys: bool = False) -> None:
    """Replace `path` with JSON, mode 0600, or leave the old file intact on failure."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        try:
            json.dump(data, handle, indent=indent, sort_keys=sort_keys)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(handle.name, path)
        finally:
            Path(handle.name).unlink(missing_ok=True)


def runs_dir() -> Path:
    override = os.environ.get("T3_ORCHESTRATOR_RUNS_DIR")
    return Path(override).expanduser() if override else state_dir() / "runs"


def inbox_dir() -> Path:
    override = os.environ.get("T3_ORCHESTRATOR_INBOX_DIR") or os.environ.get("T3_HUB_DELIVER_INBOX")
    return Path(override).expanduser() if override else state_dir() / "inbox"


def hierarchy_path() -> Path:
    override = os.environ.get("T3_ORCHESTRATOR_HIERARCHY")
    return Path(override).expanduser() if override else config_dir() / "hierarchy.json"


ROLE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
THREAD_ID_RE = re.compile(r"^mcp:(?:launch:)?[a-f0-9-]+$")


def load_hierarchy(path: Path | None = None) -> tuple[dict[str, str], str, tuple[str, ...]]:
    """Return (role_to_thread_id, group_id, managed_failover_roles)."""
    source = path or hierarchy_path()
    raw = source.read_text(encoding="utf-8")
    if source.suffix == ".md":
        return parse_hierarchy_markdown(raw)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("hierarchy config must be a JSON object")
    hub_name = data.get("hub", "hub")
    roles = data.get("roles")
    group = data.get("group")
    if (
        hub_name != "hub"
        or not isinstance(roles, dict)
        or "hub" not in roles
        or not isinstance(group, dict)
        or not isinstance(group.get("id"), str)
        or not group["id"].strip()
    ):
        raise ValueError("invalid hierarchy")
    ids: dict[str, str] = {}
    for name, ident in roles.items():
        if (
            not isinstance(name, str)
            or not ROLE_RE.fullmatch(name)
            or not isinstance(ident, str)
            or not THREAD_ID_RE.fullmatch(ident)
        ):
            raise ValueError("invalid hierarchy role or thread id")
        ids[name] = ident
    if len(set(ids.values())) != len(ids):
        raise ValueError("duplicate thread id in hierarchy")
    managed_raw = data.get("managed_failover_roles")
    if managed_raw is None:
        managed = ()
    else:
        if not isinstance(managed_raw, list):
            raise ValueError("invalid managed_failover_roles")
        managed_list = []
        for item in managed_raw:
            if not isinstance(item, str) or item not in ids or item in managed_list:
                raise ValueError("invalid managed_failover_roles entry")
            managed_list.append(item)
        if managed_list and "hub" not in managed_list:
            raise ValueError("managed_failover_roles must include hub")
        managed = tuple(managed_list)
    return ids, group["id"], managed


def parse_hierarchy_markdown(text: str) -> tuple[dict[str, str], str, tuple[str, ...]]:
    """Parse a markdown hierarchy table into (ids, group_id, managed_roles)."""
    pairs = re.findall(
        r"(?m)^\| (First|Second) Mate \| `([a-z0-9-]+)` \| `(mcp:(?:launch:)?[a-f0-9-]+)` \|",
        text,
    )
    ids = {name: ident for _, name, ident in pairs}
    group = re.search(r"(?m)^- Group: `(\{.*\})`", text)
    if (
        not group
        or "hub" not in ids
        or len(pairs) != len(ids)
        or len(set(ids.values())) != len(ids)
        or any((role == "First") != (name == "hub") for role, name, _ in pairs)
    ):
        raise ValueError("invalid hierarchy")
    group_id = json.loads(group[1])["id"]
    if not isinstance(group_id, str) or not group_id:
        raise ValueError("invalid hierarchy")
    return ids, group_id, tuple(ids.keys())


def is_paused(pause_file: Path | str | None) -> bool:
    """Return True when a configured markdown pause file's latest heading is Paused."""
    if not pause_file:
        return False
    path = Path(pause_file).expanduser()
    if not path.is_file():
        return False
    marks = [
        heading
        for heading in re.findall(r"(?im)^#{1,6}\s+([^\n]+)", path.read_text(encoding="utf-8"))
        if re.match(r"(resumed|(?:routines?\s+)?paused)\b", heading, re.I)
    ]
    return bool(marks) and not re.match(r"resumed\b", marks[-1], re.I)
