"""Reconcile role bindings, handoff messages, and worker deliveries. Never writes to T3."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import sys
import time
from urllib.parse import unquote

from t3_orchestrator import crew_recovery, delegate_guard, plan_failover, remote_access, routine_host
from t3_orchestrator.config import (
    config_dir,
    inbox_dir,
    is_paused,
    load_hierarchy,
    runs_dir,
    state_dir,
    t3_db_path,
)
from t3_orchestrator.dispatch_guard import claim, digest, parent
from t3_orchestrator.handoffs import (
    bindings_for_read,
    check_reviews,
    consistent_revisions,
    escalate,
    reconcile_intents,
)
from t3_orchestrator.route_worker import save
from t3_orchestrator.workers import UUID, external_agents

PREFIX = "orchestration_v2_projection_"
TAG = re.compile(
    r"^\[([a-z0-9-]+)\]\s+(DONE|ASK|BLOCKED|TASK|UPDATE|ANSWER):\s*\[id=([a-zA-Z0-9_-]{1,96})\]\s+(.+)",
    re.S,
)
CLAUDE_MATCHER = (
    r"^(mcp__t3(?:[-_]code(?:_direct)?)?__(delegate_task|tool_call)|"
    r"mcp_call_tool|MCP:(delegate_task|tool_call)|Bash|exec|Shell)$"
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


def registered(settings, event, scripts, expected_args, state, key):
    matchers = [None, "", "*", ".*", CLAUDE_MATCHER]
    for i, group in enumerate(settings["hooks"].get(event, [])):
        if group.get("matcher") not in matchers or group.get("enabled") is False:
            continue
        for j, hook in enumerate(group["hooks"]):
            if (
                hook.get("type") != "command"
                or hook.get("async")
                or hook.get("enabled") is False
                or state.get(f"{key}:{i}:{j}", {}).get("enabled") is False
            ):
                continue
            try:
                argv = shlex.split(hook["command"])
            except (KeyError, TypeError, ValueError):
                continue
            if not argv:
                continue
            cmd = Path(argv[0])
            if cmd.name in scripts and cmd.is_absolute() and os.access(cmd, os.X_OK):
                if argv[1:] in expected_args:
                    return True
            if len(argv) >= 2 and re.fullmatch(r"python3(?:\.\d+)?", cmd.name) and shutil.which(argv[0]):
                if argv[1] == "-m" and len(argv) >= 3 and argv[2] in scripts and argv[3:] in expected_args:
                    return True
                target = Path(argv[1])
                if (
                    target.name in scripts
                    and target.is_absolute()
                    and target.is_file()
                    and os.access(target, os.R_OK)
                    and argv[2:] in expected_args
                ):
                    return True
    return False


def hook_alerts(home: Path, guard_cfg: Path | None = None):
    """Inspect hook registration without executing shell commands."""
    alerts = []
    guard = guard_cfg or (config_dir() / "delegate-guard")
    for flag in ("disabled", "advisory"):
        if (guard / flag).exists():
            alerts.append("delegation guard " + flag)
            break
    checks = (
        ("claude", ".claude/settings.json", {"t3-delegate-guard", "delegate_guard.py", "t3_orchestrator.delegate_guard"}, ([],)),
        ("codex", ".codex/hooks.json", {"t3-delegate-guard", "delegate_guard.py", "t3_orchestrator.delegate_guard"}, ([], ["--codex"])),
    )
    for provider, config_rel, scripts, expected_args in checks:
        path = home / config_rel
        if not path.exists():
            continue
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
            state = {}
            if provider == "codex":
                config_path = home / ".codex/config.toml"
                if config_path.exists() and sys.version_info >= (3, 11):
                    import tomllib

                    config_data = tomllib.loads(config_path.read_text(encoding="utf-8"))
                    if config_data.get("features", {}).get("hooks") is False:
                        alerts.append("codex hooks disabled")
                        continue
                    state = config_data.get("hooks", {}).get("state", {})
            if settings.get("disableAllHooks") or not registered(
                settings, "PreToolUse", scripts, expected_args, state, f"{path}:pre_tool_use"
            ):
                alerts.append("verify delegation hook " + provider)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
            alerts.append("verify delegation hook " + provider)
    return alerts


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


def target_pin(prompt, provider, selection):
    """Check a first-line pin after removing only T3's known role wrapper."""
    prompt = re.sub(r"\AAct as the [a-z-]+ sub-agent for this task\.\r?\n\r?\n", "", prompt or "")
    line = prompt.lstrip().partition("\n")[0].strip()
    if not line.startswith("T3-PIN "):
        return None
    pin = re.fullmatch(r"T3-PIN provider=([\w.-]+)(?: model=([\w./-]+))?(?: effort=([\w-]+))?", line)
    if not pin or provider != pin[1] or (pin[2] and selection.get("model") != pin[2]):
        return False
    if not pin[3]:
        return True
    field = {
        "codex": "reasoningEffort",
        "claudeAgent": "effort",
        "cursor": "reasoning_effort",
        "antigravity": "thought_level",
        "acpRegistry_devin": "thought_level",
    }.get(provider)
    options = selection.get("options")
    if not field:
        return False
    if isinstance(options, dict):
        return options.get(field) == pin[3]
    return isinstance(options, list) and [
        o.get("value") for o in options if isinstance(o, dict) and o.get("id") == field
    ] == [pin[3]]


def launch_selection(db, owner, child, worker):
    """Bind a delegated command to one specific child run."""
    prefix = "node:delegated-task:"
    if not isinstance(worker, str) or not worker.startswith(prefix):
        return None
    command = unquote(worker[len(prefix) :])
    source = "mcp"
    if command.startswith(("provider-continuation:message:thread:", "limit-resume:thread:")):
        source = "server"
        mid = command.removeprefix("provider-continuation:")
    elif not command.startswith("command:mcp:"):
        return None
    elif ":thread-send:" in command:
        mid = "message:" + command[len("command:") :]
    elif ":delegate-task:" in command:
        mid = "message:" + worker[len("node:") :]
    else:
        return None
    rows = db.execute(
        """
        SELECT r.provider_instance_id, json_extract(r.payload_json,'$.modelSelection')
        FROM orchestration_v2_projection_subagents s
        JOIN orchestration_v2_projection_messages m ON m.thread_id=s.child_thread_id
        JOIN orchestration_v2_projection_runs r ON r.thread_id=m.thread_id AND r.run_id=m.run_id
        WHERE s.thread_id=? AND s.child_thread_id=? AND s.subagent_id=?
          AND m.message_id=? AND m.role='user' AND m.streaming=0
          AND json_extract(m.payload_json,'$.createdBy')='agent'
          AND json_extract(m.payload_json,'$.creationSource')=?
          AND json_extract(m.payload_json,'$.senderThreadId') IS ?
          AND json_extract(m.payload_json,'$.text')=json_extract(s.payload_json,'$.prompt')
        LIMIT 2
    """,
        (owner, child, worker, mid, source, owner if source == "mcp" else None),
    ).fetchall()
    if len(rows) != 1 or not isinstance(rows[0][1], str):
        return None
    selection = json.loads(rows[0][1])
    return (rows[0][0], selection) if isinstance(selection, dict) else None


def crew_activity(db, ids, now, excluded_models=None):
    """Compare live child threads with their parent records, including nested workers."""
    excluded_models = (
        delegate_guard.load_policy().get("excluded_native_models", {})
        if excluded_models is None
        else excluded_models
    )
    owners = {thread: role for role, thread in ids.items()}
    cutoff = datetime.fromtimestamp(now - 600, timezone.utc).isoformat().replace("+00:00", "Z")
    stats = {
        name: dict(
            active=0,
            recent_completed=0,
            nested=0,
            run_bound=0,
            thread_only=0,
            pins_verified=0,
            unpinned=0,
            unverified=0,
        )
        for name in ids
    }
    alerts = set()
    parents = {}
    for parent_id, child in db.execute(
        """
        SELECT thread_id, child_thread_id FROM orchestration_v2_projection_subagents
        WHERE child_thread_id IS NOT NULL
    """
    ):
        parents.setdefault(child, set()).add(parent_id)
    for (
        parent_id,
        child,
        provider,
        model,
        prompt,
        actual,
        raw,
        pending,
        state,
        origin,
        worker,
    ) in db.execute(
        """
        SELECT s.thread_id, s.child_thread_id, s.provider_instance_id,
               json_extract(s.payload_json,'$.modelSelection.model'),
               substr(json_extract(s.payload_json,'$.prompt'),1,512),
               t.provider_instance_id, t.payload_json,
               EXISTS(SELECT 1 FROM orchestration_v2_projection_runtime_requests q
                      WHERE q.thread_id=s.child_thread_id AND q.status='pending'), s.status, s.origin, s.subagent_id
        FROM orchestration_v2_projection_subagents s
        LEFT JOIN orchestration_v2_projection_threads t ON t.thread_id=s.child_thread_id
        WHERE s.status IN ('running','queued','starting','waiting','preparing')
           OR (s.status='completed' AND s.completed_at>=?)
    """,
        (cutoff,),
    ):
        root, visited = parent_id, set()
        while root not in owners and root not in visited and len(parents.get(root, ())) == 1:
            visited.add(root)
            root = next(iter(parents[root]))
        payload = json.loads(raw) if raw else {}
        payload = payload if isinstance(payload, dict) else {}
        lineage = payload.get("lineage")
        lineage = lineage if isinstance(lineage, dict) else {}
        name = owners.get(root) or owners.get(lineage.get("rootThreadId"))
        if not name:
            continue
        counts = stats[name]
        counts["recent_completed" if state == "completed" else "active"] += 1
        if parent_id not in owners:
            counts["nested"] += 1
            if pending and state != "completed":
                alerts.add("nested crew awaiting input " + name)
        if (
            root != ids[name]
            or not child
            or child in owners
            or child in visited
            or parents.get(child) != {parent_id}
            or lineage.get("parentThreadId") != parent_id
            or lineage.get("rootThreadId") != root
            or lineage.get("relationshipToParent") != "subagent"
        ):
            counts["unverified"] += 1
            alerts.add("verify crew ownership " + name)
            continue
        if origin == "provider_native":
            counts["thread_only"] += 1
            selection = payload.get("modelSelection") or {}
        else:
            launch = launch_selection(db, parent_id, child, worker) if origin == "app_owned" else None
            if launch is None:
                counts["unverified"] += 1
                alerts.add("verify crew launch evidence " + name)
                continue
            counts["run_bound"] += 1
            actual, selection = launch
        banned = excluded_models.get(actual, [])
        if isinstance(selection, dict) and any(
            sub.lower() in str(selection.get("model", "")).lower() for sub in banned
        ):
            alerts.add(f"excluded native {actual} model " + name)
        if (
            not isinstance(selection, dict)
            or not isinstance(model, str)
            or not isinstance(prompt, str)
            or not actual
            or actual != provider
            or selection.get("instanceId") != actual
            or not model
            or selection.get("model") != model
        ):
            counts["unverified"] += 1
            alerts.add("verify crew model " + name)
            continue
        pin = target_pin(prompt, actual, selection)
        if pin is False:
            counts["unverified"] += 1
            alerts.add("crew target pin mismatch " + name)
        else:
            counts["pins_verified" if pin else "unpinned"] += 1
    return stats, sorted(alerts)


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


def snapshot(record=False):
    now = time.time()
    ids, group, _ = load_hierarchy()
    audit_root = audit_state_dir()
    db = sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        observed = set()
        result = inspect(db, ids, group, now, observed, audit_root)
        owners = local_owners(db, {role: ids[role] for role in result["roles"]})
        for name, role in result["roles"].items():
            role["activity"], alerts = role_activity(db, ids[name], name, now)
            result["alerts"].extend(alerts)
        if "hub" in result["roles"]:
            result["hub_reports"], alerts = hub_reports(db, ids["hub"], now)
            result["alerts"].extend(alerts)
        result["crew_activity"], alerts = crew_activity(db, {role: ids[role] for role in result["roles"]}, now)
        result["alerts"].extend(alerts)
        recovery = crew_recovery.inspect(
            db, {role: ids[role] for role in result["roles"]}, audit_root / "recovery", now
        )
        result["alerts"].extend(recovery.pop("alerts"))
        result["crew_recovery"] = recovery
        result["routine_groups"], alerts = routine_groups(db, config_dir() / "routine-group.json", now)
        result["alerts"].extend(alerts)
    finally:
        db.close()
    result["alerts"].extend(reconcile_intents(audit_root, observed, now, record))
    local = Counter()
    runs = runs_dir()
    for r in external_agents(runs, now):
        if r["parent_thread_id"] in owners:
            local[r["status"]] += 1
            if r["status"] == "completed":
                directory = runs / r["id"]
                meta = json.loads((directory / "meta.json").read_text())
                file = directory / "result.md"
                if (
                    not file.is_file()
                    or file.is_symlink()
                    or hashlib.sha256(file.read_bytes()).hexdigest() != meta.get("result_sha256")
                ):
                    result["alerts"].append("local result changed " + r["id"])
    result["alerts"].extend(hook_alerts(Path.home()))
    if (config_dir() / "check-t3-remote").is_file():
        issues = remote_access.check()
        result["remote_access"] = {"host_checks_passed": not issues, "issues": issues}
        result["alerts"].extend(issues)
    flags = plan_failover.failover_config_dir()
    enabled = [r for r in ("hub", "mates") if (flags / ("enable-" + r)).is_file()]
    result.update(
        local=local,
        checked=now,
        failover_flags=[] if (flags / "disabled").exists() else enabled,
    )
    if result["failover_flags"]:
        ledger = plan_failover.failover_state_dir() / "state.json"
        result["switch_reports"] = {}
        result["alerts"].extend(
            rotation_alerts(ledger, now, result["failover_flags"], set(ids.keys()), result["switch_reports"])
        )
    if result.get("hub_reports", {}).get("waiting") or result.get("switch_reports", {}).get("waiting"):
        result["inspect_pending"] = "mate-status --inbox"
    return result


def read_status(record=False):
    try:
        data = snapshot(record)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
        data = dict(checked=time.time(), alerts=["snapshot unavailable " + type(exc).__name__])
    return data


def check_once() -> int:
    audit_root = audit_state_dir()
    if (audit_root / "disabled").exists():
        return 0
    pause_file = plan_failover.load_settings().get("pause_file")
    if is_paused(pause_file):
        return 0
    if not routine_host.active():
        return 2
    with claim(audit_root, "monitor") as held:
        if held is None:
            return 0
        data = read_status(record=True)
        escalate(audit_root, inbox_dir(), data, time.time())
        save(audit_root / "status.json", data)
        return int("roles" not in data)


def cached():
    try:
        data = json.loads((audit_state_dir() / "status.json").read_text())
        if 0 <= time.time() - data["checked"] <= 150:
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"alerts": ["No fresh snapshot"]}


def main(argv=None) -> int:
    os.umask(0o077)
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["--inbox"]:
        if len(args) > 2 or (len(args) == 2 and not re.fullmatch("[0-9a-f]{8}", args[1])):
            sys.exit("Usage: mate-status --inbox [REFERENCE]")
        try:
            print(json.dumps(read_inbox(args[1] if len(args) == 2 else None), indent=2))
        except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError):
            sys.exit("Inbox unavailable or reference ambiguous. Check current bindings and report list.")
        return 0
    if args == ["--check"]:
        return check_once()
    data = read_status()
    if args[:1] == ["--reviewed"]:
        from t3_orchestrator.handoffs import review

        if len(args) != 3:
            sys.exit("Usage: mate-status --reviewed TASK CHAIN < evidence-reference")
        key, expected_chain = args[1:]
        reference = sys.stdin.read(4097).strip()
        if len(reference) > 4096 or data.get("tickets", {}).get(key, {}).get("chain") != expected_chain:
            sys.exit("Handoff unavailable or changed. Inspect current evidence.")
        try:
            review(audit_state_dir(), data, key, reference)
        except (OSError, ValueError, TypeError) as error:
            sys.exit("Review held: " + str(error))
        current = read_status().get("tickets", {}).get(key, {})
        if current.get("review") != "checked" or current.get("chain") != expected_chain:
            sys.exit("Review readback failed. Inspect handoff.")
        print("Review recorded for " + key)
        return 0
    if args == ["--record"]:
        audit_root = audit_state_dir()
        audit_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        save(audit_root / "manual-status.json", data)
    else:
        print(json.dumps(data, indent=2))
    return int("roles" not in data)


if __name__ == "__main__":
    sys.exit(main())
