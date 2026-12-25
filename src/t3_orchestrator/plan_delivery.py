"""T3 adapter calls and delivery receipts for plan failover."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile

from t3_orchestrator.config import JS_DIR, t3_db_path, t3_home
from t3_orchestrator.plan_choice import lane_selection
from t3_orchestrator.plan_quota import DRIVERS, PLANS, parse_result, timestamp


def reserve_delivery(state, key, role, thread, kind, now, message, failure=None):
    """Persist before queueing. A lost acknowledgement must not cause a replay."""
    pending = state.setdefault("pendingStarts", {})
    marker = "unconfirmed:" + key
    if marker in pending:
        raise RuntimeError("delivery already attempted")
    pending[marker] = dict(
        role=role,
        thread=thread,
        kind=kind,
        at=now,
        key=key,
        digest=hashlib.sha256(message.encode()).hexdigest(),
        failure=failure,
    )
    return marker


def projected_start(db, receipt):
    key = receipt["key"]
    if not re.fullmatch(r"[0-9a-f]{24}", key):
        return False
    suffix = ":thread-send:" + key
    rows = db.execute(
        """
        SELECT m.message_id, m.run_id, m.created_at,
               json_extract(m.payload_json, '$.text'),
               json_extract(m.payload_json, '$.createdBy'),
               json_extract(m.payload_json, '$.creationSource'),
               EXISTS (SELECT 1 FROM orchestration_v2_projection_run_attempts a
                       WHERE a.thread_id=m.thread_id AND a.run_id=m.run_id
                         AND a.status IN ('running','completed','failed','interrupted'))
          FROM orchestration_v2_projection_messages m
         WHERE m.thread_id=? AND m.role='user' AND m.streaming=0
           AND substr(m.message_id, -length(?))=? LIMIT 2
    """,
        (receipt["thread"], suffix, suffix),
    ).fetchall()
    if len(rows) != 1:
        return False
    mid, run, created, text, author, source, started = rows[0]
    at = timestamp(created)
    return bool(
        re.fullmatch(r"message:mcp:[^:]+:thread-send:" + key, mid)
        and started
        and run
        and run != receipt.get("failure")
        and at is not None
        and at >= receipt["at"] - 1
        and (author, source) == ("agent", "mcp")
        and isinstance(text, str)
        and hashlib.sha256(text.encode()).hexdigest() == receipt["digest"]
    )


def started_messages(db, receipts):
    """An unrelated later turn does not prove a queued message ran."""
    found = set()
    for mid, receipt in receipts.items():
        if mid.startswith("unconfirmed:"):
            if mid == "unconfirmed:" + receipt["key"] and projected_start(db, receipt):
                found.add(mid)
            continue
        row = db.execute(
            """
            SELECT m.run_id FROM orchestration_v2_projection_messages m
            JOIN orchestration_v2_projection_run_attempts a
              ON a.thread_id=m.thread_id AND a.run_id=m.run_id
            WHERE m.thread_id=? AND m.message_id=? AND m.role='user' AND m.streaming=0
              AND a.status IN ('running','completed','failed','interrupted')
            LIMIT 1
        """,
            (receipt["thread"], mid),
        ).fetchone()
        if row and row[0] and receipt.get("run") in (None, row[0]):
            found.add(mid)
    return found


def remember_start(state, reply, role, thread, kind, now):
    mid = reply.get("messageId")
    pending = state.setdefault("pendingStarts", {})
    if not isinstance(mid, str) or not mid.strip() or mid in pending:
        raise RuntimeError("missing or duplicate delivery receipt")
    pending[mid] = dict(role=role, thread=thread, kind=kind, at=now, run=reply.get("runId"))


class T3:
    def __init__(self):
        app = os.environ.get("PLAN_FAILOVER_T3_APP")
        if not app:
            apps = sorted(Path("/Applications").glob("T3 Code*.app"))
            if len(apps) != 1:
                raise RuntimeError("set PLAN_FAILOVER_T3_APP to the installed T3 app")
            app = apps[0]
        contents = Path(app) / "Contents"
        self.executable = contents / "MacOS" / Path(app).stem
        self.bundle = contents / "Resources/app.asar/apps/server/dist"
        self.helper = JS_DIR / "plan-failover-t3.mjs"

    def started(self, receipts):
        with closing(sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            return started_messages(db, receipts)

    def eligible(self, ids, snapshots):
        keys = [(hub, lane) for hub in (True, False) for lane in PLANS]
        targets = [
            dict(driver=DRIVERS[PLANS[lane].instance], selection=PLANS[lane].selection(hub))
            for hub, lane in keys
        ]
        for name, snapshot in snapshots.items():
            selection = lane_selection(name, snapshot["selection"])
            targets.append(dict(driver=DRIVERS.get(selection["instanceId"]), selection=selection))
        flags = self.call(ids["hub"], "catalog", targets=targets)["allowed"]
        if not isinstance(flags, list) or len(flags) != len(targets) or any(type(f) is not bool for f in flags):
            raise ValueError("invalid T3 catalog response")
        current = dict(zip(snapshots, flags[len(keys) :]))
        return current, {
            name: {lane for (hub, lane), ok in zip(keys, flags) if ok and hub == (name == "hub")}
            for name in snapshots
        }

    def call(self, thread_id, operation="read", snapshot=None, **kwargs):
        request = dict(threadId=thread_id, operation=operation, **kwargs)
        if snapshot is not None:
            target = kwargs.get("selection", snapshot["selection"])
            request["driver"] = DRIVERS[target["instanceId"]]
            thread = snapshot["thread"]
            request.update(
                expectedRunId=thread.get("latestRunId"),
                expectedActiveRunId=thread.get("activeRunId"),
                expectedSelection=snapshot["selection"],
            )
        environment = {**os.environ, "ELECTRON_RUN_AS_NODE": "1"}
        local = Path.home() / ".t3"
        override = environment.get("T3CODE_HOME")
        if operation != "probe" and override and Path(override).resolve() != local.resolve():
            raise RuntimeError("T3 environment differs from the local receipt database")
        environment["T3CODE_HOME"] = str(t3_home())
        return parse_result(
            subprocess.run(
                [str(self.executable), str(self.helper), str(self.bundle)],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                timeout=15,
                env=environment,
            )
        )


def save_state(path: Path, state):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(state, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
