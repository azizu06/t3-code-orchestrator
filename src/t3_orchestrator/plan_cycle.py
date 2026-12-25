"""One plan failover pass over the managed threads."""
from __future__ import annotations

from collections import Counter
import sqlite3
import subprocess

from t3_orchestrator import ownership
from t3_orchestrator.plan_choice import (
    blocked,
    choose,
    current_lane,
    failed_plan_recovered,
    fingerprint,
    lane_selection,
    may_start_turn,
    observe,
    quota_failure,
    same_target,
)
from t3_orchestrator.plan_delivery import remember_start, reserve_delivery
from t3_orchestrator.plan_quota import PLANS, PROVIDER, display_reset, event_key, format_quota_windows
from t3_orchestrator.plan_quota_alerts import update_quota_notices


def run_cycle(t3, ids, enabled, plans_for, state, save, now, apply, still_enabled, urgent=None):
    snapshots = {}
    errors = False
    pending = state.get("pendingStarts", {})
    if pending:
        try:
            for mid in t3.started(pending):
                receipt = pending.pop(mid)
                if mid.startswith("unconfirmed:"):
                    if receipt["kind"] == "report":
                        state.get("reportAttempts", {}).pop(receipt["key"], None)
                    else:
                        history = state.get("threads", {}).get(receipt["role"], {})
                        if history.get("uncertainRetry") == receipt["failure"]:
                            history.pop("uncertainRetry")
            if apply:
                save()
        except sqlite3.Error:
            print("T3 start verification unavailable. Keeping delivery receipts.")
            errors = True
    for name, thread_id in ids.items():
        try:
            snapshots[name] = t3.call(thread_id)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
            detail = ": T3 local-tool API contract changed" if "API contract changed" in str(error) else ""
            print(f"{name}: T3 read unavailable{detail}")
            errors = True
    if "hub" not in snapshots:
        return False
    try:
        current, eligible = t3.eligible(ids, snapshots)
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        print("T3 provider catalog unavailable. Holding model changes and queued work.")
        return False
    counts = Counter(current_lane(snapshots[name]) for name in snapshots if name != "hub")
    notice_role = next(
        (name for name in ids if name != "hub" and name in enabled and name in snapshots),
        "hub",
    )
    try:
        notice_plans = plans_for(notice_role, snapshots[notice_role]["selection"])
        if not update_quota_notices(
            t3,
            ids,
            enabled,
            snapshots,
            notice_plans,
            state,
            save,
            now,
            apply,
            still_enabled,
            hub=notice_role == "hub",
        ):
            errors = True
    except (KeyError, RuntimeError, ValueError, OSError, subprocess.SubprocessError):
        print("quota notice check unavailable")
        errors = True
    for name in ids:
        if name not in enabled:
            continue
        if name not in snapshots:
            state.setdefault("threads", {}).setdefault(name, {})["unroutable"] = "T3 read unavailable"
            continue
        if ownership.thread_switch_owner(ids[name], role=name) == "first-mate":
            print(f"{name}: owned by first-mate")
            continue
        try:
            snapshot = snapshots[name]
            lane = current_lane(snapshot)
            plans = plans_for(name, snapshot["selection"])
            history = state.setdefault("threads", {}).setdefault(name, {})
            failure, failed_lane = quota_failure(snapshot)
            latest = snapshot.get("latestRun") or {}
            if (
                latest.get("status") == "completed"
                and latest.get("runId")
                and latest["runId"] == snapshot["thread"].get("latestRunId")
                and snapshot["thread"].get("status") == "completed"
            ):
                history.pop("failedRoutes", None)
                history.pop("lastQuotaRun", None)
                history.pop("firstQuotaRun", None)
                history.pop("recoveryExhausted", None)
            goal = snapshot.get("goalStatus")
            if goal not in (None, "complete"):
                history["goalHold"] = goal
            else:
                history.pop("goalHold", None)
            if failure and history.get("retried") != failure:
                if history.get("waitingRun") != failure:
                    history.update(waitingRun=failure, recoverySince=now)
            else:
                history.pop("waitingRun", None)
                history.pop("recoverySince", None)
            intent = history.get("intent")
            if intent is not None:
                if same_target(snapshot["selection"], intent["target"]):
                    history.update(selection=fingerprint(snapshot["selection"]), manual=False, changedAt=intent["at"])
                    lane_now = current_lane(snapshot)
                    history.get("recoverAfter", {}).pop(lane_now, None)
                    history.get("recoveredAfter", {}).pop(lane_now, None)
                    state.setdefault("outbox", {})[intent["key"]] = intent["message"]
                elif fingerprint(snapshot["selection"]) == intent.get("previous"):
                    rejected = PROVIDER.get(intent["target"]["instanceId"])
                    history.setdefault("rejectedUntil", {})[rejected] = now + 600
                    print(f"{name}: deferred unverified {rejected} selection for 10 minutes")
                history.pop("intent")
                if apply:
                    save()
            observe(name, snapshot, history)
            if goal not in (None, "complete"):
                if not apply:
                    print(f"{name}: preserving native goal ({goal})")
                continue
            candidates = eligible[name]
            if failure and failed_lane:
                failed = history.setdefault("failedRoutes", {})
                if history.get("lastQuotaRun") != failure:
                    history["lastQuotaRun"] = failure
                    failed[failed_lane] = dict(at=now, reset=plans[failed_lane].reset)
                for route, prior in list(failed.items()):
                    quota = plans[route]
                    if quota.reason(route, name == "hub"):
                        if quota.reason(route, name == "hub") == "quota exhausted":
                            prior["exhausted"] = True
                            prior["reset"] = prior["reset"] or quota.reset
                        continue
                    boundary = prior["reset"]
                    if boundary is None and prior.get("exhausted"):
                        boundary = prior["at"] + 120
                    if boundary and quota.refreshed and prior["at"] < boundary <= quota.refreshed <= now:
                        del failed[route]
                if history.setdefault("firstQuotaRun", failure) != failure:
                    candidates = candidates.difference(failed)
                    if not candidates:
                        history["recoveryExhausted"] = True
                    else:
                        history.pop("recoveryExhausted", None)
            destination, reason, reset = choose(
                name,
                snapshot,
                history,
                plans,
                counts,
                current_lane(snapshots["hub"]),
                now,
                candidates,
                current[name],
            )
            excluded = sorted(set(PLANS) - eligible[name])
            if excluded:
                history["catalogExcluded"] = excluded
                if not apply:
                    print(f"{name}: unavailable catalog targets {', '.join(excluded)}")
            else:
                history.pop("catalogExcluded", None)
            if destination is None and reason in ("current plan usable", "cooldown") and not blocked(snapshot):
                if lane_selection(name, snapshot["selection"]) != snapshot["selection"]:
                    destination, reason = lane, "lane options missing"
            stuck = not eligible[name] or (lane and not current[name] and not destination)
            if stuck or reason in ("no usable plan", "current provider unmanaged"):
                history["unroutable"] = reason
            else:
                history.pop("unroutable", None)
            if stuck:
                print(f"{name}: T3 catalog blocks routing ({reason})")
                errors = True
                continue
            if destination and (destination != lane or reason == "lane options missing"):
                old = snapshot["selection"]
                target = (
                    lane_selection(name, old) if destination == lane else PLANS[destination].selection(name == "hub")
                )
                key = event_key(name, now, fingerprint(old), fingerprint(target))
                quota_lane = destination if reason == "preferred plan reset" else lane
                window_text = format_quota_windows(plans[quota_lane].windows) if quota_lane in plans else ""
                if reason == "lane options missing":
                    quota_text = ""
                elif window_text:
                    quota_text = f" Quota windows: {window_text}."
                else:
                    quota_text = f" Reset {display_reset(reset)}."
                line = (
                    f"[plan-failover] {name} {old['instanceId']}/{old['model']} -> "
                    f"{target['instanceId']}/{target['model']}. {reason}.{quota_text}"
                )
                if blocked(snapshot):
                    if urgent is not None and not blocked(snapshot, allow_active=True):
                        urgent.add(name)
                    if not apply:
                        print(f"{name}: switch due after active turn; {reason}")
                    continue
                print(line)
                if not apply or not still_enabled(name):
                    continue
                with ownership.thread_switch_lock(ids[name]) as locked:
                    if not locked:
                        print(f"{name}: switch lock held by another controller")
                        continue
                    if ownership.thread_switch_owner(ids[name], role=name) == "first-mate":
                        print(f"{name}: owned by first-mate")
                        continue
                    if not still_enabled(name):
                        continue
                    history["intent"] = dict(target=target, previous=fingerprint(old), at=now, key=key, message=line)
                    save()
                    result = t3.call(ids[name], "configure", snapshot, selection=target)
                    if result["outcome"] == "deferred":
                        if result.get("reason") == "catalog":
                            errors = True
                            print(f"{name}: catalog changed before switch")
                        if urgent is not None:
                            urgent.add(name)
                        history.pop("intent")
                        save()
                        continue
                    snapshot = result["verified"]
                    if not same_target(snapshot["selection"], target):
                        raise RuntimeError("T3 readback does not confirm the change")
                    snapshots[name] = snapshot
                    history.update(selection=fingerprint(snapshot["selection"]), manual=False, changedAt=now)
                    state.setdefault("outbox", {})[key] = line
                    history.pop("intent")
                    history.get("recoverAfter", {}).pop(destination, None)
                    history.get("recoveredAfter", {}).pop(destination, None)
                    if name != "hub":
                        counts[lane] -= 1
                        counts[destination] += 1
                    save()
            else:
                if reason == "no usable plan":
                    print(f"{name}: held; next observed reset {display_reset(reset)}")
                elif not apply:
                    print(f"{name}: {reason}")
            failure, failed_lane = quota_failure(snapshot)
            lane = current_lane(snapshot)
            if (
                apply
                and failure
                and history.get("retried") != failure
                and reason != "no usable plan"
                and lane in candidates
                and (lane != failed_lane or failed_plan_recovered(history, plans[lane], lane, name == "hub", now))
                and not plans[lane].reason(lane, name == "hub")
                and not blocked(snapshot)
                and may_start_turn(snapshot["selection"])
                and still_enabled(name)
            ):
                key = event_key("retry", failure)
                message = (
                    "Continue the unfinished work from the turn that hit its plan limit. "
                    "Check current state before repeating any action."
                )
                marker = reserve_delivery(state, key, name, ids[name], "recovery", now, message, failure)
                history["retried"] = failure
                history["uncertainRetry"] = failure
                save()
                reply = t3.call(ids[name], "queue", snapshot, key=key, message=message)
                if reply.get("outcome") not in ("deferred", "queued"):
                    raise RuntimeError("unconfirmed recovery")
                if reply["outcome"] == "queued":
                    remember_start(state, reply, name, ids[name], "recovery", now)
                state["pendingStarts"].pop(marker)
                history.pop("uncertainRetry", None)
                if reply["outcome"] == "deferred":
                    if reply.get("reason") == "catalog":
                        errors = True
                        print(f"{name}: catalog changed before recovery")
                    history.pop("retried")
                    save()
                else:
                    history.pop("waitingRun", None)
                    history.pop("recoverySince", None)
                    save()
                    print(f"{name}: queued one continuation after a plan-limit failure")
        except (KeyError, RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            print(f"{name}: T3 operation unavailable or unverified")
            errors = True
    if apply:
        previous = state.get("reportSince", {})
        ages = state["reportSince"] = {key: previous.get(key, now) for key in state.get("outbox", {})}
        save()
        try:
            hub = t3.call(ids["hub"])
            plans = plans_for("hub", hub["selection"])
            gate = current_lane(hub)
            if (
                state.get("outbox")
                and not blocked(hub)
                and gate
                and not quota_failure(hub)[0]
                and may_start_turn(hub["selection"])
                and not plans[gate].reason(gate, True)
                and still_enabled("report")
            ):
                key = min(ages, key=ages.get)
                since = ages.pop(key)
                line = state["outbox"].pop(key)
                uncertain = state.setdefault("reportAttempts", {})
                uncertain[key] = line
                marker = reserve_delivery(state, key, "hub", ids["hub"], "report", now, line)
                save()
                reply = t3.call(ids["hub"], "queue", hub, key=key, message=line)
                if reply.get("outcome") not in ("deferred", "queued"):
                    raise RuntimeError("unconfirmed report")
                if reply["outcome"] == "queued":
                    remember_start(state, reply, "hub", ids["hub"], "report", now)
                state["pendingStarts"].pop(marker)
                uncertain.pop(key)
                if reply["outcome"] == "deferred":
                    if reply.get("reason") == "catalog":
                        errors = True
                        print("hub: catalog changed before report")
                    ages[key] = since
                    state["outbox"][key] = line
                else:
                    print("hub: switch report queued")
                save()
        except (KeyError, RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            print("hub: report delivery unavailable or unverified")
            errors = True
    if apply and not errors:
        state["lastHealthyCycle"] = now
        save()
    return not errors
