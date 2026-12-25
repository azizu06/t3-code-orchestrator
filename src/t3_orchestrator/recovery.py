"""Bounded, idempotent recovery ladder for failed, stuck, or quota-blocked workers."""
from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Any, Callable, Optional

from t3_orchestrator.contracts import validate_contract
from t3_orchestrator.ledger import TaskLedger
from t3_orchestrator.protocol import build_envelope
from t3_orchestrator.t3_client import (
    T3Client,
    T3DeliveryUnconfirmedError,
    T3RefusedError,
    T3UnreachableError,
)

QUOTA_RE = re.compile(
    r"(quota|rate[- ]?limit|usage limit|429|credit[s ]+exhaust|out of credits|insufficient_quota|capacity limit)",
    re.I,
)
TRANSIENT_RE = re.compile(
    r"(timeout|timed out|502|503|504|500|bad gateway|service unavailable|connection reset|econnreset|etimedout|overloaded|temporarily unavailable|network error)",
    re.I,
)
CRASH_RE = re.compile(
    r"(sigkill|sigterm|sigsegv|killed|crashed|oom|out of memory|process exited unexpectedly|server restarted|interrupted|cancelled)",
    re.I,
)
TERMINAL_RUN_STATES = ("idle", "completed", "failed", "cancelled", "interrupted", "rolled_back")


@dataclass(frozen=True)
class RecoveryOptions:
    auto_continue: bool = False
    auto_plan_switch: bool = False
    auto_replace: bool = False
    stuck_after_secs: float = 1800.0
    stop_wait_ms: int = 10000


PlanSelector = Callable[[dict[str, Any], list[dict[str, Any]]], Optional[dict[str, Any]]]


def default_plan_selector(
    current_selection: dict[str, Any] | None,
    providers: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Pick the next usable provider/model from T3's live catalog that differs from current."""
    cur_instance = (current_selection or {}).get("instanceId")
    cur_model = (current_selection or {}).get("model")
    for prov in providers:
        if prov.get("constraints"):
            continue
        inst = prov.get("providerInstanceId")
        if not inst or inst == cur_instance:
            continue
        models = prov.get("models") or []
        if not models:
            continue
        model = models[0]
        model_id = model.get("id")
        if not model_id or (inst == cur_instance and model_id == cur_model):
            continue
        options = []
        for opt in model.get("options") or []:
            values = opt.get("values") or opt.get("options") or []
            ids = [v["id"] if isinstance(v, dict) else v for v in values]
            if "medium" in ids:
                options.append({"id": opt["id"], "value": "medium"})
                break
        selection: dict[str, Any] = {"instanceId": inst, "model": model_id}
        if options:
            selection["options"] = options
        return selection
    return None


def classify_worker_state(
    *,
    task: dict[str, Any],
    snapshot: dict[str, Any],
    pending: dict[str, Any],
    now: float,
    stuck_after_secs: float = 1800.0,
) -> tuple[str, str]:
    """Classify a worker thread's live state into a recovery category and detail string."""
    thread = snapshot.get("thread") or {}
    recent_runs = snapshot.get("recentRuns") or []
    items = snapshot.get("items") or []
    latest_run = recent_runs[0] if recent_runs else None

    questions = pending.get("questions") or []
    approval_count = int(pending.get("approvalCount") or 0)
    if questions:
        q_text = "; ".join(
            str(q.get("question") or q.get("requestId") or "question") for q in questions
        )
        return "waiting_human_question", q_text
    if approval_count > 0 or int(thread.get("pendingRequestCount") or 0) > 0:
        return "waiting_human_approval", f"{max(approval_count, 1)} pending approval(s) in T3 UI"

    status = str(thread.get("status") or "idle")
    errors = []
    if latest_run and latest_run.get("error"):
        errors.append(str(latest_run["error"]))
    for item in items:
        if item.get("type") == "error" and item.get("text"):
            if latest_run is None or item.get("runId") in (None, latest_run.get("runId")):
                errors.append(str(item["text"]))
    error_text = "\n".join(errors).strip()

    if status == "running":
        started_at = (latest_run or {}).get("startedAt")
        if isinstance(started_at, (int, float)) and now - float(started_at) >= stuck_after_secs:
            return "stuck", f"run {thread.get('activeRunId') or 'active'} running for {int(now - started_at)}s"
        return "healthy", ""

    if status in ("failed", "interrupted", "cancelled", "rolled_back") or error_text:
        if QUOTA_RE.search(error_text):
            return "quota", error_text or f"quota exhausted ({status})"
        if TRANSIENT_RE.search(error_text):
            return "transient", error_text or f"transient error ({status})"
        if status in ("interrupted", "cancelled", "rolled_back") or CRASH_RE.search(error_text):
            return "crashed", error_text or f"worker run {status}"
        return "task_failure", error_text or f"worker run {status}"

    if status in ("completed", "idle") and task["state"] in ("assigned", "active"):
        if thread.get("latestRunId"):
            return "finished_unreported", f"run {thread.get('latestRunId')} ended without DONE report"

    return "healthy", ""


def _escalate_blocked(
    ledger: TaskLedger,
    task: dict[str, Any],
    *,
    reason: str,
    recommendation: str,
    now: float,
) -> dict[str, Any]:
    task_id = task["task_id"]
    body = (
        f"Recovery stopped for {task_id}: {reason}\n"
        f"Worktree preserved: {task.get('worktree_path') or 'none'}\n"
        f"Attempts: {task['attempts']}/{task['max_retries']}\n"
        f"Recommendation: {recommendation}"
    )
    sender = task["owner_role"]
    target = task["parent_role"]
    sender_level = int(task["depth"])
    target_level = max(0, sender_level - 1)
    env = build_envelope(
        sender=sender,
        target=target,
        sender_level=sender_level,
        target_level=target_level,
        kind="BLOCKED",
        task_id=task_id,
        body=body,
        revision=f"blocked-{task['attempts']}",
        strict_adjacent=(sender_level - target_level == 1),
    )
    ledger.record_envelope(env, now=now)

    # Enqueue durable wake to parent, and also climb to hub if parent is a Second Mate.
    wakes = []
    w1, _ = ledger.enqueue_wake(
        target_role=target,
        incident_key=f"blocked:{task_id}:a{task['attempts']}",
        kind="task_blocked",
        payload={"task_id": task_id, "reason": reason, "recommendation": recommendation, "message": env.message},
        task_id=task_id,
        now=now,
    )
    wakes.append(w1["wake_id"])
    if target != "hub":
        w2, _ = ledger.enqueue_wake(
            target_role="hub",
            incident_key=f"blocked-hub:{task_id}:a{task['attempts']}",
            kind="task_blocked",
            payload={
                "task_id": task_id,
                "owner": target,
                "reason": reason,
                "recommendation": recommendation,
                "message": f"[{target}] BLOCKED: [id={task_id}] {body}",
            },
            task_id=task_id,
            now=now,
        )
        wakes.append(w2["wake_id"])
    return {
        "task_id": task_id,
        "action": "escalated_blocked",
        "reason": reason,
        "recommendation": recommendation,
        "wakes": wakes,
    }


def _prove_stopped_and_archive(
    client: T3Client, thread_id: str, *, wait_ms: int = 10000
) -> bool:
    """Prove old run is stopped and thread is archived before replacing a worker."""
    snap = client.read_thread(thread_id, limit=4, run_limit=2)
    thread = snap.get("thread") or {}
    active_run = thread.get("activeRunId")
    if active_run:
        client.interrupt_thread(thread_id, run_id=active_run)
        waited = client.wait_thread(thread_id, run_id=active_run, timeout_ms=wait_ms)
        if waited.get("timedOut") or waited.get("status") not in TERMINAL_RUN_STATES:
            return False
    client.organize_thread(thread_id, "archive")
    verify = client.read_thread(thread_id, limit=2, run_limit=1)
    vthread = verify.get("thread") or {}
    return vthread.get("archived") is True and vthread.get("activeRunId") is None


def _replace_worker(
    ledger: TaskLedger,
    client: T3Client,
    task: dict[str, Any],
    *,
    attempt: dict[str, Any],
    selection: dict[str, Any],
    error_class: str,
    detail: str,
    now: float,
    wait_ms: int,
) -> dict[str, Any]:
    old_thread = task["thread_id"]
    if not _prove_stopped_and_archive(client, old_thread, wait_ms=wait_ms):
        ledger.finish_attempt(
            task["task_id"],
            attempt["attempt_no"],
            "failed",
            error_class="stop_unproven",
            error_detail="could not prove old worker stopped before replacement",
            now=now,
        )
        return {
            "task_id": task["task_id"],
            "action": "stop_unproven",
            "reason": "old run did not reach a proven stopped + archived state",
        }

    contract = validate_contract(task["contract"], depth=int(task["depth"]))
    ws: dict[str, Any]
    if task.get("worktree_path"):
        ws = {"type": "existing_worktree", "worktreePath": task["worktree_path"]}
        if task.get("branch"):
            ws["branch"] = task["branch"]
    else:
        ws = {"type": "root"}

    progress_note = (
        f"Replacement worker for task {task['task_id']} (attempt {attempt['attempt_no']}).\n"
        f"Prior thread {old_thread} stopped after {error_class}: {detail}.\n"
        f"Preserve existing uncommitted work and commits in this workspace.\n"
        f"Goal: {contract.goal}\n"
        f"Done when: {', '.join(c.value for c in contract.done_when)}\n"
        f"Report DONE with an Evidence: line once checks pass."
    )
    old_snap = client.read_thread(old_thread, limit=1, run_limit=1)
    project_id = (old_snap.get("thread") or {}).get("projectId")
    payload: dict[str, Any] = {
        "title": f"{task['owner_role']} · {task['task_id']}",
        "modelSelection": selection,
        "runtimeMode": "full-access",
        "workspaceStrategy": ws,
        "message": progress_note,
        "clientRequestId": attempt["request_id"],
        "_meta": {
            "task_id": task["task_id"],
            "depth": int(task["depth"]),
            "contract": contract.to_dict(),
        },
    }
    if project_id:
        payload["projectId"] = project_id

    try:
        launched = client.launch_thread(payload)
    except T3DeliveryUnconfirmedError as exc:
        return {
            "task_id": task["task_id"],
            "action": "launch_unconfirmed",
            "attempt_no": attempt["attempt_no"],
            "request_id": attempt["request_id"],
            "reason": str(exc),
        }
    new_thread = launched["threadId"]
    new_run = launched.get("runId")
    ledger.bind_thread(
        task["task_id"],
        thread_id=new_thread,
        run_id=new_run,
        worktree_path=task.get("worktree_path") or launched.get("worktreePath"),
        branch=task.get("branch") or launched.get("branch"),
        provider_instance=selection["instanceId"],
        model=selection["model"],
        now=now,
    )
    ledger.finish_attempt(
        task["task_id"],
        attempt["attempt_no"],
        "started",
        run_id=new_run,
        thread_id=new_thread,
        provider_instance=selection["instanceId"],
        model=selection["model"],
        error_class=error_class,
        error_detail=detail,
        now=now,
    )
    ledger.set_state(task["task_id"], "active", error_class=error_class, error_detail=detail, now=now)
    return {
        "task_id": task["task_id"],
        "action": "replaced",
        "old_thread_id": old_thread,
        "thread_id": new_thread,
        "run_id": new_run,
        "attempt_no": attempt["attempt_no"],
        "request_id": attempt["request_id"],
        "model_selection": selection,
    }


def recover_task(
    ledger: TaskLedger,
    client: T3Client,
    task_id: str,
    *,
    plan_selector: PlanSelector = default_plan_selector,
    opts: RecoveryOptions = RecoveryOptions(),
    apply: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Run the bounded, idempotent recovery ladder for one task."""
    stamp = time.time() if now is None else now
    task = ledger.get_task(task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id!r}")
    thread_id = task.get("thread_id")
    if not thread_id:
        return {"task_id": task_id, "action": "noop", "reason": "task has no bound thread"}

    try:
        snapshot = client.read_thread(thread_id, view="activity", limit=32, run_limit=2)
        pending = client.pending_requests(thread_id)
    except T3UnreachableError as exc:
        return {
            "task_id": task_id,
            "action": "unknown",
            "error_class": "unknown",
            "reason": f"T3 unreachable ({exc}); never restarting or declaring dead",
        }

    error_class, detail = classify_worker_state(
        task=task,
        snapshot=snapshot,
        pending=pending,
        now=stamp,
        stuck_after_secs=opts.stuck_after_secs,
    )
    if error_class == "healthy":
        return {"task_id": task_id, "action": "healthy", "error_class": "healthy"}

    # Hard stop 1: waiting on a person is never a failure.
    if error_class in ("waiting_human_question", "waiting_human_approval"):
        return {
            "task_id": task_id,
            "action": error_class,
            "error_class": error_class,
            "detail": detail,
            "questions": pending.get("questions") or [],
            "approval_count": int(pending.get("approvalCount") or 0),
        }

    # Hard stop 2: effects: external is NEVER restarted automatically.
    contract = validate_contract(task["contract"], depth=int(task["depth"]))
    if contract.effects == "external":
        if not apply:
            return {
                "task_id": task_id,
                "action": "refuse_external_auto_restart",
                "error_class": error_class,
                "detail": detail,
            }
        return _escalate_blocked(
            ledger,
            task,
            reason=f"external-effect task failed ({error_class}: {detail}); automatic restart forbidden",
            recommendation="Inspect external side effects first, then manually continue or close the task.",
            now=stamp,
        )

    # Step 5: Retry limit reached -> escalate BLOCKED with evidence and recommendation.
    if int(task["attempts"]) >= int(task["max_retries"]):
        if not apply:
            return {
                "task_id": task_id,
                "action": "would_escalate_blocked",
                "error_class": error_class,
                "detail": detail,
                "attempts": task["attempts"],
                "max_retries": task["max_retries"],
            }
        return _escalate_blocked(
            ledger,
            task,
            reason=f"retry limit reached ({task['attempts']}/{task['max_retries']}) after {error_class}: {detail}",
            recommendation="Inspect the thread transcript and preserved worktree, then steer manually or split the task.",
            now=stamp,
        )

    thread = snapshot.get("thread") or {}
    current_selection = thread.get("modelSelection")

    # Step 3: Quota -> switch plan on the same thread; if refused, Step 4 replace.
    if error_class == "quota":
        if not apply or not opts.auto_plan_switch:
            return {
                "task_id": task_id,
                "action": "would_switch_plan",
                "error_class": error_class,
                "detail": detail,
            }
        try:
            caps = client.capabilities()
        except T3UnreachableError as exc:
            return {"task_id": task_id, "action": "unknown", "reason": str(exc)}
        next_sel = plan_selector(current_selection, caps.get("providers") or [])
        if next_sel is None:
            return _escalate_blocked(
                ledger,
                task,
                reason=f"quota exhausted ({detail}) and no other eligible plan is available",
                recommendation="Wait for quota reset or enable another provider plan, then continue the thread.",
                now=stamp,
            )
        attempt = ledger.reserve_attempt(
            task_id,
            "switch_plan",
            provider_instance=next_sel["instanceId"],
            model=next_sel["model"],
            thread_id=thread_id,
            now=stamp,
        )
        try:
            client.configure_thread(thread_id, next_sel)
        except T3RefusedError:
            if not opts.auto_replace:
                ledger.finish_attempt(
                    task_id,
                    attempt["attempt_no"],
                    "failed",
                    error_class="configure_refused",
                    error_detail="T3 refused model switch and auto_replace is off",
                    now=stamp,
                )
                return _escalate_blocked(
                    ledger,
                    task,
                    reason="T3 refused in-place plan switch and automatic replacement is disabled",
                    recommendation="Enable auto_replace or launch a replacement worker in the same worktree.",
                    now=stamp,
                )
            return _replace_worker(
                ledger,
                client,
                task,
                attempt=attempt,
                selection=next_sel,
                error_class=error_class,
                detail=detail,
                now=stamp,
                wait_ms=opts.stop_wait_ms,
            )

        msg = (
            f"Switched to {next_sel['instanceId']}/{next_sel['model']} after quota error on {task_id}. "
            f"Continue from your existing work and report DONE with an Evidence: line."
        )
        try:
            sent = client.send_message(
                thread_id, msg, client_request_id=attempt["request_id"], mode="auto"
            )
        except T3DeliveryUnconfirmedError as exc:
            return {
                "task_id": task_id,
                "action": "delivery_unconfirmed",
                "attempt_no": attempt["attempt_no"],
                "request_id": attempt["request_id"],
                "reason": str(exc),
            }
        ledger.bind_thread(
            task_id,
            thread_id=thread_id,
            run_id=sent.get("runId"),
            provider_instance=next_sel["instanceId"],
            model=next_sel["model"],
            now=stamp,
        )
        ledger.finish_attempt(
            task_id,
            attempt["attempt_no"],
            "started",
            run_id=sent.get("runId"),
            thread_id=thread_id,
            provider_instance=next_sel["instanceId"],
            model=next_sel["model"],
            error_class=error_class,
            error_detail=detail,
            now=stamp,
        )
        ledger.set_state(task_id, "active", error_class=error_class, error_detail=detail, now=stamp)
        return {
            "task_id": task_id,
            "action": "switched_plan",
            "thread_id": thread_id,
            "run_id": sent.get("runId"),
            "attempt_no": attempt["attempt_no"],
            "request_id": attempt["request_id"],
            "model_selection": next_sel,
        }

    # Step 2: Continue the same thread (preserving conversation and worktree).
    if not apply or not opts.auto_continue:
        return {
            "task_id": task_id,
            "action": "would_continue",
            "error_class": error_class,
            "detail": detail,
        }

    if error_class == "stuck" and thread.get("activeRunId"):
        client.interrupt_thread(thread_id, run_id=thread["activeRunId"])
        waited = client.wait_thread(
            thread_id, run_id=thread["activeRunId"], timeout_ms=opts.stop_wait_ms
        )
        if waited.get("timedOut") or waited.get("status") not in TERMINAL_RUN_STATES:
            return {
                "task_id": task_id,
                "action": "interrupt_unconfirmed",
                "error_class": error_class,
                "detail": "stuck run did not stop within bound",
            }

    attempt = ledger.reserve_attempt(
        task_id, "continue", thread_id=thread_id, now=stamp
    )
    if error_class == "finished_unreported":
        prompt = (
            f"Your run for task {task_id} ended without a DONE report. "
            f"Verify your checks and send DONE with an Evidence: line, or BLOCKED if stuck."
        )
    else:
        prompt = (
            f"Continuing task {task_id} (attempt {attempt['attempt_no']} of {task['max_retries']}) "
            f"after {error_class}: {detail}. Keep your existing worktree changes, finish the contract, "
            f"and report DONE with an Evidence: line."
        )
    try:
        sent = client.send_message(
            thread_id, prompt, client_request_id=attempt["request_id"], mode="auto"
        )
    except T3DeliveryUnconfirmedError as exc:
        return {
            "task_id": task_id,
            "action": "delivery_unconfirmed",
            "attempt_no": attempt["attempt_no"],
            "request_id": attempt["request_id"],
            "reason": str(exc),
        }
    except T3RefusedError as exc:
        # Thread cannot be continued (e.g., archived/broken): fall through to Step 4 if opted in.
        if opts.auto_replace and current_selection:
            return _replace_worker(
                ledger,
                client,
                task,
                attempt=attempt,
                selection=current_selection,
                error_class=error_class,
                detail=f"{detail}; continue refused: {exc}",
                now=stamp,
                wait_ms=opts.stop_wait_ms,
            )
        ledger.finish_attempt(
            task_id,
            attempt["attempt_no"],
            "failed",
            error_class=error_class,
            error_detail=str(exc),
            now=stamp,
        )
        return _escalate_blocked(
            ledger,
            task,
            reason=f"continue refused ({exc})",
            recommendation="Inspect the thread and launch a replacement worker in the same worktree.",
            now=stamp,
        )

    ledger.bind_thread(task_id, thread_id=thread_id, run_id=sent.get("runId"), now=stamp)
    ledger.finish_attempt(
        task_id,
        attempt["attempt_no"],
        "started",
        run_id=sent.get("runId"),
        thread_id=thread_id,
        error_class=error_class,
        error_detail=detail,
        now=stamp,
    )
    ledger.set_state(task_id, "active", error_class=error_class, error_detail=detail, now=stamp)
    return {
        "task_id": task_id,
        "action": "continued",
        "thread_id": thread_id,
        "run_id": sent.get("runId"),
        "attempt_no": attempt["attempt_no"],
        "request_id": attempt["request_id"],
    }
