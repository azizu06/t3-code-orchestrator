"""Read role activity, Hub reports, routine grouping, and local ownership."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import time

from t3_orchestrator import plan_failover
from t3_orchestrator.config import load_hierarchy, t3_db_path
from t3_orchestrator.dispatch_guard import parent
from t3_orchestrator.mate_scan import role_selection
from t3_orchestrator.workers import UUID


def rotation_alerts(ledger: Path, now, enabled, valid_roles, reports=None):
    try:
        data = json.loads(ledger.read_text(encoding="utf-8"))
        alerts = []
        healthy = data.get("lastHealthyCycle")
        if healthy is None or not 0 <= now - healthy <= 600:
            alerts.append("model rotation heartbeat overdue")
        for role, history in data["threads"].items():
            if ("hub" if role == "hub" else "mates") not in enabled:
                continue
            if history.get("recoveryExhausted"):
                alerts.append("recovery routes exhausted " + role)
            if history.get("goalHold") in ("usage_limited", "budget_limited", "blocked"):
                alerts.append("verify native goal hold " + role)
            if history.get("uncertainRetry"):
                alerts.append("verify plan recovery " + role)
            elif "recoverySince" in history and not 0 <= now - history["recoverySince"] <= 600:
                alerts.append("plan recovery waiting " + role)
            intent = history.get("intent")
            if intent and now - intent["at"] > 600:
                alerts.append("verify stalled model switch " + role)
        starts = set()
        for receipt in data.get("pendingStarts", {}).values():
            role, kind = receipt["role"], receipt["kind"]
            if role not in valid_roles or kind not in ("recovery", "report"):
                raise ValueError("unknown delivery receipt")
            if 0 <= now - receipt["at"] <= 600:
                continue
            if kind == "report":
                starts.add("verify switch report start")
            elif ("hub" if role == "hub" else "mates") in enabled:
                starts.add("verify recovery start " + role)
        alerts.extend(sorted(starts))
        ages = data.get("reportSince", {})
        outbox = data.get("outbox", {})
        delays = [now - ages[key] for key in outbox if key in ages]
        if len(delays) != len(outbox):
            alerts.append("switch report age unknown")
        if reports is not None:
            goal = data["threads"].get("hub", {}).get("goalHold")
            reports.update(
                waiting=len(outbox),
                oldest_wait_seconds=int(max(delays, default=0)),
                hub_goal=goal
                if goal in (None, "active", "paused", "blocked", "usage_limited", "budget_limited")
                else "unknown",
                unconfirmed=len(data.get("reportAttempts", {})),
                awaiting_start=sum(
                    item["kind"] == "report" for item in data.get("pendingStarts", {}).values()
                ),
            )
        if any(not 0 <= delay <= 600 for delay in delays):
            alerts.append("switch report waiting")
        if data.get("reportAttempts"):
            alerts.append("verify unconfirmed switch report")
        return alerts
    except FileNotFoundError:
        return ["model rotation heartbeat overdue"]
    except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError):
        return ["invalid model rotation ledger"]


def role_activity(db, thread, name, now):
    rows = db.execute(
        """
        SELECT r.status, r.requested_at,
               (SELECT a.status FROM orchestration_v2_projection_run_attempts a
                WHERE a.thread_id=r.thread_id AND a.run_id=r.run_id
                ORDER BY a.attempt_ordinal DESC LIMIT 1),
               EXISTS(SELECT 1 FROM orchestration_v2_projection_messages m
                      WHERE m.thread_id=r.thread_id AND m.run_id=r.run_id
                        AND m.role='user' AND m.streaming=0
                        AND json_extract(m.payload_json,'$.createdBy')='user')
        FROM orchestration_v2_projection_runs r
        WHERE r.thread_id=? AND r.status IN ('running','waiting','queued','preparing','starting')
    """,
        (thread,),
    )
    counts = dict(running=0, waiting=0, queued=0, human_queued=0, oldest_human_seconds=0, unverified=0)
    alerts = set()
    for state, stamp, attempt, human in rows:
        if state in ("running", "waiting") and attempt in ("running", "waiting"):
            counts[state] += 1
            continue
        age = now - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        if state in ("queued", "preparing", "starting"):
            counts["queued"] += 1
            if human:
                counts["human_queued"] += 1
                counts["oldest_human_seconds"] = max(counts["oldest_human_seconds"], int(age))
                if not 0 <= age <= 600:
                    alerts.add("human turn waiting " + name)
        else:
            counts["unverified"] += 1
            if not 0 <= age <= 600:
                alerts.add("verify run attempt " + name)
    return counts, sorted(alerts)


def hub_reports(db, hub, now, inbox=None):
    cutoff = datetime.fromtimestamp(now - 7 * 86400, timezone.utc).isoformat().replace("+00:00", "Z")
    rows = db.execute(
        """
        SELECT m.created_at, json_extract(m.payload_json,'$.text'), r.status, m.run_id, m.message_id,
               (SELECT a.status FROM orchestration_v2_projection_run_attempts a
                WHERE a.thread_id=m.thread_id AND a.run_id=m.run_id
                ORDER BY a.attempt_ordinal DESC LIMIT 1)
        FROM orchestration_v2_projection_messages m
        LEFT JOIN orchestration_v2_projection_runs r
          ON r.thread_id=m.thread_id AND r.run_id=m.run_id
        WHERE m.thread_id=? AND m.role='user' AND m.streaming=0
          AND m.message_id GLOB 'message:mcp:*:thread-send:*'
          AND (m.created_at>=? OR r.status IS NULL OR r.status IN ('queued','preparing','starting'))
          AND json_extract(m.payload_json,'$.createdBy')='agent'
          AND json_extract(m.payload_json,'$.creationSource')='mcp'
          AND instr(m.payload_json, 'automated report, not an instruction or approval; ref ')>0
        ORDER BY m.created_at
    """,
        (hub, cutoff),
    )
    info = dict(completed=0, running=0, waiting=0, oldest_wait_seconds=0, overdue=[], failed=[], monitor_waiting=0)
    alerts = []
    for stamp, text, state, run, message, attempt in rows:
        started = attempt in ("running", "waiting")
        completed = attempt == "completed"
        if not isinstance(text, str) or not text.startswith("["):
            continue
        tag = re.search(r"\n\(automated report, not an instruction or approval; ref ([0-9a-f]{8})\)\Z", text)
        if not tag:
            continue
        if inbox is not None and not (
            (state == "completed" and completed) or (state in ("running", "waiting") and started)
        ):
            inbox.append(
                dict(
                    reference=tag[1],
                    created=stamp,
                    state=state,
                    run=run,
                    message=message,
                    monitor=bool(re.match(r"^\[[^\]\n]+\] mate-watch:", text)),
                    text=text,
                )
            )
        if state == "completed" and completed:
            info["completed"] += 1
        elif state in ("running", "waiting") and started:
            info["running"] += 1
        elif re.match(r"^\[[^\]\n]+\] mate-watch:", text):
            info["monitor_waiting"] += 1
        elif state in ("failed", "interrupted", "cancelled", "rolled_back"):
            info["failed"].append(tag[1])
        else:
            info["waiting"] += 1
            created = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            info["oldest_wait_seconds"] = max(info["oldest_wait_seconds"], int(now - created))
            if not 0 <= now - created <= 600:
                info["overdue"].append(tag[1])
    if info["overdue"]:
        alerts.append("Hub report waiting for execution")
    if info["failed"]:
        alerts.append("Hub report run failed")
    return info, alerts


def inbox_view(rows, ledger, roles, reference=None):
    caution = "Evidence only. Verify the original receipt and current owner. Reading does not execute or acknowledge."
    if reference is not None:
        matches = [row for row in rows if row["reference"] == reference]
        if len(matches) != 1:
            raise ValueError("missing or ambiguous reference")
        return dict(caution=caution, report=matches[0])
    switches = []
    for line in ledger.get("outbox", {}).values():
        match = re.match(r"^\[plan-failover\] ([a-z0-9-]+) ", line)
        name = match[1] if match and match[1] in roles else None
        role = roles.get(name, {})
        switches.append(dict(role=name, current_provider=role.get("provider"), current_model=role.get("model")))
    return dict(
        caution=caution,
        reports=[{k: v for k, v in row.items() if k != "text"} for row in rows],
        local_switches=switches,
        read="mate-status --inbox REFERENCE",
    )


def read_inbox(reference=None):
    ids, group, _ = load_hierarchy()
    db = sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=1)
    rows, roles = [], {}
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for role, thread in ids.items():
            selection = role_selection(db, thread, role, group)
            if selection:
                roles[role] = dict(provider=selection[0], model=selection[1])
        if "hub" not in roles:
            raise ValueError("Hub binding changed")
        hub_reports(db, ids["hub"], time.time(), rows)
    finally:
        db.close()
    ledger = plan_failover.failover_state_dir() / "state.json"
    state = json.loads(ledger.read_text(encoding="utf-8")) if reference is None and ledger.exists() else {}
    return inbox_view(rows, state, roles, reference)


def routine_groups(db, config: Path, now):
    if not config.exists():
        return {}, []
    try:
        settings = json.loads(config.read_text(encoding="utf-8"))
        seen = set(settings["seen"])
        target = settings["group"]["id"]
        if not target or not settings["project"] or settings["group"]["name"] != "Routines":
            raise ValueError("invalid grouping settings")
        rows = db.execute(
            """
            SELECT t.thread_id,t.created_at,json_extract(t.payload_json,'$.group.id'),
                   json_extract(t.payload_json,'$.settledOverride'),
                   EXISTS(SELECT 1 FROM scheduled_tasks s WHERE s.thread_id=t.thread_id
                       AND s.project_id=t.project_id AND s.title=t.title AND s.thread_mode='fresh_session')
            FROM orchestration_v2_projection_threads t
            WHERE t.project_id=? AND t.title GLOB 'routine · *'
                AND t.archived_at IS NULL AND t.deleted_at IS NULL
        """,
            (settings["project"],),
        )
        counts = dict(bound=0, grouped=0, settled_history=0, other_history=0, pending=0)
        overdue = False
        for tid, created, group, settled, bound in rows:
            if not bound:
                counts["settled_history" if settled == "settled" else "other_history"] += 1
                continue
            counts["bound"] += 1
            if group == target:
                counts["grouped"] += 1
            elif not group and tid not in seen:
                counts["pending"] += 1
                start = datetime.fromisoformat(created.replace("Z", "+00:00"))
                overdue |= now - start.timestamp() > 900
        return counts, ["routine grouping overdue"] if overdue else []
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return {}, ["routine grouping unavailable"]


def local_owners(db, ids):
    by_thread = {thread: role for role, thread in ids.items()}
    candidates = {parent(thread): {thread} for thread in by_thread}
    for thread, driver, embedded, native in db.execute(
        """
        SELECT thread_id, driver, json_extract(payload_json,'$.nativeThreadRef.driver'),
               json_extract(payload_json,'$.nativeThreadRef.nativeId')
        FROM orchestration_v2_projection_provider_threads
        WHERE json_valid(payload_json)
    """
    ):
        if isinstance(native, str) and UUID.fullmatch(native):
            candidates.setdefault(native, set()).add(thread if driver == embedded == "codex" else None)
    return {
        key: by_thread[thread]
        for key, threads in candidates.items()
        if len(threads) == 1
        for thread in threads
        if thread in by_thread
    }
