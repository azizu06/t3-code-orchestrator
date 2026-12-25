"""Deterministic zero-token watcher, crash-safe wake delivery, and question routing."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from typing import Any

from t3_orchestrator.config import is_paused
from t3_orchestrator.ledger import TaskLedger
from t3_orchestrator.protocol import build_envelope
from t3_orchestrator.recovery import (
    PlanSelector,
    RecoveryOptions,
    classify_worker_state,
    default_plan_selector,
    recover_task,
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


def _format_wake_message(wake: dict[str, Any]) -> str:
    payload = wake["payload"]
    if isinstance(payload.get("message"), str) and payload["message"].strip():
        return payload["message"]
    kind = wake["kind"]
    task_id = wake.get("task_id") or "fleet"
    detail = payload.get("detail") or payload.get("reason") or payload.get("question") or kind
    return f"[watcher] {kind} [id={task_id}]: {detail}\nAck after handling: first-mate wake ack {wake['wake_id']}"


def deliver_pending_wakes(
    ledger: TaskLedger,
    client: T3Client,
    role_threads: dict[str, str],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Send unsent durable wakes using their persisted clientRequestId so retries never duplicate."""
    stamp = time.time() if now is None else now
    sent_ids: list[str] = []
    unconfirmed: list[str] = []
    skipped: list[str] = []
    for wake in ledger.pending_wakes():
        if wake.get("sent_at") is not None:
            continue
        target_thread = role_threads.get(wake["target_role"])
        if not target_thread:
            skipped.append(wake["wake_id"])
            continue
        text = _format_wake_message(wake)
        try:
            client.send_message(
                target_thread,
                text,
                client_request_id=wake["client_request_id"],
                mode="queue",
            )
        except T3DeliveryUnconfirmedError:
            # Leave sent_at NULL so next cycle retries with the EXACT same client_request_id.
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
    """Record a worker question as ASK and climb it up to hub with the same task_id."""
    stamp = time.time() if now is None else now
    task = ledger.get_task(task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id!r}")
    sender = task["owner_role"]
    parent = task["parent_role"]
    sender_level = int(task["depth"])
    parent_level = max(0, sender_level - 1)
    q_body = f"{question}" + (f"\nRequest-ID: {request_id}" if request_id else "")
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
    ledger.record_envelope(env_up, now=stamp)

    wakes: list[str] = []
    inc_key = f"ask:{task_id}:{request_id or 'q'}"
    w_parent, _ = ledger.enqueue_wake(
        target_role=parent,
        incident_key=inc_key,
        kind="worker_question",
        payload={
            "task_id": task_id,
            "question": question,
            "request_id": request_id,
            "worker_thread_id": task.get("thread_id"),
            "message": env_up.message,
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
        ledger.record_envelope(hub_env, now=stamp)
        w_hub, _ = ledger.enqueue_wake(
            target_role="hub",
            incident_key=f"ask-hub:{task_id}:{request_id or 'q'}",
            kind="worker_question",
            payload={
                "task_id": task_id,
                "owner": parent,
                "worker": sender,
                "question": question,
                "request_id": request_id,
                "worker_thread_id": task.get("thread_id"),
                "message": hub_env.message,
            },
            task_id=task_id,
            now=stamp,
        )
        wakes.append(w_hub["wake_id"])
    return {"task_id": task_id, "wakes": wakes, "request_id": request_id}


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
    """Route an ANSWER from First Mate down the exact path to the waiting worker."""
    stamp = time.time() if now is None else now
    task = ledger.get_task(task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id!r}")
    parent = task["parent_role"]
    owner = task["owner_role"]
    owner_level = int(task["depth"])
    parent_level = max(0, owner_level - 1)
    delivered_legs: list[str] = []

    if parent != "hub":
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
        ledger.record_envelope(env_hub_to_sm, now=stamp)
        if role_threads and parent in role_threads:
            client.send_message(
                role_threads[parent],
                env_hub_to_sm.message,
                client_request_id=env_hub_to_sm.client_request_id,
                mode="auto",
            )
        delivered_legs.append(f"hub->{parent}")

    env_to_worker = build_envelope(
        sender=parent,
        target=owner,
        sender_level=parent_level,
        target_level=owner_level,
        kind="ANSWER",
        task_id=task_id,
        body=answer,
        target_thread_id=task.get("thread_id"),
        revision=f"ans-worker-{request_id or int(stamp)}",
        strict_adjacent=(owner_level - parent_level == 1),
    )
    ledger.record_envelope(env_to_worker, now=stamp)

    worker_thread = task.get("thread_id")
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
    delivered_legs.append(f"{parent}->{owner}")
    return {"task_id": task_id, "legs": delivered_legs, "worker_thread_id": worker_thread}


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
    rec_opts = RecoveryOptions(
        auto_continue=(not opts.report_only and opts.auto_continue),
        auto_plan_switch=(not opts.report_only and opts.auto_plan_switch),
        auto_replace=(not opts.report_only and opts.auto_replace),
        stuck_after_secs=opts.stuck_after_secs,
    )

    for task in ledger.list_tasks(include_terminal=False):
        tid = task["task_id"]
        state = task["state"]

        # 1. Overdue ACK check
        if state == "assigned" and stamp - float(task["last_event_at"]) >= opts.ack_timeout_secs:
            inc_key = f"overdue-ack:{tid}"
            _, should_notify = ledger.record_incident(
                inc_key,
                kind="overdue_ack",
                detail=f"task {tid} assigned for {int(stamp - task['last_event_at'])}s without ACK",
                task_id=tid,
                now=stamp,
            )
            if should_notify:
                ledger.enqueue_wake(
                    target_role=task["parent_role"],
                    incident_key=inc_key,
                    kind="overdue_ack",
                    payload={"task_id": tid, "detail": f"No ACK from {task['owner_role']}"},
                    task_id=tid,
                    now=stamp,
                )
                ledger.mark_incident_notified(inc_key, now=stamp)
                alerts.append(inc_key)

        # 2. Reported DONE awaiting parent verification
        if state == "reported" and stamp - float(task["last_event_at"]) >= opts.review_reminder_secs:
            inc_key = f"verify-reported:{tid}"
            _, should_notify = ledger.record_incident(
                inc_key,
                kind="unverified_report",
                detail=f"task {tid} reported DONE; parent must verify before delivery",
                task_id=tid,
                now=stamp,
            )
            if should_notify:
                ledger.enqueue_wake(
                    target_role=task["parent_role"],
                    incident_key=inc_key,
                    kind="verify_report",
                    payload={"task_id": tid, "detail": "Verify reported evidence before reporting finished"},
                    task_id=tid,
                    now=stamp,
                )
                ledger.mark_incident_notified(inc_key, now=stamp)
                alerts.append(inc_key)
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
        )
        if err_class == "healthy":
            ledger.clear_incident(f"worker:{tid}", now=stamp)
            continue

        if err_class == "waiting_human_question":
            questions = pending.get("questions") or []
            q0 = questions[0] if questions else {}
            req_id = q0.get("requestId")
            inc_key = f"question:{tid}:{req_id or 'q'}"
            _, should_notify = ledger.record_incident(
                inc_key, kind="worker_question", detail=detail, task_id=tid, now=stamp
            )
            if should_notify:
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
            inc_key = f"approval:{tid}:{pending.get('approvalCount', 1)}"
            _, should_notify = ledger.record_incident(
                inc_key, kind="human_approval", detail=detail, task_id=tid, now=stamp
            )
            if should_notify:
                ledger.enqueue_wake(
                    target_role="hub",
                    incident_key=inc_key,
                    kind="human_approval",
                    payload={
                        "task_id": tid,
                        "detail": f"Task {tid} awaits human permission approval in T3 Code ({detail})",
                    },
                    task_id=tid,
                    now=stamp,
                )
                ledger.mark_incident_notified(inc_key, now=stamp)
                alerts.append(inc_key)
            actions.append({"task_id": tid, "action": "waiting_human_approval"})
            continue

        # Actionable failure / quota / stuck / finished_unreported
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
            inc_key = f"worker:{tid}:{err_class}"
            _, should_notify = ledger.record_incident(
                inc_key, kind=err_class, detail=detail, task_id=tid, now=stamp
            )
            if should_notify:
                ledger.enqueue_wake(
                    target_role=task["parent_role"],
                    incident_key=inc_key,
                    kind=f"worker_{err_class}",
                    payload={"task_id": tid, "error_class": err_class, "detail": detail},
                    task_id=tid,
                    now=stamp,
                )
                ledger.mark_incident_notified(inc_key, now=stamp)
                alerts.append(inc_key)
            actions.append({"task_id": tid, "action": "reported_only", "error_class": err_class})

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
