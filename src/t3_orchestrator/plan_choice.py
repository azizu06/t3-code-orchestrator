"""Decide whether a thread should change plan, from one snapshot and its history."""
from __future__ import annotations

import re

from t3_orchestrator.plan_quota import (
    COOLDOWN,
    EFFORT_OPTION,
    HUB_ORDER,
    MATE_ORDER,
    PLANS,
    PROVIDER,
    timestamp,
)

IDLE = {"idle", "completed", "failed", "interrupted", "cancelled", "rolled_back"}
LIMIT = re.compile(
    r"(?i)\b(?:usage limit (?:reached|exceeded)|(?:hit|reached|exceeded) (?:your |the )?"
    r"(?:weekly |monthly |daily |session |plan |included |antigravity |gemini |claude |codex |devin |grok )?"
    r"(?:usage limit|quota)|"
    r"(?:weekly |monthly |daily |session |plan |included )?quota (?:is )?(?:exhausted|exceeded|reached)|"
    r"quota[_ ]exhausted|insufficient_quota|usage_limit_reached|"
    r"out of (?:included |weekly |monthly )?(?:quota|credits|acus)|"
    r"(?:included |weekly |monthly )?acu limit (?:was )?(?:reached|exceeded)|"
    r"hit your limit|plan limit reached)\b"
)


def fingerprint(selection):
    return [
        selection["instanceId"],
        selection["model"],
        sorted([[option["id"], option["value"]] for option in selection.get("options", [])]),
    ]


def same_target(actual, desired):
    options = {item["id"]: item["value"] for item in actual.get("options", [])}
    if len(options) != len(actual.get("options", [])):
        return False
    return (actual["instanceId"], actual["model"]) == (desired["instanceId"], desired["model"]) and all(
        type(options.get(item["id"])) is type(item["value"]) and options[item["id"]] == item["value"]
        for item in desired.get("options", [])
    )


def lane_selection(name, selection):
    """Fill in lane options for a non-hub thread on a lane model whose effort was never set."""
    lane = PROVIDER.get(selection["instanceId"])
    if name == "hub" or lane is None or selection["model"] != PLANS[lane].model:
        return selection
    present = selection.get("options") or []
    keys = {row["id"] for row in present}
    if EFFORT_OPTION[lane] in keys:
        return selection
    return {**selection, "options": present + [
        row for row in PLANS[lane].selection(False)["options"] if row["id"] not in keys
    ]}


def blocked(snapshot, allow_active=False):
    if snapshot.get("goalStatus") not in (None, "complete"):
        return True
    thread = snapshot["thread"]
    if (
        thread.get("pendingRequestCount") != 0
        or any(
            thread.get(key)
            for key in ("archived", "settled", "snoozed", "readOnly", "blockedOnThreadWait", "waitingForInput")
        )
        or any(task.get("awaited") for task in (thread.get("pendingBackgroundTasks") or []))
    ):
        return True
    status = thread.get("status")
    if allow_active and status in {"starting", "preparing", "running", "queued", "waiting"}:
        return False
    return status not in IDLE or thread.get("activeRunId") is not None


def current_lane(snapshot):
    return PROVIDER.get(snapshot["selection"]["instanceId"])


def quota_failure(snapshot):
    run = snapshot.get("latestRun") or {}
    thread = snapshot["thread"]
    if (
        thread.get("status") in ("failed", "interrupted")
        and run.get("runId") == thread.get("latestRunId")
        and run.get("status") in ("failed", "interrupted")
        and (snapshot.get("failureClass") == "usage_limit" or LIMIT.search(snapshot.get("error") or ""))
    ):
        return run["runId"], PROVIDER.get(run.get("providerInstanceId"))
    return None, None


def observe(name, snapshot, history):
    actual = fingerprint(snapshot["selection"])
    previous = history.get("selection")
    preferred_hub = [PLANS[HUB_ORDER[0]].instance, PLANS[HUB_ORDER[0]].selection(True)["model"]]
    if name == "hub" and (
        (previous is not None and actual != previous)
        or (previous is None and actual[:2] != preferred_hub)
    ):
        history["manual"] = True
    history["selection"] = actual


def failed_plan_recovered(history, observed, lane, hub, now):
    if observed.reason(lane, hub):
        return False
    if history.get("failureReset"):
        return now >= history["failureReset"]
    failed_at = history.get("failureAt")
    return bool(failed_at and observed.refreshed and observed.refreshed >= failed_at + 120)


def choose(name, snapshot, history, plans, counts, hub_lane, now, eligible=None, supported=True):
    """Return (destination, reason, reset). With no destination, leave T3 alone."""
    hub = name == "hub"
    order = HUB_ORDER if hub else MATE_ORDER
    lane = current_lane(snapshot)
    failure, failed_lane = quota_failure(snapshot)
    if failure and failed_lane:
        quota = plans[failed_lane]
        if history.get("failureRun") != failure:
            failed_at = timestamp((snapshot.get("latestRun") or {}).get("completedAt")) or now
            history.update(failureRun=failure, failureAt=failed_at, failureReset=quota.reset)
        elif history.get("failureReset") is None and quota.reason(failed_lane, hub):
            history["failureReset"] = quota.reset

    def reason(candidate):
        if candidate is None:
            return "provider unmanaged"
        if (
            failure
            and eligible is not None
            and candidate not in eligible
            and candidate in history.get("failedRoutes", {})
        ):
            return "turn stopped at plan limit"
        if (
            failure
            and candidate == failed_lane
            and history.get("retried") != failure
            and (
                (eligible is not None and candidate not in eligible)
                or not failed_plan_recovered(history, plans[candidate], candidate, hub, now)
            )
        ):
            return "turn stopped at plan limit"
        return plans[candidate].reason(candidate, hub)

    recover_after = history.setdefault("recoverAfter", {})
    recovered_after = history.setdefault("recoveredAfter", {})
    denied = history.setdefault("rejectedUntil", {})
    for candidate in order:
        unavailable = reason(candidate)
        recovery = plans[candidate].blocked_reset(candidate, hub)
        if unavailable and recovery:
            recover_after[candidate] = recovery
            recovered_after.pop(candidate, None)
        elif unavailable and unavailable != "quota unavailable" and recover_after.get(candidate, now) < now:
            recover_after.pop(candidate)
            recovered_after.pop(candidate, None)
        elif not unavailable and plans[candidate].refreshed is not None and not plans[candidate].reused:
            if candidate in recover_after:
                recover_after.pop(candidate, None)
                recovered_after[candidate] = now
        if denied.get(candidate, now) < now:
            denied.pop(candidate, None)

    available = [
        candidate
        for candidate in order
        if (eligible is None or candidate in eligible)
        and reason(candidate) is None
        and denied.get(candidate, 0) <= now
    ]
    resets = [
        plans[candidate].blocked_reset(candidate, hub)
        for candidate in order
        if eligible is None or candidate in eligible
    ]
    reset = min((boundary for boundary in resets if boundary), default=None)
    if not available:
        history["paused"] = True
        history["nextReset"] = reset
    else:
        history.pop("paused", None)
        history.pop("nextReset", None)

    if blocked(snapshot, allow_active=True):
        return None, "thread held", None
    if supported and lane is not None and reason(lane) == "quota unavailable":
        return None, "current plan quota unavailable", None
    if not available:
        return None, "no usable plan", reset
    if lane is None and not (failure and failed_lane):
        return None, "current provider unmanaged", None
    cause = reason(lane)
    if not supported and lane is not None:
        if (
            (hub and history.get("manual"))
            or lane in available
            or not same_target(snapshot["selection"], PLANS[lane].selection(hub))
        ):
            return None, "unsupported custom selection", None
        cause = "current target unavailable in T3"
    if cause == "quota unavailable":
        return None, "current plan quota unavailable", None
    if hub and history.get("manual") and lane is not None:
        if cause not in {"turn stopped at plan limit", "signed out", "quota exhausted"} and not (
            lane == "grok" and cause
        ):
            return None, "manual Hub selection", None
    if not hub:
        available.sort(key=lambda p: (p == hub_lane, counts[p], order.index(p)))
    if cause:
        return available[0], cause, plans[lane].blocked_reset(lane, hub) if lane else None
    if blocked(snapshot) or (hub and history.get("manual")) or failure:
        return None, "current plan usable", None
    if now - history.get("changedAt", 0) < COOLDOWN:
        return None, "cooldown", None
    for preferred in order[: order.index(lane)]:
        boundary = history.get("recoverAfter", {}).get(preferred)
        recovery_observed = preferred in recovered_after or (boundary is not None and now >= boundary)
        if preferred not in available or not recovery_observed:
            continue
        if not hub and (preferred == hub_lane or (lane != hub_lane and counts[preferred] >= counts[lane])):
            continue
        return preferred, "preferred plan reset", boundary
    return None, "current plan usable", None


def may_start_turn(selection):
    lane = PROVIDER.get(selection["instanceId"])
    model = selection["model"]
    options = {item["id"]: item["value"] for item in selection.get("options", [])}
    if lane == "codex":
        return options.get("serviceTier") == "default"
    if lane == "claude":
        return model.startswith(("claude-opus-", "claude-sonnet-")) and options.get("fastMode") is not True
    if lane == "devin":
        return model == PLANS[lane].model and options.get("speed", "standard") == "standard"
    if lane == "grok":
        return model == PLANS[lane].model and options.get("fastMode") is False
    return lane == "agy" and model == PLANS[lane].model
