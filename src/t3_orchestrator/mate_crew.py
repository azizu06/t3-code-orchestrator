"""Verify delegated worker threads against parent and run evidence."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from urllib.parse import unquote

from t3_orchestrator import delegate_guard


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
