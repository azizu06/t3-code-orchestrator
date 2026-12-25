"""Scan T3 handoff messages and reconcile mate task state."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from t3_orchestrator.config import state_dir
from t3_orchestrator.dispatch_guard import digest
from t3_orchestrator.handoffs import bindings_for_read, check_reviews, consistent_revisions

PREFIX = "orchestration_v2_projection_"

TAG = re.compile(
    r"^\[([a-z0-9-]+)\]\s+(DONE|ASK|BLOCKED|TASK|UPDATE|ANSWER):\s*\[id=([a-zA-Z0-9_-]{1,96})\]\s+(.+)",
    re.S,
)


def audit_state_dir() -> Path:
    return state_dir() / "mate-audit"


def reconcile(messages, now):
    tickets, alerts, disputed = {}, [], set()
    legacy = 0
    for stamp, sender, target, body in sorted(messages, key=lambda m: (m[0], m[1] != "hub")):
        match = TAG.match(body)
        if not match:
            legacy += 1
            if "[id=" in body[:120]:
                alerts.append("invalid envelope from " + sender)
            continue
        author, kind, key, detail = match.groups()
        if author != sender or sender == target or "hub" not in (sender, target):
            alerts.append("invalid sender or path " + key)
            disputed.add(key)
            continue
        if kind == "TASK":
            if sender != "hub" or key in tickets:
                alerts.append("invalid or repeated assignment " + key)
                disputed.add(key)
                continue
            tickets[key] = dict(owner=target, state="assigned", updated=stamp)
            continue
        ticket = tickets.get(key)
        if kind == "ANSWER":
            if (
                sender != "hub"
                or not ticket
                or ticket["owner"] != target
                or ticket["state"] not in ("question", "blocked")
            ):
                alerts.append("unmatched answer " + key)
                disputed.add(key)
            else:
                ticket.pop("waiting_since", None)
                ticket.update(state="active", updated=stamp)
            continue
        if kind == "UPDATE" and sender == "hub" and ticket and ticket["owner"] == target:
            continue
        if not ticket or sender != ticket["owner"] or target != "hub" or ticket["state"] == "reported":
            alerts.append("unmatched or repeated reply " + key)
            disputed.add(key)
            continue
        if kind == "DONE" and not re.search(r"(?im)^Evidence: *\S", detail):
            alerts.append("missing evidence " + key)
            disputed.add(key)
            continue
        if kind == "UPDATE" and ticket["state"] in ("question", "blocked"):
            ticket["updated"] = stamp
            continue
        if kind in ("ASK", "BLOCKED"):
            ticket.setdefault("waiting_since", stamp)
        else:
            ticket.pop("waiting_since", None)
        ticket.update(
            state={
                "DONE": "reported",
                "ASK": "question",
                "BLOCKED": "blocked",
                "UPDATE": "active",
            }[kind],
            updated=stamp,
        )
    for key, ticket in tickets.items():
        if ticket["state"] in ("active", "assigned") and now - ticket["updated"] > 1800:
            alerts.append("check progress " + key)
        elif (
            ticket["state"] in ("question", "blocked")
            and now - ticket.get("waiting_since", ticket["updated"]) > 1800
        ):
            alerts.append("unanswered " + ticket["state"] + " " + key)
    return dict(tickets=tickets, uncorrelated=legacy, alerts=alerts, disputed=sorted(disputed))


def role_selection(db, thread, name, group):
    return db.execute(
        """
        SELECT provider_instance_id, json_extract(payload_json,'$.modelSelection.model')
        FROM orchestration_v2_projection_threads
        WHERE thread_id=? AND title=? AND json_extract(payload_json,'$.group.id')=?
            AND archived_at IS NULL AND deleted_at IS NULL
    """,
        (thread, name, group),
    ).fetchone()


def inspect(db, ids, group, now, observed=None, ledger=None):
    if ledger is not None:
        expected, required, revisions = bindings_for_read(ledger)
        events = {}
        accepted, disputed, chains = set(), set(), {}

    def rows(sql, params):
        return db.execute(sql.replace("@", PREFIX), params)

    names = {v: k for k, v in ids.items()}
    roles, messages, alerts = {}, [], []
    reserved_reports = set()
    since = (
        datetime.fromtimestamp(now - 7 * 86400, timezone.utc).isoformat().replace("+00:00", "Z")
    )
    for name, ident in ids.items():
        selection = role_selection(db, ident, name, group)
        if not selection:
            alerts.append("role binding mismatch " + name)
            continue
        latest = rows(
            "SELECT status FROM @runs WHERE thread_id=? ORDER BY ordinal DESC LIMIT 1",
            (ident,),
        ).fetchone()
        pending = rows(
            "SELECT count(*) FROM @runtime_requests WHERE thread_id=? AND status='pending'",
            (ident,),
        ).fetchone()[0]
        if pending:
            alerts.append("pending input " + name)
        if latest and latest[0] in ("failed", "interrupted"):
            alerts.append("check latest turn " + name)
        crew, deliveries = Counter(), Counter()
        for status, delivery, child, updated, origin in rows(
            """SELECT status,completion_delivery_state,child_thread_id,updated_at,origin
            FROM @subagents WHERE thread_id=? AND (updated_at>=? OR status IN ('running','queued','starting')
                OR (coalesce(origin,'') != 'provider_native' AND coalesce(completion_delivery_state,'')
                NOT IN ('delivered','acknowledged','disposed')))""",
            (ident, since),
        ):
            crew[status] += 1
            deliveries[delivery or ("native" if origin == "provider_native" else "unknown")] += 1
            if (
                origin != "provider_native"
                and status in ("completed", "failed", "interrupted", "cancelled")
                and delivery not in ("delivered", "acknowledged", "disposed")
            ):
                if now - datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp() > 300:
                    alerts.append("check crew delivery " + name)
            if child and status in ("running", "queued", "starting"):
                waiting = rows(
                    "SELECT 1 FROM @runtime_requests WHERE thread_id=? AND status='pending' LIMIT 1",
                    (child,),
                ).fetchone()
                if waiting:
                    alerts.append("crew awaiting input " + name)
        roles[name] = dict(
            provider=selection[0],
            model=selection[1],
            latest=latest[0] if latest else None,
            pending=pending,
            crew=crew,
            delivery=deliveries,
        )
        for stamp, raw, mid in rows(
            """SELECT created_at,payload_json,message_id FROM @messages
            WHERE thread_id=? AND role='user' AND streaming=0
            AND (json_extract(payload_json,'$.senderThreadId') IS NOT NULL
                 OR message_id LIKE '%:thread-send:mate-%')""",
            (ident,),
        ):
            payload = json.loads(raw)
            source, body = payload.get("senderThreadId"), payload.get("text")
            if source is None and ledger is not None and name == "hub" and isinstance(body, str):
                tag = TAG.match(body)
                if (
                    tag
                    and tag.group(2) == "DONE"
                    and tag.group(1) in ids
                    and payload.get("createdBy") == "agent"
                    and payload.get("creationSource") == "mcp"
                    and ":thread-send:mate-" in mid
                ):
                    token = mid.rsplit(":thread-send:", 1)[-1]
                    fp = digest([tag.group(1), ident, token, body])
                    if expected.get(fp) == tag.group(3):
                        source = ids[tag.group(1)]
                        reserved_reports.add(tag.group(3))
            if not isinstance(body, str) or not isinstance(source, str):
                alerts.append("invalid handoff payload to " + name)
                continue
            if source in names:
                tag = TAG.match(body or "")
                token = mid.rsplit(":thread-send:", 1)[-1] if ":thread-send:mate-" in mid else None
                fp = digest([names[source], ident, token, body])
                when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                hub_update = bool(
                    tag
                    and names[source] == "hub"
                    and tag.group(1) == "hub"
                    and tag.group(2) == "UPDATE"
                )
                if ledger is not None and tag and not hub_update:
                    key = tag.group(3)
                    if not token or expected.get(fp) != key or fp in accepted:
                        alerts.append("unbound handoff " + key)
                        disputed.add(key)
                        continue
                    accepted.add(fp)
                    chains.setdefault(key, []).append((stamp, mid, fp))
                    events.setdefault(key, []).append((when, fp, names[source], name, tag.group(2)))
                if observed is not None and token:
                    observed.add(fp)
                messages.append((when, names[source], name, body or ""))
            elif TAG.match(body or ""):
                alerts.append("unknown sender to " + name)
    result = reconcile(messages, now)
    if ledger is not None:
        for key, history in events.items():
            if not consistent_revisions(key, history, revisions):
                alerts.append("handoff revision mismatch " + key)
                disputed.add(key)
                if observed is not None:
                    observed.difference_update(event[1] for event in history)
        for fp in required.keys() - accepted:
            key = required[fp]
            alerts.append("missing handoff " + key)
            disputed.add(key)
        result["disputed"] = sorted(disputed.union(result["disputed"]))
        check_reviews(ledger, result, chains, now)
        for key in reserved_reports:
            if key in result["tickets"]:
                result["tickets"][key]["source"] = "reserved-mcp"
    result["roles"] = roles
    result["roles_complete"] = roles.keys() == ids.keys()
    result["alerts"].extend(alerts)
    return result
