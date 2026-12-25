"""Bounded, idempotent recovery ladder for failed, stuck, or quota-blocked workers."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
from typing import Any, Callable, Optional

from t3_orchestrator import ownership, route as agent_route
from t3_orchestrator.config import config_dir
from t3_orchestrator.contracts import TaskContract, validate_contract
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
SECRET_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9._-]+|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|token=[A-Za-z0-9._-]+)",
    re.I,
)
ABS_PATH_RE = re.compile(r"/(?:Users|home|private|var|tmp|opt|etc)/[^\s\"'`,;)]+")
TERMINAL_RUN_STATES = ("idle", "completed", "failed", "cancelled", "interrupted", "rolled_back")


@dataclass(frozen=True)
class RecoveryOptions:
    auto_continue: bool = False
    auto_plan_switch: bool = False
    auto_replace: bool = False
    stuck_after_secs: float = 1800.0
    stop_wait_ms: int = 10000


PlanSelector = Callable[[dict[str, Any], list[dict[str, Any]]], Optional[dict[str, Any]]]


def sanitize_alert_text(text: str, *, max_len: int = 240) -> str:
    """Strip credentials, local absolute paths, and excessive raw provider error text."""
    cleaned = SECRET_RE.sub("[redacted]", text or "")
    cleaned = ABS_PATH_RE.sub("<path>", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned


TIER_RANK = {"easy": 0, "medium": 1, "hard": 2, "top": 3}
EFFORT_RANK = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "max": 4, "ultra": 5, "ultrathink": 5}
TOP_MODEL_TOKENS = ("fable", "gpt-6.3", "astra")
HARD_MODEL_TOKENS = ("opus", "gemini-4-neon", "swe-2-1-high", "grok-4.7")
EASY_MODEL_TOKENS = ("haiku", "mini", "flash", "lite", "gpt-6-luna")
ROUTE_TO_T3_HINT = {
    "claude": ("claudeagent", "claude"),
    "codex": ("codex",),
    "devin": ("devin",),
    "agy": ("antigravity", "agy", "gemini"),
    "grok": ("grok",),
}


def infer_model_tier(model_id: str | None, *, rules_table: dict[str, Any] | None = None) -> str:
    """Infer strength tier ('easy', 'medium', 'hard', 'top') for a model ID."""
    mid = (model_id or "").strip().lower()
    if not mid:
        return "medium"
    if isinstance(rules_table, dict):
        # 1. Exact model-ID match in dispatch-rules.json takes highest precedence
        for tier in ("top", "hard", "medium", "easy"):
            entries = rules_table.get(tier) or {}
            for profile in entries.values():
                pm = str((profile or {}).get("model") or "").strip().lower()
                if pm and mid == pm:
                    return tier
    # 2. Explicit low-tier suffix or easy model token wins before broad family substrings
    if mid.endswith("-low") or any(tok in mid for tok in EASY_MODEL_TOKENS):
        return "easy"
    if any(tok in mid for tok in TOP_MODEL_TOKENS):
        return "top"
    if mid.endswith("-medium"):
        return "medium"
    if mid.endswith("-high") or any(tok in mid for tok in HARD_MODEL_TOKENS):
        return "hard"
    if isinstance(rules_table, dict):
        for tier in ("top", "hard", "medium", "easy"):
            entries = rules_table.get(tier) or {}
            for profile in entries.values():
                pm = str((profile or {}).get("model") or "").strip().lower()
                if pm and (pm in mid or mid in pm):
                    return tier
    return "medium"


def _build_selection(
    instance_id: str,
    model: dict[str, Any],
    *,
    preferred_effort: str = "medium",
    require_min_effort: bool = False,
) -> dict[str, Any] | None:
    options = []
    want = (preferred_effort or "medium").strip().lower()
    want_rank = EFFORT_RANK.get(want, 1)
    for opt in model.get("options") or []:
        values = opt.get("values") or opt.get("options") or []
        ids = [str(v["id"] if isinstance(v, dict) else v) for v in values]
        effort_ids = [x for x in ids if x.lower() in EFFORT_RANK]
        if not effort_ids:
            continue
        lower_map = {x.lower(): x for x in effort_ids}
        if want in lower_map:
            options.append({"id": opt["id"], "value": lower_map[want]})
            break
        eligible = sorted(
            (x for x in effort_ids if EFFORT_RANK[x.lower()] >= want_rank),
            key=lambda x: EFFORT_RANK[x.lower()],
        )
        if eligible:
            options.append({"id": opt["id"], "value": eligible[0]})
            break
        if require_min_effort:
            return None
        if "medium" in lower_map:
            options.append({"id": opt["id"], "value": lower_map["medium"]})
            break
    selection: dict[str, Any] = {"instanceId": instance_id, "model": model["id"]}
    if options:
        selection["options"] = options
    return selection


def _match_t3_provider(route_provider: str, providers: list[dict[str, Any]]) -> dict[str, Any] | None:
    hints = ROUTE_TO_T3_HINT.get(route_provider.lower(), (route_provider.lower(),))
    for prov in providers:
        if prov.get("constraints"):
            continue
        ident = str(prov.get("providerInstanceId") or "").lower()
        driver = str(prov.get("driverKind") or "").lower()
        if any(h in ident or h in driver for h in hints):
            return prov
    return None


def _pick_model_from_provider(
    prov: dict[str, Any],
    *,
    preferred_model: str | None = None,
    required_rank: int = 1,
    rules_table: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    models = [m for m in (prov.get("models") or []) if isinstance(m, dict) and m.get("id")]
    if not models:
        return None
    if preferred_model:
        pm = preferred_model.strip().lower()
        for m in models:
            mid = str(m["id"]).lower()
            if (mid == pm or pm in mid) and TIER_RANK[infer_model_tier(m["id"], rules_table=rules_table)] >= required_rank:
                return m
    for m in models:
        if TIER_RANK[infer_model_tier(m["id"], rules_table=rules_table)] >= required_rank:
            return m
    return None


def _load_plan_preference() -> list[str]:
    path = config_dir() / "first-mate.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    pref = data.get("plan_preference")
    if isinstance(pref, list):
        return [str(x).strip() for x in pref if isinstance(x, str) and x.strip()]
    return []


def default_plan_selector(
    current_selection: dict[str, Any] | None,
    providers: list[dict[str, Any]],
    *,
    quota: dict[str, Any] | None = None,
    route_cfg: dict[str, Any] | None = None,
    preference_order: list[str] | None = None,
    min_tier: str | None = None,
) -> dict[str, Any] | None:
    """Pick the next eligible provider/model using agent-route quota ranking or user preference without silently downgrading tier."""
    cur_instance = (current_selection or {}).get("instanceId")
    cur_model = (current_selection or {}).get("model")

    cfg = route_cfg
    rules_table: dict[str, Any] | None = None
    if cfg is None:
        try:
            cfg = agent_route.load()
        except (OSError, ValueError):
            cfg = None
    if cfg is not None and cfg.get("providers"):
        try:
            rules_table = agent_route.dispatch_table(cfg)
        except (OSError, ValueError):
            rules_table = None

    required_tier = min_tier or infer_model_tier(cur_model, rules_table=rules_table)
    required_rank = TIER_RANK.get(required_tier, 1)

    # 1. Quota-aware ranking via agent-route when quota-axi + dispatch-rules.json are available
    quota_data = quota
    if quota_data is None and cfg is not None and rules_table is not None:
        try:
            quota_data = agent_route.read_quota()
        except ValueError:
            quota_data = None

    if quota_data is not None and cfg is not None and rules_table is not None:
        try:
            _, ranked, _ = agent_route.pick(
                kind="engineering",
                difficulty=required_tier,
                cfg=cfg,
                quota=quota_data,
            )
        except ValueError:
            ranked = []
        for r_prov, r_model, _pct, _prio, r_effort in ranked:
            prov = _match_t3_provider(r_prov, providers)
            if prov is None:
                continue
            inst = prov.get("providerInstanceId")
            if not inst or inst == cur_instance:
                continue
            # Match the exact model selected by dispatch-rules.json for this tier and verify tier + effort floor
            models = [m for m in (prov.get("models") or []) if isinstance(m, dict) and m.get("id")]
            pm = (r_model or "").strip().lower()
            chosen = next(
                (
                    m
                    for m in models
                    if (str(m["id"]).lower() == pm or (pm and pm in str(m["id"]).lower()))
                    and TIER_RANK[infer_model_tier(m["id"], rules_table=rules_table)] >= required_rank
                ),
                None,
            )
            if chosen is None:
                chosen = _pick_model_from_provider(
                    prov,
                    preferred_model=r_model,
                    required_rank=required_rank,
                    rules_table=rules_table,
                )
            if chosen is not None:
                eff = (r_effort or ("high" if required_rank >= TIER_RANK["hard"] else "medium")).strip().lower()
                sel = _build_selection(
                    inst,
                    chosen,
                    preferred_effort=eff,
                    require_min_effort=(EFFORT_RANK.get(eff, 1) >= EFFORT_RANK["high"]),
                )
                if sel is not None:
                    return sel
        # Fresh quota data existed and no other provider met floors + strength tier: do not fall back to a spent/weak plan
        return None

    # 2. User-configured preference order (first-mate.json `plan_preference`), still enforcing tier >= required_tier
    prefs = preference_order if preference_order is not None else _load_plan_preference()
    if prefs:
        by_inst = {
            p.get("providerInstanceId"): p
            for p in providers
            if not p.get("constraints") and p.get("providerInstanceId")
        }
        for entry in prefs:
            if ":" in entry:
                want_inst, want_model = (s.strip() for s in entry.split(":", 1))
            else:
                want_inst, want_model = entry.strip(), None
            if not want_inst or want_inst == cur_instance:
                continue
            prov = by_inst.get(want_inst)
            if prov is None:
                continue
            chosen = _pick_model_from_provider(
                prov,
                preferred_model=want_model,
                required_rank=required_rank,
                rules_table=rules_table,
            )
            if chosen is not None:
                eff = "high" if required_rank >= TIER_RANK["hard"] else "medium"
                sel = _build_selection(
                    want_inst,
                    chosen,
                    preferred_effort=eff,
                    require_min_effort=(required_rank >= TIER_RANK["hard"]),
                )
                if sel is not None:
                    return sel
        return None

    # 3. Live catalog order fallback, never silently dropping to a weaker tier
    for prov in providers:
        if prov.get("constraints"):
            continue
        inst = prov.get("providerInstanceId")
        if not inst or inst == cur_instance:
            continue
        chosen = _pick_model_from_provider(
            prov,
            required_rank=required_rank,
            rules_table=rules_table,
        )
        if chosen is not None:
            eff = "high" if required_rank >= TIER_RANK["hard"] else "medium"
            sel = _build_selection(
                inst,
                chosen,
                preferred_effort=eff,
                require_min_effort=(required_rank >= TIER_RANK["hard"]),
            )
            if sel is not None:
                return sel
    return None


def task_has_open_children(ledger: TaskLedger, task: dict[str, Any]) -> bool:
    """Return True if task is waiting on any non-terminal child task."""
    tid = task["task_id"]
    owner = task["owner_role"]
    is_second_mate = task.get("level") == "second-mate"
    for other in ledger.list_tasks(include_terminal=False):
        if other["task_id"] == tid:
            continue
        if other.get("parent_task_id") == tid:
            return True
        if is_second_mate and not other.get("parent_task_id") and other.get("parent_role") == owner:
            return True
    return False


def classify_worker_state(
    *,
    task: dict[str, Any],
    snapshot: dict[str, Any],
    pending: dict[str, Any],
    now: float,
    stuck_after_secs: float = 1800.0,
    has_open_children: bool = False,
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
        if has_open_children:
            return "healthy", ""
        if thread.get("latestRunId"):
            return "finished_unreported", f"run {thread.get('latestRunId')} ended without DONE report"

    return "healthy", ""


def _format_full_contract_prompt(
    task: dict[str, Any],
    contract: TaskContract,
    *,
    attempt_no: int,
    request_id: str,
    old_thread: str,
    error_class: str,
    detail: str,
) -> str:
    lines = [
        f"Replacement worker for task {task['task_id']} (attempt {attempt_no} of {contract.retry_limit}).",
        f"Attempt-ID: {request_id}",
        f"Prior thread {old_thread} stopped after {error_class}: {sanitize_alert_text(detail)}.",
        "Preserve all existing commits and uncommitted changes in this workspace.",
        f"Goal: {contract.goal}",
        f"Allowed scope: {', '.join(contract.allowed_scope)}",
        f"Effects: {contract.effects} | Delivery: {contract.delivery} | Retry limit: {contract.retry_limit}",
        "Done when:",
    ]
    for check in contract.done_when:
        lines.append(f"  - [{check.kind}] {check.value}")
    if contract.approval_quote is not None:
        lines.append("Approval quote:")
        lines.append(contract.approval_quote.quote)
        lines.append(f"Scope: {contract.approval_quote.scope}")
        if contract.approval_quote.source_message_id:
            lines.append(f"Source message: {contract.approval_quote.source_message_id}")
    lines.append("Report DONE with an Evidence: line once all done_when checks pass.")
    return "\n".join(lines)


def _escalate_blocked(
    ledger: TaskLedger,
    task: dict[str, Any],
    *,
    reason: str,
    recommendation: str,
    now: float,
) -> dict[str, Any]:
    task_id = task["task_id"]
    safe_reason = sanitize_alert_text(reason)
    workspace_ref = "preserved (worktree)" if task.get("worktree_path") else "preserved (project root)"
    body = (
        f"Recovery stopped for {task_id}: {safe_reason}\n"
        f"Workspace: {workspace_ref}\n"
        f"Evidence ref: ledger task {task_id}, attempts {task['attempts']}/{task['max_retries']}\n"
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

    wakes = []
    w1, _ = ledger.enqueue_wake(
        target_role=target,
        incident_key=f"blocked:{task_id}:a{task['attempts']}",
        kind="task_blocked",
        payload={
            "task_id": task_id,
            "reason": safe_reason,
            "recommendation": recommendation,
            "message": env.message,
        },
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
                "reason": safe_reason,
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
        "reason": safe_reason,
        "recommendation": recommendation,
        "wakes": wakes,
    }


def _prove_stopped_and_archive(
    client: T3Client, thread_id: str, *, wait_ms: int = 10000
) -> bool:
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


def _items_contain_marker(read_payload: dict[str, Any], marker: str) -> bool:
    for item in read_payload.get("items") or []:
        text = str(item.get("text") or item.get("message") or "")
        if marker in text:
            return True
    for msg in read_payload.get("messages") or []:
        text = str(msg.get("text") or "")
        if marker in text:
            return True
    return False


def _find_existing_replacement_thread(
    client: T3Client, task: dict[str, Any], request_id: str
) -> dict[str, Any] | None:
    """Look up an already-launched replacement thread by clientRequestId, then Attempt-ID."""
    old_thread = task.get("thread_id")
    by_cid = client.list_threads(client_request_id=request_id)
    for cand in by_cid:
        cid = cand.get("threadId")
        if cid and cid != old_thread and not cand.get("archived"):
            return cand
    marker = f"Attempt-ID: {request_id}"
    expected_title = f"{task['owner_role']} · {task['task_id']}"
    for cand in client.list_threads():
        cid = cand.get("threadId")
        if not cid or cid == old_thread or cand.get("archived"):
            continue
        if cand.get("title") != expected_title:
            continue
        snap = client.read_thread(cid, view="activity", limit=100, run_limit=2)
        if _items_contain_marker(snap, marker):
            return snap.get("thread") or cand
    return None


def _reconcile_pending_attempt(
    ledger: TaskLedger,
    client: T3Client,
    task: dict[str, Any],
    pending_attempt: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    now: float,
) -> dict[str, Any] | None:
    """Check live T3 items and thread list to see if an unconfirmed attempt already landed."""
    req_id = pending_attempt["request_id"]
    marker = f"Attempt-ID: {req_id}"
    thread_id = task["thread_id"]
    if _items_contain_marker(snapshot, marker):
        latest_run = (snapshot.get("thread") or {}).get("latestRunId")
        ledger.finish_attempt(
            task["task_id"],
            int(pending_attempt["attempt_no"]),
            "started",
            run_id=latest_run,
            thread_id=thread_id,
            now=now,
        )
        ledger.set_state(task["task_id"], "active", now=now)
        return {
            "task_id": task["task_id"],
            "action": "reconciled_pending",
            "attempt_no": pending_attempt["attempt_no"],
            "request_id": req_id,
            "run_id": latest_run,
        }
    try:
        found = _find_existing_replacement_thread(client, task, req_id)
    except T3UnreachableError:
        return {"task_id": task["task_id"], "action": "unknown", "reason": "T3 unreachable reconciling pending launch"}
    if found is not None:
        new_tid = found["threadId"]
        new_run = found.get("latestRunId") or found.get("activeRunId")
        sel = found.get("modelSelection") or {}
        ledger.bind_thread(
            task["task_id"],
            thread_id=new_tid,
            run_id=new_run,
            provider_instance=sel.get("instanceId"),
            model=sel.get("model"),
            now=now,
        )
        ledger.finish_attempt(
            task["task_id"],
            int(pending_attempt["attempt_no"]),
            "started",
            run_id=new_run,
            thread_id=new_tid,
            provider_instance=sel.get("instanceId"),
            model=sel.get("model"),
            now=now,
        )
        ledger.set_state(task["task_id"], "active", now=now)
        return {
            "task_id": task["task_id"],
            "action": "reconciled_pending",
            "attempt_no": pending_attempt["attempt_no"],
            "request_id": req_id,
            "thread_id": new_tid,
            "run_id": new_run,
        }
    return None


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
    try:
        existing_rep = _find_existing_replacement_thread(client, task, attempt["request_id"])
        if existing_rep is not None:
            new_tid = existing_rep["threadId"]
            new_run = existing_rep.get("latestRunId") or existing_rep.get("activeRunId")
            ledger.bind_thread(
                task["task_id"],
                thread_id=new_tid,
                run_id=new_run,
                provider_instance=selection["instanceId"],
                model=selection["model"],
                now=now,
            )
            ledger.finish_attempt(
                task["task_id"],
                attempt["attempt_no"],
                "started",
                run_id=new_run,
                thread_id=new_tid,
                provider_instance=selection["instanceId"],
                model=selection["model"],
                error_class=error_class,
                error_detail=detail,
                now=now,
            )
            ledger.set_state(task["task_id"], "active", now=now)
            return {
                "task_id": task["task_id"],
                "action": "reconciled_pending",
                "thread_id": new_tid,
                "run_id": new_run,
                "attempt_no": attempt["attempt_no"],
                "request_id": attempt["request_id"],
            }
        old_snap = client.read_thread(old_thread, limit=2, run_limit=1)
        stopped = _prove_stopped_and_archive(client, old_thread, wait_ms=wait_ms)
    except T3UnreachableError as exc:
        return {"task_id": task["task_id"], "action": "unknown", "reason": str(exc)}

    if not stopped:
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

    old_thread_obj = old_snap.get("thread") or {}
    runtime_mode = old_thread_obj.get("runtimeMode") or "approval-required"
    project_id = old_thread_obj.get("projectId")
    progress_note = _format_full_contract_prompt(
        task,
        contract,
        attempt_no=int(attempt["attempt_no"]),
        request_id=attempt["request_id"],
        old_thread=old_thread,
        error_class=error_class,
        detail=detail,
    )
    payload: dict[str, Any] = {
        "title": f"{task['owner_role']} · {task['task_id']}",
        "modelSelection": selection,
        "runtimeMode": runtime_mode,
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
    except T3UnreachableError as exc:
        return {"task_id": task["task_id"], "action": "unknown", "reason": str(exc)}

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
        "runtime_mode": runtime_mode,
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

    # Reconcile any unconfirmed pending attempt BEFORE retry-limit checks.
    pending_attempts = [a for a in ledger.list_attempts(task_id) if a["status"] == "pending"]
    pending_attempt = pending_attempts[-1] if pending_attempts else None
    if pending_attempt is not None:
        reconciled = _reconcile_pending_attempt(
            ledger, client, task, pending_attempt, snapshot, now=stamp
        )
        if reconciled is not None:
            return reconciled

    error_class, detail = classify_worker_state(
        task=task,
        snapshot=snapshot,
        pending=pending,
        now=stamp,
        stuck_after_secs=opts.stuck_after_secs,
        has_open_children=task_has_open_children(ledger, task),
    )
    if error_class == "healthy":
        return {"task_id": task_id, "action": "healthy", "error_class": "healthy"}

    if error_class in ("waiting_human_question", "waiting_human_approval"):
        return {
            "task_id": task_id,
            "action": error_class,
            "error_class": error_class,
            "detail": detail,
            "questions": pending.get("questions") or [],
            "approval_count": int(pending.get("approvalCount") or 0),
        }

    contract = validate_contract(task["contract"], depth=int(task["depth"]))
    if contract.effects == "external":
        if not apply:
            return {
                "task_id": task_id,
                "action": "refuse_external_auto_restart",
                "error_class": error_class,
                "detail": sanitize_alert_text(detail),
            }
        return _escalate_blocked(
            ledger,
            task,
            reason=f"external-effect task failed ({error_class}: {detail}); automatic restart forbidden",
            recommendation="Inspect external side effects first, then manually continue or close the task.",
            now=stamp,
        )

    if pending_attempt is None and int(task["attempts"]) >= int(task["max_retries"]):
        if not apply:
            return {
                "task_id": task_id,
                "action": "would_escalate_blocked",
                "error_class": error_class,
                "detail": sanitize_alert_text(detail),
                "attempts": task["attempts"],
                "max_retries": task["max_retries"],
            }
        return _escalate_blocked(
            ledger,
            task,
            reason=f"retry limit reached ({task['attempts']}/{task['max_retries']}) after {error_class}: {detail}",
            recommendation="Inspect the thread transcript and preserved workspace, then steer manually or split the task.",
            now=stamp,
        )

    thread = snapshot.get("thread") or {}
    current_selection = thread.get("modelSelection")

    if error_class == "quota":
        if not apply or not opts.auto_plan_switch:
            return {
                "task_id": task_id,
                "action": "would_switch_plan",
                "error_class": error_class,
                "detail": sanitize_alert_text(detail),
            }
        owner = ownership.thread_switch_owner(thread_id)
        if owner == "plan-failover":
            return {
                "task_id": task_id,
                "action": "skipped_owned_by_plan_failover",
                "thread_id": thread_id,
                "reason": "thread plan switching is owned by plan-failover",
            }
        try:
            caps = client.capabilities()
        except T3UnreachableError as exc:
            return {"task_id": task_id, "action": "unknown", "reason": str(exc)}
        if pending_attempt is not None and pending_attempt.get("provider_instance") and pending_attempt.get("model"):
            p_inst = pending_attempt["provider_instance"]
            p_model = pending_attempt["model"]
            cur_model = (current_selection or {}).get("model")
            req_tier = infer_model_tier(cur_model)
            req_rank = TIER_RANK.get(req_tier, 1)
            want_effort = "high" if req_rank >= TIER_RANK["hard"] else "medium"
            for opt in (current_selection or {}).get("options") or []:
                val = str((opt or {}).get("value") or "").strip().lower()
                if EFFORT_RANK.get(val, -1) > EFFORT_RANK.get(want_effort, 1):
                    want_effort = val
            rebuilt = None
            matched_model = False
            for prov in caps.get("providers") or []:
                if prov.get("providerInstanceId") != p_inst:
                    continue
                for m in prov.get("models") or []:
                    if isinstance(m, dict) and m.get("id") == p_model:
                        matched_model = True
                        rebuilt = _build_selection(
                            p_inst,
                            m,
                            preferred_effort=want_effort,
                            require_min_effort=(EFFORT_RANK.get(want_effort, 1) >= EFFORT_RANK["high"]),
                        )
                        break
                break
            if matched_model and rebuilt is None:
                ledger.finish_attempt(
                    task_id,
                    pending_attempt["attempt_no"],
                    "failed",
                    error_class="effort_downgrade_refused",
                    error_detail=f"{p_inst}/{p_model} cannot satisfy required effort {want_effort!r}",
                    now=stamp,
                )
                return _escalate_blocked(
                    ledger,
                    task,
                    reason=f"pending plan-switch target {p_inst}/{p_model} cannot meet required effort {want_effort!r}",
                    recommendation="Choose a provider/model supporting the required effort level and continue the thread.",
                    now=stamp,
                )
            next_sel = rebuilt if rebuilt is not None else {
                "instanceId": p_inst,
                "model": p_model,
            }
        else:
            next_sel = plan_selector(current_selection, caps.get("providers") or [])
        if next_sel is None:
            return _escalate_blocked(
                ledger,
                task,
                reason=f"quota exhausted ({detail}) and no other eligible plan at the required strength tier is available",
                recommendation="Wait for quota reset or enable another matching-tier provider plan, then continue the thread.",
                now=stamp,
            )
        with ownership.thread_switch_lock(thread_id) as locked:
            if not locked:
                return {
                    "task_id": task_id,
                    "action": "skipped_switch_locked",
                    "thread_id": thread_id,
                    "reason": "another plan-switch controller holds the per-thread lock",
                }
            if ownership.thread_switch_owner(thread_id, role=task.get("owner_role")) == "plan-failover":
                return {
                    "task_id": task_id,
                    "action": "skipped_owned_by_plan_failover",
                    "thread_id": thread_id,
                    "reason": "thread plan switching is owned by plan-failover",
                }
            attempt = pending_attempt or ledger.reserve_attempt(
                task_id,
                "switch_plan",
                provider_instance=next_sel["instanceId"],
                model=next_sel["model"],
                thread_id=thread_id,
                now=stamp,
            )
            try:
                client.configure_thread(thread_id, next_sel)
            except T3UnreachableError as exc:
                return {"task_id": task_id, "action": "unknown", "reason": str(exc)}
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
                        recommendation="Enable auto_replace or launch a replacement worker in the same workspace.",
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
                f"Switched to {next_sel['instanceId']}/{next_sel['model']} after quota error on {task_id}.\n"
                f"Attempt-ID: {attempt['request_id']}\n"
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
            except T3UnreachableError as exc:
                return {"task_id": task_id, "action": "unknown", "reason": str(exc)}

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

    if not apply or not opts.auto_continue:
        return {
            "task_id": task_id,
            "action": "would_continue",
            "error_class": error_class,
            "detail": sanitize_alert_text(detail),
        }

    if error_class == "stuck" and thread.get("activeRunId"):
        try:
            client.interrupt_thread(thread_id, run_id=thread["activeRunId"])
            waited = client.wait_thread(
                thread_id, run_id=thread["activeRunId"], timeout_ms=opts.stop_wait_ms
            )
        except T3UnreachableError as exc:
            return {"task_id": task_id, "action": "unknown", "reason": str(exc)}
        if waited.get("timedOut") or waited.get("status") not in TERMINAL_RUN_STATES:
            return {
                "task_id": task_id,
                "action": "interrupt_unconfirmed",
                "error_class": error_class,
                "detail": "stuck run did not stop within bound",
            }

    attempt = pending_attempt or ledger.reserve_attempt(
        task_id, "continue", thread_id=thread_id, now=stamp
    )
    if error_class == "finished_unreported":
        prompt = (
            f"Your run for task {task_id} ended without a DONE report.\n"
            f"Attempt-ID: {attempt['request_id']}\n"
            f"Verify your checks and send DONE with an Evidence: line, or BLOCKED if stuck."
        )
    else:
        prompt = (
            f"Continuing task {task_id} (attempt {attempt['attempt_no']} of {task['max_retries']}) "
            f"after {error_class}: {sanitize_alert_text(detail)}.\n"
            f"Attempt-ID: {attempt['request_id']}\n"
            f"Keep your existing workspace changes, finish the contract, and report DONE with an Evidence: line."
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
    except T3UnreachableError as exc:
        return {"task_id": task_id, "action": "unknown", "reason": str(exc)}
    except T3RefusedError as exc:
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
            recommendation="Inspect the thread and launch a replacement worker in the same workspace.",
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
