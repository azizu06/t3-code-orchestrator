"""Group newly bound T3 scheduled-task threads once. Never send, settle, or change a task."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from t3_orchestrator import plan_failover, routine_host
from t3_orchestrator.config import config_dir, t3_db_path, t3_home


def group_config_path() -> Path:
    override = os.environ.get("ROUTINE_GROUP_CONFIG")
    return Path(override).expanduser() if override else config_dir() / "routine-group.json"


def organize(db, config: Path, call):
    settings = json.loads(config.read_text(encoding="utf-8"))
    seen = set(settings["seen"])
    rows = db.execute(
        """
        SELECT t.thread_id,t.title,json_extract(t.payload_json,'$.group.id')
        FROM scheduled_tasks s JOIN orchestration_v2_projection_threads t
          ON t.thread_id=s.thread_id AND t.project_id=s.project_id AND t.title=s.title
        WHERE s.project_id=? AND s.thread_mode='fresh_session'
          AND t.title GLOB 'routine · *' AND t.archived_at IS NULL AND t.deleted_at IS NULL
    """,
        (settings["project"],),
    ).fetchall()
    deadline = time.monotonic() + 16
    cursor = settings.get("last_attempt", "")
    rows.sort(key=lambda row: (row[0] <= cursor, row[0]))
    failures = 0
    for tid, title, group in rows:
        if tid in seen:
            continue
        if not group:
            if time.monotonic() >= deadline:
                break
            settings["last_attempt"] = tid
            try:
                reply = call(
                    tid,
                    "routineGroup",
                    project=settings["project"],
                    title=title,
                    group=settings["group"],
                    apply=True,
                )
                if not isinstance(reply, dict) or reply.get("outcome") not in ("grouped", "existing"):
                    raise RuntimeError("group unverified")
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                failures += 1
                plan_failover.save_state(config, settings)
                continue
            print("Grouped new routine thread" if reply["outcome"] == "grouped" else "Existing group preserved")
        seen.add(tid)
        settings["seen"] = sorted(seen)
        plan_failover.save_state(config, settings)
    if failures:
        raise RuntimeError("routine grouping incomplete")


def main() -> int:
    cfg = group_config_path()
    if not cfg.is_file():
        return 0
    if not routine_host.active():
        sys.exit(routine_host.BLOCK)
    try:
        os.environ["T3CODE_HOME"] = str(t3_home())
        db = sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            organize(db, cfg, plan_failover.T3().call)
        finally:
            db.close()
    except Exception as exc:
        sys.exit("Routine grouping unavailable: " + type(exc).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
