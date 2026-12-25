"""Read-only view of T3 role and Crew Mate threads that never went through the task ledger."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import time

from t3_orchestrator import mate_status, plan_failover, route
from t3_orchestrator.config import load_hierarchy, runs_dir, t3_db_path
from t3_orchestrator.workers import external_agents

RUNNING = {"starting", "preparing", "running", "queued", "waiting"}
FAILED_HISTORY_SECONDS = 24 * 60 * 60
LOW_MEMORY_PERCENT = 15


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def thread_row(db, thread, cutoff):
    """Describe one live thread as running, waiting or failed; return None when nothing is due."""
    found = db.execute(
        """
        SELECT title, provider_instance_id, json_extract(payload_json,'$.modelSelection.model')
        FROM orchestration_v2_projection_threads
        WHERE thread_id=? AND archived_at IS NULL AND deleted_at IS NULL
          AND json_extract(payload_json,'$.settledAt') IS NULL
    """,
        (thread,),
    ).fetchone()
    run = db.execute(
        """
        SELECT run_id, status, provider_instance_id, json_extract(payload_json,'$.modelSelection.model'),
               coalesce(completed_at, requested_at)
        FROM orchestration_v2_projection_runs WHERE thread_id=? AND status<>'cancelled'
        ORDER BY status IN ('running','waiting') DESC, ordinal DESC LIMIT 1
    """,
        (thread,),
    ).fetchone()
    if not found or not run:
        return None
    ident, status, provider, model, stamp = run
    error = None
    if status in RUNNING:
        pending = db.execute(
            "SELECT 1 FROM orchestration_v2_projection_runtime_requests WHERE thread_id=? AND status='pending' LIMIT 1",
            (thread,),
        ).fetchone()
        state = "waiting" if pending else "running"
    elif status in ("failed", "interrupted") and stamp >= cutoff:
        state = "failed"
        error = db.execute(
            """
            SELECT json_extract(payload_json,'$.failure.class') FROM orchestration_v2_projection_turn_items
            WHERE thread_id=? AND run_id=? AND type='error' AND status='failed' ORDER BY ordinal DESC LIMIT 1
        """,
            (thread, ident),
        ).fetchone()
    else:
        return None
    return dict(
        thread_id=thread,
        title=found[0],
        state=state,
        run_status=status,
        provider=provider or found[1],
        model=model or found[2],
        error=error[0] if error else None,
        since=stamp,
    )


def threads(db, ids, now):
    """List role threads and every descendant Crew Mate, including nested delegates."""
    cutoff = iso(now - FAILED_HISTORY_SECONDS)
    children = {}
    for parent, child in db.execute(
        """SELECT DISTINCT thread_id, child_thread_id FROM orchestration_v2_projection_subagents
        WHERE child_thread_id IS NOT NULL"""
    ):
        children.setdefault(parent, []).append(child)
    rows, seen = [], set(ids.values())
    for role, thread in ids.items():
        row = thread_row(db, thread, cutoff)
        if row:
            rows.append(dict(row, role=role, crew=False))
        pending = list(children.get(thread, ()))
        while pending:
            child = pending.pop()
            if child in seen:
                continue
            seen.add(child)
            pending.extend(children.get(child, ()))
            row = thread_row(db, child, cutoff)
            if row and not (row["run_status"] == "interrupted" and row["state"] == "failed"):
                rows.append(dict(row, role=role, crew=True))
    return rows


def read(now=None):
    """Return {"threads": rows, "tickets": handoffs}, or None when T3 has no readable local database."""
    now = time.time() if now is None else now
    if not t3_db_path().is_file():
        return None
    ids, group, _ = load_hierarchy()
    with closing(sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        rows = threads(db, ids, now)
        tickets = mate_status.inspect(db, ids, group, now, None, mate_status.audit_state_dir())["tickets"]
        owners = mate_status.local_owners(db, ids)
    workers = [
        dict(thread_id=None, title=worker["task"], state="running", run_status=worker["status"],
             provider=worker["provider"], model=worker["model"], error=None,
             since=iso(worker["started_at"]), role=owners[worker["parent_thread_id"]], crew=True)
        for worker in external_agents(runs_dir(), now)
        if worker["status"] in ("starting", "running") and worker["parent_thread_id"] in owners
    ]
    return {"threads": rows + workers, "tickets": tickets}


def free_memory_percent():
    """Return the share of memory the system can still hand out, or None when it cannot be read."""
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            values = {line.split(":")[0]: int(line.split()[1]) for line in meminfo.read_text().splitlines()}
            return 100 * values["MemAvailable"] / values["MemTotal"]
        reply = subprocess.run(
            ["sysctl", "-n", "kern.memorystatus_level"], capture_output=True, text=True, timeout=2, check=True
        )
        return float(reply.stdout)
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return None


def usable_plans(now=None):
    """Return the plans a Crew Mate could start on now, or None when quota is unreadable."""
    now = time.time() if now is None else now
    try:
        plans = plan_failover.quotas(plan_failover.read_quotas("5m"), now, ended=route.ended_providers())
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        return None
    if all(quota.percent is None for quota in plans.values()):
        return None
    return [lane for lane, quota in plans.items() if quota.reason(lane, False) is None]


def parallelism(tasks, live, *, memory=free_memory_percent, plans=usable_plans):
    """Count running Crew Mates and undispatched work, and name what holds the next dispatch back."""
    bound = {task.get("thread_id") for task in tasks}
    rows = live["threads"] if live else []
    busy = {row["role"] for row in rows if row["state"] in ("running", "waiting")}
    tickets = live["tickets"] if live else {}
    ready = [task["task_id"] for task in tasks if task["state"] == "pending" and not task.get("thread_id")]
    ready += [
        key for key, ticket in tickets.items()
        if ticket["state"] in ("assigned", "active") and ticket["owner"] not in busy
    ]
    held = [task["task_id"] for task in tasks if task["state"] in ("question", "blocked")]
    held += [key for key, ticket in tickets.items() if ticket["state"] in ("question", "blocked")]
    factor, detail = "none", ""
    if ready:
        free = memory()
        if free is not None and free < LOW_MEMORY_PERCENT:
            factor, detail = "memory", f"{free:.0f}% free"
        else:
            usable = plans()
            if usable is None:
                detail = "quota unread"
            elif not usable:
                factor, detail = "quota", "no plan above its floor"
    elif held:
        factor, detail = "dependency", f"{len(held)} waiting on an answer or blocker"
    return dict(
        running_crew=sum(
            row["crew"] and row["state"] == "running" and row["thread_id"] not in bound - {None} for row in rows
        )
        + sum(task["state"] in ("assigned", "active") and task["level"] == "crew-mate" for task in tasks),
        ready=ready,
        held=held,
        limiting_factor=factor,
        detail=detail,
    )
