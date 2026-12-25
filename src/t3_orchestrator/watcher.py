"""Deterministic zero-token watcher, crash-safe wake delivery, and question routing."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from typing import Any

from t3_orchestrator.config import is_paused
from t3_orchestrator.ledger import LedgerError, TaskLedger
from t3_orchestrator.protocol import build_envelope
from t3_orchestrator.recovery import (
    PlanSelector,
    RecoveryOptions,
    classify_worker_state,
    default_plan_selector,
    recover_task,
    sanitize_alert_text,
    task_has_open_children,
)
from t3_orchestrator.t3_client import (
    T3Client,
    T3DeliveryUnconfirmedError,
    T3UnreachableError,
)


@dataclass(frozen=True)
class WatchOptions:
    report_only: bool = True
    auto_continue: bool = False
    auto_plan_switch: bool = False
    auto_replace: bool = False
    ack_timeout_secs: float = 300.0
    stuck_after_secs: float = 1800.0
    review_reminder_secs: float = 1800.0
    pause_file: Path | str | None = None
    deliver_wakes: bool = True


def _format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m" if rem == 0 else f"{mins}m{rem}s"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h{rem_m}m" if rem_m else f"{hours}h"


def _format_wake_message(wake: dict[str, Any]) -> str:
    payload = wake["payload"]
    marker = f"Wake-ID: {wake['wake_id']}"
    if isinstance(payload.get("message"), str) and payload["message"].strip():
        body = payload["message"].strip()
        return body if marker in body else f"{body}\n{marker}"
    items = payload.get("items")
    if isinstance(items, list) and items:
        owner = payload.get("owner") or "unknown"
        lines = [f"[watcher] {len(items)} alert(s) for owner={owner}:"]
        for item in items:
            ev = item.get("event") or wake["kind"]
            tid = item.get("task_id") or "fleet"
            age = item.get("age") or "0s"
            det = sanitize_alert_text(str(item.get("detail") or ev))
            lines.append(f"  - event={ev} task={tid} owner={owner} age={age}: {det}")
        lines.append(marker)
        lines.append(f"Ack after handling: first-mate wake ack {wake['wake_id']}")
        return "\n".join(lines)
    event = str(payload.get("event") or wake["kind"])
    task_id = wake.get("task_id") or "fleet"
    owner = str(payload.get("owner") or payload.get("worker") or "unknown")
    age = str(payload.get("age") or _format_age(float(payload.get("age_secs") or 0)))
    detail = sanitize_alert_text(
        str(payload.get("detail") or payload.get("reason") or payload.get("question") or event)
    )
    return (
        f"[watcher] event={event} task={task_id} owner={owner} age={age}: {detail}\n"
        f"{marker}\n"
        f"Ack after handling: first-mate wake ack {wake['wake_id']}"
    )


def _wake_already_in_thread(
    client: T3Client, thread_id: str, wake: dict[str, Any]
) -> bool:
    """Reconcile against live T3 activity items using Wake-ID so retries across fresh sessions never duplicate."""
    read = client.read_thread(thread_id, view="activity", limit=40, run_limit=2)
    marker = f"Wake-ID: {wake['wake_id']}"
    for item in read.get("items") or []:
        text = str(item.get("text") or item.get("message") or "")
        if marker in text:
            return True
    for msg in read.get("messages") or []:
        text = str(msg.get("text") or "")
        if marker in text:
            return True
    return False


def deliver_pending_wakes(
    ledger: TaskLedger,
    client: T3Client,
    role_threads: dict[str, str],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Send unsent durable wakes, reconciling thread receipts before retrying across sessions."""
    stamp = time.time() if now is None else now
    sent_ids: list[str] = []
    unconfirmed: list[str] = []
    skipped: list[str] = []
    for wake in ledger.pending_wakes():
        if wake.get("sent_at") is not None:
            continue
        if wake.get("kind") in ("report_ready", "verify_report") and wake.get("task_id"):
            t_cur = ledger.get_task(wake["task_id"])
            if t_cur:
                cur_rev = (t_cur.get("evidence") or {}).get("report_revision")
                wake_rev = (wake.get("payload") or {}).get("report_revision")
                superseded = bool(wake_rev and cur_rev and wake_rev != cur_rev)
                if t_cur.get("state") in ("verified", "delivered") or superseded:
                    ledger.ack_wake(wake["wake_id"], now=stamp)
                    skipped.append(wake["wake_id"])
                    continue
        target_thread = role_threads.get(wake["target_role"])
        if not target_thread:
            skipped.append(wake["wake_id"])
            continue
        try:
            if _wake_already_in_thread(client, target_thread, wake):
                ledger.mark_wake_sent(wake["wake_id"], now=stamp)
                sent_ids.append(wake["wake_id"])
                continue
            text = _format_wake_message(wake)
            client.send_message(
                target_thread,
                text,
                client_request_id=wake["client_request_id"],
                mode="queue",
            )
        except T3DeliveryUnconfirmedError:
            unconfirmed.append(wake["wake_id"])
            continue
        except T3UnreachableError:
            unconfirmed.append(wake["wake_id"])
            break
        ledger.mark_wake_sent(wake["wake_id"], now=stamp)
        sent_ids.append(wake["wake_id"])
    return {"sent": sent_ids, "unconfirmed": unconfirmed, "skipped": skipped}


def climb_question(
    ledger: TaskLedger,
    *,
    task_id: str,
    question: str,
    request_id: str | None = None,
    escalate_to_hub: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Record a worker question as ASK bound to request_id/thread_id and climb it up to hub."""
    stamp = time.time() if now is None else now
    task = ledger.get_task(task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id!r}")
    sender = task["owner_role"]
    parent = task["parent_role"]
    sender_level = int(task["depth"])
    parent_level = max(0, sender_level - 1)
    safe_q = sanitize_alert_text(question, max_len=500)
    q_body = f"{safe_q}" + (f"\nRequest-ID: {request_id}" if request_id else "")
    existing_path = list(task.get("ask_path") or [])
    already_at_parent = task["state"] == "question" and [sender, parent] in existing_path
    already_at_hub = task["state"] == "question" and [parent, "hub"] in existing_path
    parent_inc_key = f"ask:{task_id}:{request_id or 'q'}"
    hub_inc_key = f"ask-hub:{task_id}:{request_id or 'q'}"
    with ledger._connect() as conn:
        parent_wake_exists = (
            conn.execute(
                "SELECT 1 FROM wakes WHERE incident_key=? AND target_role=? LIMIT 1",
                (parent_inc_key, parent),
            ).fetchone()
            is not None
        )
        hub_wake_exists = (
            conn.execute(
                "SELECT 1 FROM wakes WHERE incident_key=? AND target_role='hub' LIMIT 1",
                (hub_inc_key,),
            ).fetchone()
            is not None
        )

    wakes: list[str] = []
    env_up = build_envelope(
        sender=sender,
        target=parent,
        sender_level=sender_level,
        target_level=parent_level,
        kind="ASK",
        task_id=task_id,
        body=q_body,
        revision=request_id or f"ask-{int(stamp)}",
        strict_adjacent=(sender_level - parent_level == 1),
    )
    if not already_at_parent:
        ledger.record_envelope(env_up, now=stamp)

    if not parent_wake_exists:
        parent_actions = [f'Answer: first-mate task answer {task_id} --body "<answer>"']
        if parent != "hub":
            parent_actions.append(
                f'Escalate: first-mate task ask {task_id} --escalate-to-hub --body "<question>"'
            )
        w_parent, _ = ledger.enqueue_wake(
            target_role=parent,
            incident_key=parent_inc_key,
            kind="worker_question",
            payload={
                "task_id": task_id,
                "question": safe_q,
                "request_id": request_id,
                "worker_thread_id": task.get("thread_id"),
                "ask_path": ledger.get_task(task_id)["ask_path"],
                "message": env_up.message + "\n" + "\n".join(parent_actions),
            },
            task_id=task_id,
            now=stamp,
        )
        wakes.append(w_parent["wake_id"])

    if escalate_to_hub and parent != "hub":
        hub_env = build_envelope(
            sender=parent,
            target="hub",
            sender_level=parent_level,
            target_level=0,
            kind="ASK",
            task_id=task_id,
            body=f"Escalated from {sender}: {q_body}",
            revision=f"hub-{request_id or int(stamp)}",
            strict_adjacent=(parent_level == 1),
        )
        if not already_at_hub:
            ledger.record_envelope(hub_env, now=stamp)
        if not hub_wake_exists:
            w_hub, _ = ledger.enqueue_wake(
                target_role="hub",
                incident_key=hub_inc_key,
                kind="worker_question",
                payload={
                    "task_id": task_id,
                    "owner": parent,
                    "worker": sender,
                    "question": safe_q,
                    "request_id": request_id,
                    "worker_thread_id": task.get("thread_id"),
                    "ask_path": ledger.get_task(task_id)["ask_path"],
                    "message": (
                        hub_env.message
                        + f'\nAnswer: first-mate task answer {task_id} --body "<answer>"'
                    ),
                },
                task_id=task_id,
                now=stamp,
            )
            wakes.append(w_hub["wake_id"])
    return {"task_id": task_id, "wakes": wakes, "request_id": request_id}


def _latest_ask_request_id(ledger: TaskLedger, task_id: str) -> str | None:
    """Return the Request-ID recorded on the latest ASK envelope for task_id, if any."""
    for env in reversed(ledger.list_envelopes(task_id)):
        if env.get("kind") == "ASK":
            for line in (env.get("body") or "").splitlines():
                if line.startswith("Request-ID: "):
                    return line.split("Request-ID: ", 1)[1].strip()
            return None
    return None


def _bound_question_binding(ledger: TaskLedger, task_id: str) -> tuple[str | None, str | None]:
    """Return (bound_request_id, bound_thread_id) from the open question wake for task_id."""
    for wake in reversed(ledger.pending_wakes()):
        if wake.get("task_id") == task_id and wake.get("kind") == "worker_question":
            payload = wake.get("payload") or {}
            return payload.get("request_id"), payload.get("worker_thread_id")
    for env in reversed(ledger.list_envelopes(task_id)):
        if env.get("kind") == "ASK":
            for line in (env.get("body") or "").splitlines():
                if line.startswith("Request-ID: "):
                    return line.split("Request-ID: ", 1)[1].strip(), None
            break
    return None, None


def route_answer(
    ledger: TaskLedger,
    client: T3Client,
    *,
    task_id: str,
    answer: str,
    request_id: str | None = None,
    answers_map: dict[str, Any] | None = None,
    role_threads: dict[str, str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Deliver an ANSWER to the exact bound worker/request first, then close the tracked ASK."""
    stamp = time.time() if now is None else now
    task = ledger.get_task(task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id!r}")
    if task["state"] not in ("question", "blocked"):
        raise LedgerError(f"task {task_id!r} has no open question (state={task['state']!r})")

    bound_req_id, bound_thread_id = _bound_question_binding(ledger, task_id)
    if bound_req_id is not None:
        if request_id is None:
            request_id = bound_req_id
        elif request_id != bound_req_id:
            raise LedgerError(
                f"request_id mismatch for {task_id!r}: open question is bound to {bound_req_id!r}, got {request_id!r}"
            )
    elif request_id is not None:
        raise LedgerError(
            f"untracked request_id {request_id!r}: task {task_id!r} has no open question bound to that request"
        )

    worker_thread = task.get("thread_id")
    if bound_thread_id and worker_thread and bound_thread_id != worker_thread:
        raise LedgerError(
            f"worker thread mismatch for {task_id!r}: question bound to {bound_thread_id!r}, current is {worker_thread!r}"
        )

    parent = task["parent_role"]
    owner = task["owner_role"]
    owner_level = int(task["depth"])
    parent_level = max(0, owner_level - 1)
    ask_path = list(task.get("ask_path") or [])

    hops_to_send: list[tuple[Any, str | None]] = []
    if len(ask_path) >= 2 and ask_path[-1] == [parent, "hub"]:
        env_hub_to_sm = build_envelope(
            sender="hub",
            target=parent,
            sender_level=0,
            target_level=parent_level,
            kind="ANSWER",
            task_id=task_id,
            body=answer,
            target_thread_id=(role_threads or {}).get(parent),
            revision=f"ans-hub-{request_id or int(stamp)}",
            strict_adjacent=(parent_level == 1),
        )
        hops_to_send.append((env_hub_to_sm, (role_threads or {}).get(parent)))

    env_to_worker = build_envelope(
        sender=parent,
        target=owner,
        sender_level=parent_level,
        target_level=owner_level,
        kind="ANSWER",
        task_id=task_id,
        body=answer,
        target_thread_id=worker_thread,
        revision=f"ans-worker-{request_id or int(stamp)}",
        strict_adjacent=(owner_level - parent_level == 1),
    )

    # Confirm T3 delivery BEFORE closing the tracked ASK in the ledger.
    if worker_thread:
        if request_id:
            client.respond_request(
                worker_thread, request_id, answers_map or {"answer": answer}
            )
        else:
            client.send_message(
                worker_thread,
                env_to_worker.message,
                client_request_id=env_to_worker.client_request_id,
                mode="auto",
            )

    delivered_legs: list[str] = []
    for hop_env, hop_thread in hops_to_send:
        if hop_thread:
            client.send_message(
                hop_thread,
                hop_env.message,
                client_request_id=hop_env.client_request_id,
                mode="auto",
            )
        ledger.record_envelope(hop_env, now=stamp)
        delivered_legs.append(f"{hop_env.sender}->{hop_env.target}")

    ledger.record_envelope(env_to_worker, now=stamp)
    delivered_legs.append(f"{parent}->{owner}")
    if request_id:
        ledger.clear_incident(f"question:{task_id}:{request_id}", now=stamp)
    return {
        "task_id": task_id,
        "legs": delivered_legs,
        "worker_thread_id": worker_thread,
        "request_id": request_id,
    }


def _clear_task_incidents(
    ledger: TaskLedger, task_id: str, *, state: str, now: float
) -> None:
    for inc in ledger.open_incidents():
        if inc.get("task_id") != task_id:
            continue
        if state == "assigned" and inc["incident_key"] == f"overdue-ack:{task_id}":
            continue
        ledger.clear_incident(inc["incident_key"], now=now)


def _thread_is_active(
    client: T3Client,
    thread_id: str | None,
    cache: dict[str, bool],
) -> bool:
    if not thread_id:
        return False
    if thread_id in cache:
        return cache[thread_id]
    try:
        snap = client.read_thread(thread_id, limit=2, run_limit=2)
        thread = snap.get("thread") or {}
        active = bool(thread.get("activeRunId")) or thread.get("status") == "running"
    except T3UnreachableError:
        active = False
    except Exception:
        active = False
    cache[thread_id] = active
    return active


def watch_cycle(
    ledger: TaskLedger,
    client: T3Client,
    role_threads: dict[str, str],
    *,
    opts: WatchOptions = WatchOptions(),
    plan_selector: PlanSelector = default_plan_selector,
    now: float | None = None,
) -> dict[str, Any]:
    """Run one deterministic, zero-token supervision cycle across all open tasks."""
    stamp = time.time() if now is None else now
    if is_paused(opts.pause_file):
        return {
            "status": "paused",
            "t3_reachable": True,
            "actions": [],
            "alerts": [],
            "wakes": {"sent": [], "unconfirmed": [], "skipped": []},
        }

    try:
        client.status()
    except T3UnreachableError as exc:
        return {
            "status": "unknown",
            "t3_reachable": False,
            "reason": str(exc),
            "actions": [],
            "alerts": [],
            "wakes": {"sent": [], "unconfirmed": [], "skipped": []},
        }

    actions: list[dict[str, Any]] = []
    alerts: list[str] = []
    active_cache: dict[str, bool] = {}
    grouped_alerts: dict[tuple[str, str], list[dict[str, Any]]] = {}
    rec_opts = RecoveryOptions(
        auto_continue=(not opts.report_only and opts.auto_continue),
        auto_plan_switch=(not opts.report_only and opts.auto_plan_switch),
        auto_replace=(not opts.report_only and opts.auto_replace),
        stuck_after_secs=opts.stuck_after_secs,
    )

    for task in ledger.list_tasks(include_terminal=False):
        tid = task["task_id"]
        state = task["state"]
        owner = task["owner_role"]
        age_secs = max(0.0, stamp - float(task["last_event_at"]))
        age_str = _format_age(age_secs)

        if state == "assigned" and age_secs >= opts.ack_timeout_secs:
            owner_active = _thread_is_active(
                client, role_threads.get(owner), active_cache
            ) or _thread_is_active(client, task.get("thread_id"), active_cache)
            if not owner_active:
                inc_key = f"overdue-ack:{tid}"
                detail_msg = (
                    f"event=overdue_ack task={tid} owner={owner} age={age_str}: "
                    f"assigned for {age_str} without ACK"
                )
                _, should_notify = ledger.record_incident(
                    inc_key,
                    kind="overdue_ack",
                    detail=detail_msg,
                    task_id=tid,
                    now=stamp,
                )
                if should_notify:
                    grouped_alerts.setdefault((task["parent_role"], owner), []).append(
                        {
                            "incident_key": inc_key,
                            "event": "overdue_ack",
                            "kind": "overdue_ack",
                            "task_id": tid,
                            "owner": owner,
                            "age": age_str,
                            "age_secs": int(age_secs),
                            "detail": f"assigned for {age_str} without ACK",
                        }
                    )
                    alerts.append(inc_key)
                continue

        if state == "reported" and age_secs >= opts.review_reminder_secs:
            parent_active = _thread_is_active(
                client, role_threads.get(task["parent_role"]), active_cache
            )
            if not parent_active:
                inc_key = f"verify-reported:{tid}"
                detail_msg = (
                    f"event=unverified_report task={tid} owner={owner} age={age_str}: "
                    "reported DONE and waiting for parent verification"
                )
                _, should_notify = ledger.record_incident(
                    inc_key,
                    kind="unverified_report",
                    detail=detail_msg,
                    task_id=tid,
                    now=stamp,
                )
                if should_notify:
                    grouped_alerts.setdefault((task["parent_role"], owner), []).append(
                        {
                            "incident_key": inc_key,
                            "event": "unverified_report",
                            "kind": "verify_report",
                            "task_id": tid,
                            "owner": owner,
                            "age": age_str,
                            "age_secs": int(age_secs),
                            "detail": "reported DONE and waiting for parent verification",
                        }
                    )
                    alerts.append(inc_key)
                continue
            continue

        thread_id = task.get("thread_id")
        if not thread_id or state in ("reported", "verified", "blocked"):
            continue

        try:
            snapshot = client.read_thread(thread_id, view="activity", limit=32, run_limit=2)
            pending = client.pending_requests(thread_id)
        except T3UnreachableError:
            actions.append({"task_id": tid, "action": "unknown", "reason": "T3 unreadable mid-cycle"})
            continue

        err_class, detail = classify_worker_state(
            task=task,
            snapshot=snapshot,
            pending=pending,
            now=stamp,
            stuck_after_secs=opts.stuck_after_secs,
            has_open_children=task_has_open_children(ledger, task),
        )
        if err_class == "healthy":
            _clear_task_incidents(ledger, tid, state=state, now=stamp)
            if state == "question":
                bound_req_id, _ = _bound_question_binding(ledger, tid)
                if bound_req_id is not None:
                    ledger.set_state(tid, "active", now=stamp)
            continue

        if err_class == "waiting_human_question":
            questions = pending.get("questions") or []
            q0 = questions[0] if questions else {}
            req_id = q0.get("requestId")
            inc_key = f"question:{tid}:{req_id or 'q'}"
            safe_q_detail = (
                f"event=worker_question task={tid} owner={owner} age={age_str}: "
                f"{sanitize_alert_text(detail)}"
            )
            _, should_notify = ledger.record_incident(
                inc_key,
                kind="worker_question",
                detail=safe_q_detail,
                task_id=tid,
                now=stamp,
            )
            if should_notify:
                if task.get("ask_path"):
                    latest_req = _latest_ask_request_id(ledger, tid)
                    if latest_req is None:
                        latest_req, _ = _bound_question_binding(ledger, tid)
                    if latest_req != req_id:
                        ledger.set_state(tid, "active", now=stamp)
                climb_question(
                    ledger,
                    task_id=tid,
                    question=str(q0.get("question") or detail),
                    request_id=req_id,
                    escalate_to_hub=True,
                    now=stamp,
                )
                ledger.mark_incident_notified(inc_key, now=stamp)
                alerts.append(inc_key)
            actions.append({"task_id": tid, "action": "question_escalated", "request_id": req_id})
            continue

        if err_class == "waiting_human_approval":
            appr_sig = ",".join(sorted(str(a) for a in (pending.get("approvals") or []))) or str(
                pending.get("approvalCount", 1)
            )
            inc_key = f"approval:{tid}:{appr_sig}"
            safe_appr = sanitize_alert_text(detail)
            _, should_notify = ledger.record_incident(
                inc_key,
                kind="human_approval",
                detail=f"event=human_approval task={tid} owner={owner} age={age_str}: {safe_appr}",
                task_id=tid,
                now=stamp,
            )
            if should_notify:
                grouped_alerts.setdefault(("hub", owner), []).append(
                    {
                        "incident_key": inc_key,
                        "event": "human_approval",
                        "kind": "human_approval",
                        "task_id": tid,
                        "owner": owner,
                        "age": age_str,
                        "age_secs": int(age_secs),
                        "detail": f"awaits human permission approval in T3 Code ({safe_appr})",
                    }
                )
                alerts.append(inc_key)
            actions.append({"task_id": tid, "action": "waiting_human_approval"})
            continue

        if not opts.report_only:
            res = recover_task(
                ledger,
                client,
                tid,
                plan_selector=plan_selector,
                opts=rec_opts,
                apply=True,
                now=stamp,
            )
            actions.append(res)
            if res["action"] in ("escalated_blocked", "stop_unproven", "interrupt_unconfirmed"):
                alerts.append(f"{res['action']}:{tid}")
        else:
            run_id = (snapshot.get("thread") or {}).get("latestRunId") or "no-run"
            inc_key = f"worker:{tid}:{err_class}:{run_id}"
            safe_detail = sanitize_alert_text(detail)
            _, should_notify = ledger.record_incident(
                inc_key,
                kind=err_class,
                detail=f"event=worker_{err_class} task={tid} owner={owner} age={age_str}: {safe_detail}",
                task_id=tid,
                now=stamp,
            )
            if should_notify:
                grouped_alerts.setdefault((task["parent_role"], owner), []).append(
                    {
                        "incident_key": inc_key,
                        "event": f"worker_{err_class}",
                        "kind": f"worker_{err_class}",
                        "task_id": tid,
                        "owner": owner,
                        "age": age_str,
                        "age_secs": int(age_secs),
                        "error_class": err_class,
                        "detail": safe_detail,
                    }
                )
                alerts.append(inc_key)
            actions.append({"task_id": tid, "action": "reported_only", "error_class": err_class})

    for (target_role, owner_role), items in grouped_alerts.items():
        if len(items) == 1:
            it = items[0]
            ledger.enqueue_wake(
                target_role=target_role,
                incident_key=it["incident_key"],
                kind=it["kind"],
                payload=it,
                task_id=it["task_id"],
                now=stamp,
            )
        else:
            group_key = f"owner-group:{target_role}:{owner_role}:" + ",".join(
                sorted(i["incident_key"] for i in items)
            )
            ledger.enqueue_wake(
                target_role=target_role,
                incident_key=group_key,
                kind="owner_alerts",
                payload={"owner": owner_role, "items": items},
                task_id=items[0]["task_id"],
                now=stamp,
            )
        for it in items:
            ledger.mark_incident_notified(it["incident_key"], now=stamp)

    wake_res = (
        deliver_pending_wakes(ledger, client, role_threads, now=stamp)
        if opts.deliver_wakes
        else {"sent": [], "unconfirmed": [], "skipped": []}
    )
    return {
        "status": "ok",
        "t3_reachable": True,
        "actions": actions,
        "alerts": alerts,
        "wakes": wake_res,
    }
