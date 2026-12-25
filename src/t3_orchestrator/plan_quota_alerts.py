"""One-shot quota recovery and jump notices for plan failover."""
from __future__ import annotations

import subprocess

from t3_orchestrator.plan_quota import PLANS, display_reset, event_key, format_quota_windows, number

ACTIVE_WORK = {"starting", "preparing", "running", "queued", "waiting"}
QUOTA_JUMP_POINTS = 25
FAST_BURN_RATE_POINTS_PER_HOUR = 25
FAST_BURN_MIN_WINDOW_SECONDS = 10 * 60
FAST_BURN_LOOKBACK_SECONDS = 60 * 60
FAST_BURN_EXHAUSTION_HORIZON_SECONDS = 2 * 60 * 60
NOTICE_TTL_SECONDS = 10 * 60


def has_running_or_queued_work(snapshot):
    thread = snapshot.get("thread") or {}
    return bool(
        thread.get("activeRunId")
        or thread.get("pendingRequestCount")
        or thread.get("status") in ACTIVE_WORK
    )


def quota_summary(percent, reset, windows):
    summary = format_quota_windows(windows)
    if summary:
        return summary
    percent_text = "unknown" if percent is None else f"{percent:g}%"
    return f"{percent_text} left, reset {display_reset(reset)}"


def quota_notice_text(lane, event, percent, reset, windows=(), details=None):
    summary = quota_summary(percent, reset, windows)
    if event == "fast-burn":
        details = details or {}
        rate = details.get("rate")
        elapsed = details.get("elapsed")
        projected = details.get("projected")
        rate_text = "unknown" if rate is None else f"{rate:.1f}".rstrip("0").rstrip(".")
        elapsed_text = "recently" if elapsed is None else f"over {max(1, round(elapsed / 60))}m"
        projected_text = "soon" if projected is None else f"in {max(1, round(projected / 60))}m"
        window_label = details.get("windowLabel")
        if window_label:
            return (
                f"[plan-failover] quota {lane} burning fast in {window_label}: "
                f"{rate_text} points/hour {elapsed_text}; {summary}; projected exhaustion {projected_text}."
            )
        return (
            f"[plan-failover] quota {lane} burning fast: {rate_text} points/hour {elapsed_text}; "
            f"{summary}; projected exhaustion {projected_text}."
        )
    change = "jumped" if event == "jump" else "usable again"
    return f"[plan-failover] quota {lane} {change}: {summary}."


def remember_sample(entry, at, percent, windows=()):
    samples = []
    for sample in entry.get("samples") or []:
        if not isinstance(sample, dict):
            continue
        sample_at = sample.get("at") if number(sample.get("at")) is not None else None
        sample_percent = sample.get("percent") if number(sample.get("percent")) is not None else None
        sample_windows = {}
        raw_windows = sample.get("windows")
        if isinstance(raw_windows, dict):
            for key, value in raw_windows.items():
                if isinstance(key, str) and number(value) is not None:
                    sample_windows[key] = float(value)
        if sample_at is not None:
            kept = {"at": float(sample_at)}
            if sample_percent is not None:
                kept["percent"] = float(sample_percent)
            if sample_windows:
                kept["windows"] = sample_windows
            samples.append(kept)
    window_percents = {
        window.key: float(window.percent)
        for window in windows
        if window.key and number(window.percent) is not None
    }
    if at is not None and (percent is not None or window_percents):
        samples = [sample for sample in samples if abs(sample["at"] - at) > 0.001]
        current = {"at": float(at)}
        if percent is not None:
            current["percent"] = float(percent)
        if window_percents:
            current["windows"] = window_percents
        samples.append(current)
    cutoff = (at or 0) - FAST_BURN_LOOKBACK_SECONDS
    return sorted((sample for sample in samples if sample["at"] >= cutoff), key=lambda sample: sample["at"])[-40:]


def burn_details(baseline_percent, percent, elapsed, at, reset):
    drop = baseline_percent - percent
    if elapsed <= 0 or drop <= 0:
        return None
    rate = drop * 3600 / elapsed
    projected = percent * 3600 / rate if rate > 0 else None
    if (
        rate >= FAST_BURN_RATE_POINTS_PER_HOUR
        and projected is not None
        and projected <= FAST_BURN_EXHAUSTION_HORIZON_SECONDS
        and (reset is None or at + projected < reset)
    ):
        return {"rate": rate, "elapsed": elapsed, "projected": projected}
    return None


def baseline_samples(samples, at):
    return [
        sample
        for sample in samples
        if sample["at"] <= at - FAST_BURN_MIN_WINDOW_SECONDS and sample["at"] >= at - FAST_BURN_LOOKBACK_SECONDS
    ]


def recent_fast_burn(samples, at, percent, reset):
    if at is None or percent is None:
        return None
    previous = [
        sample
        for sample in baseline_samples(samples, at)
        if number(sample.get("percent")) is not None
    ]
    if not previous:
        return None
    baseline = previous[0]
    return burn_details(baseline["percent"], percent, at - baseline["at"], at, reset)


def recent_window_fast_burn(samples, at, windows):
    if at is None:
        return None
    previous = baseline_samples(samples, at)
    if not previous:
        return None
    best = None
    for window in windows:
        if not window.key or number(window.percent) is None:
            continue
        earlier = [
            sample
            for sample in previous
            if isinstance(sample.get("windows"), dict) and number(sample["windows"].get(window.key)) is not None
        ]
        if not earlier:
            continue
        baseline = earlier[0]
        details = burn_details(
            baseline["windows"][window.key],
            window.percent,
            at - baseline["at"],
            at,
            window.reset,
        )
        if details and (best is None or details["rate"] > best["rate"]):
            best = {
                **details,
                "windowKey": window.key,
                "windowLabel": window.label or window.key,
                "windowPercent": window.percent,
                "windowReset": window.reset,
            }
    return best


def update_quota_notices(t3, ids, enabled, snapshots, plans, state, save, now, apply, still_enabled):
    watch = state.setdefault("quotaWatch", {})
    pending = state.setdefault("pendingQuotaNotices", {})
    created = False
    for lane in PLANS:
        observed = plans[lane]
        if observed.refreshed is None:
            continue
        entry = dict(watch.get(lane) or {})
        last_refreshed = entry.get("refreshed") if number(entry.get("refreshed")) is not None else None
        if observed.reused or (last_refreshed is not None and observed.refreshed <= last_refreshed):
            continue
        observed_reason = observed.reason(lane, False)
        if observed_reason == "quota unavailable":
            continue
        blocked_now = observed_reason is not None
        percent = observed.percent if number(observed.percent) is not None else None
        reset = observed.blocked_reset(lane, False) or observed.reset
        previous_percent = entry.get("percent") if number(entry.get("percent")) is not None else None
        samples = remember_sample(entry, observed.refreshed, percent, observed.windows)
        burn = recent_window_fast_burn(samples, observed.refreshed, observed.windows)
        if burn is None:
            burn = recent_fast_burn(samples, observed.refreshed, percent, reset)
        event = None
        details = None
        if entry.get("blocked") is True and not blocked_now:
            event = "recovered"
        elif percent is not None and previous_percent is not None and percent - previous_percent >= QUOTA_JUMP_POINTS:
            event = "jump"
        elif burn and not entry.get("fastBurn"):
            event = "fast-burn"
            details = burn
        entry.update(
            blocked=blocked_now,
            percent=percent,
            reset=reset,
            refreshed=observed.refreshed,
            samples=samples,
            fastBurn=bool(burn),
        )
        watch[lane] = entry
        if event is None or any(notice.get("lane") == lane for notice in pending.values()):
            continue
        targets = ["hub"] if "hub" in ids else []
        targets.extend(
            name
            for name in ids
            if name != "hub"
            and name in enabled
            and name in snapshots
            and has_running_or_queued_work(snapshots[name])
        )
        if not targets:
            continue
        key = event_key("quota-notice", lane, event, percent, reset, now)
        pending[key] = {
            "lane": lane,
            "event": event,
            "percent": percent,
            "reset": reset,
            "createdAt": now,
            "text": quota_notice_text(lane, event, percent, reset, observed.windows, details),
            "pendingTargets": targets,
        }
        created = True
    if created and apply:
        save()
    if not apply:
        for notice in pending.values():
            print(f"quota notice due: {notice['text']}")
        return True

    ok = True
    changed = created
    for key, notice in list(pending.items()):
        created_at = notice.get("createdAt") if number(notice.get("createdAt")) is not None else None
        if created_at is None or now - created_at > NOTICE_TTL_SECONDS:
            pending.pop(key, None)
            changed = True
            continue
        remaining = list(notice.get("pendingTargets") or [])
        for role in list(remaining):
            if role not in ids or not still_enabled(role):
                remaining.remove(role)
                changed = True
                continue
            try:
                reply = t3.call(ids[role], "notice", key=key, message=notice["text"])
                if reply.get("outcome") == "deferred":
                    continue
                if reply.get("outcome") != "queued":
                    raise RuntimeError("unconfirmed quota notice")
                remaining.remove(role)
                changed = True
            except (KeyError, RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                print(f"{role}: quota notice unavailable or unverified")
                ok = False
        if remaining:
            notice["pendingTargets"] = remaining
        else:
            pending.pop(key, None)
            changed = True
    if changed:
        save()
    return ok
