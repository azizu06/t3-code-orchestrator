"""Shared worker identifiers and external worker receipt scanning."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}
UUID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
TASK = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}$")
HISTORY_SECONDS = 24 * 60 * 60
QUOTA_NAMES = {
    "claude": "Claude",
    "codex": "Codex",
    "grok": "Grok",
    "agy": "Antigravity",
    "devin": "Devin",
}


def number(value):
    return value if type(value) is int and value >= 0 else None


def record(line):
    try:
        item = json.loads(line)
        return item if isinstance(item, dict) else {}
    except (ValueError, UnicodeError):
        return {}


def in_history(row, now):
    if row["status"] in ("starting", "running"):
        return True
    finished = row.get("ended_at")
    return now - (finished if finished is not None else row["started_at"]) <= HISTORY_SECONDS


def external_agents(root: Path, now: float):
    """Scan local external worker metadata receipts without reading prompts or outputs."""
    rows = []
    if not root.is_dir():
        return rows
    for path in root.glob("*/meta.json"):
        try:
            if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 65536:
                continue
            meta = record(path.read_bytes())
            parent, ident, name, provider = (
                meta.get(key) for key in ("parent_thread_id", "id", "name", "provider")
            )
            if (
                not all(isinstance(v, str) for v in (parent, ident, name, provider))
                or not UUID.fullmatch(parent)
                or not TASK.fullmatch(ident)
                or not TASK.fullmatch(name)
                or provider not in QUOTA_NAMES
            ):
                continue
            start, end = meta.get("started_at"), meta.get("ended_at")
            if type(start) not in (int, float) or not 0 <= start <= now + 60:
                continue
            if type(end) not in (int, float):
                end = None
            status = meta.get("status")
            if status not in ("starting", "running", "completed", "interrupted", "blocked"):
                continue
            if status in ("starting", "running"):
                pid = number(meta.get("pid"))
                if not pid:
                    status = "interrupted"
                else:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        status = "interrupted"
                    except PermissionError:
                        pass
            if not in_history(dict(status=status, started_at=start, ended_at=end), now):
                continue
            model = meta.get("model")
            cost = meta.get("estimated_usd")
            rows.append(
                dict(
                    id=ident,
                    task=name,
                    parent_thread_id=parent,
                    provider=provider,
                    model=(
                        model
                        if isinstance(model, str) and TASK.fullmatch(model.replace(".", "_"))
                        else None
                    ),
                    effort=meta.get("effort") if meta.get("effort") in EFFORTS else None,
                    verified=(
                        status == "completed"
                        and meta.get("verified") is True
                        and meta.get("exit_code") == 0
                    ),
                    status=status,
                    started_at=start,
                    ended_at=end,
                    active_started_at=start if status in ("running", "starting") else None,
                    duration_ms=(
                        round(max(0, end - start) * 1000)
                        if end is not None
                        else (0 if status in ("running", "starting") else None)
                    ),
                    context_tokens=number(meta.get("context_tokens")),
                    context_window=number(meta.get("context_window")),
                    tokens=number(meta.get("tokens")),
                    input_tokens=number(meta.get("input_tokens")),
                    cached_tokens=number(meta.get("cached_tokens")),
                    output_tokens=number(meta.get("output_tokens")),
                    credits=None,
                    estimated_usd=(
                        cost if type(cost) in (int, float) and 0 <= cost < 100000 else None
                    ),
                )
            )
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return rows
