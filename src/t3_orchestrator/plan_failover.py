"""Rotate T3 Hub and Second Mate models using included plan quota, without a model call."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

from t3_orchestrator import ownership, routine_host
from t3_orchestrator.config import (
    JS_DIR,
    config_dir,
    is_paused,
    load_hierarchy,
    state_dir,
    t3_db_path,
    t3_home,
)
from t3_orchestrator.provider_cli import quota_command

COOLDOWN = 30 * 60
QUOTA_MAX_AGE = 5 * 60
IDLE = {"idle", "completed", "failed", "interrupted", "cancelled", "rolled_back"}
LIMIT = re.compile(
    r"(?i)\b(?:usage limit (?:reached|exceeded)|(?:hit|reached|exceeded) (?:your |the )?"
    r"(?:weekly |monthly |daily |session |plan |included )?(?:usage limit|quota)|"
    r"(?:weekly |monthly |daily |session |plan |included )?quota (?:is )?(?:exhausted|exceeded|reached)|"
    r"quota[_ ]exhausted|insufficient_quota|usage_limit_reached|"
    r"out of (?:included |weekly |monthly )?(?:quota|credits|acus)|"
    r"(?:included |weekly |monthly )?acu limit (?:was )?(?:reached|exceeded)|"
    r"hit your limit|plan limit reached)\b"
)


@dataclass(frozen=True)
class Plan:
    instance: str
    scope: str
    model: str
    options: dict
    hub_model: str = ""

    def selection(self, hub):
        return dict(
            instanceId=self.instance,
            model=self.hub_model if hub and self.hub_model else self.model,
            options=[dict(id=key, value=value) for key, value in self.options.items()],
        )


DEFAULT_PLANS = {
    "claude": Plan("claudeAgent", "all_models", "claude-sonnet-5-6", {"effort": "medium"}, "claude-opus-5-6"),
    "devin": Plan(
        "acpRegistry_devin",
        "included_quota",
        "claude-opus-5-6-medium",
        {"thought_level": "medium", "speed": "standard"},
    ),
    "codex": Plan(
        "codex",
        "all_models",
        "gpt-6.2-sol",
        {"reasoningEffort": "medium", "serviceTier": "default"},
        "gpt-6.3-astra",
    ),
    "agy": Plan("antigravity", "gemini", "gemini-4-neon", {"thought_level": "high"}),
    "grok": Plan("cursor", "all_products", "grok-4.7", {"reasoning_effort": "high", "fastMode": False}),
}
PLANS = dict(DEFAULT_PLANS)
PROVIDER = {plan.instance: lane for lane, plan in PLANS.items()}
DRIVERS = {plan.instance: plan.instance for plan in PLANS.values()}
DRIVERS["acpRegistry_devin"] = "acpRegistry"
HUB_ORDER = ("claude", "devin", "codex", "agy", "grok")
MATE_ORDER = ("devin", "claude", "codex", "agy", "grok")


def failover_config_dir() -> Path:
    return config_dir() / "plan-failover"


def failover_state_dir() -> Path:
    return state_dir() / "plan-failover"


def load_settings() -> dict:
    path = config_dir() / "failover.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid failover config at {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"invalid failover config at {path}: expected JSON object")
    return data


@dataclass(frozen=True)
class Quota:
    percent: float | None = None
    runway: float | None = None
    reset: float | None = None
    floors: tuple = ()
    signed_out: bool = False
    refreshed: float | None = None
    hard_exhaustion: bool = False

    def blocked_reset(self, lane, hub):
        if self.reason(lane, hub) is None:
            return None
        blockers = [reset for percent, reset in self.floors if below_floor(percent, lane, hub)]
        if blockers and any(reset is None for reset in blockers):
            return None
        return max(blockers) if blockers else self.reset

    def reason(self, lane, hub):
        if self.signed_out:
            return "signed out"
        if self.percent is None:
            return "quota unavailable"
        if self.percent <= 0 or self.hard_exhaustion:
            return "quota exhausted"
        if below_floor(self.percent, lane, hub):
            return f"{self.percent:g}% left"
        if self.runway is not None and self.runway < 900:
            return f"{int(self.runway // 60)} min runway"
        return None


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def below_floor(percent, lane, hub):
    if lane == "grok":
        return percent <= 40
    if lane == "claude" and not hub:
        return percent < 20
    return percent <= 10


def model_rows(availability, lane, model):
    wanted = re.sub(r"[^a-z0-9]", "", model.lower())
    for row in availability:
        scope = row.get("scope", "")
        if lane == "claude" and scope in {"seven_day_opus", "seven_day_sonnet"}:
            if scope.removeprefix("seven_day_") in model.lower():
                yield row
        elif lane in {"claude", "codex"} and scope.startswith("model:"):
            scoped = re.sub(r"[^a-z0-9]", "", scope.removeprefix("model:").lower())
            if scoped == wanted or (
                lane == "claude"
                and (
                    scoped.removeprefix("claude") == wanted.removeprefix("claude")
                    or (scoped in {"opus", "sonnet"} and scoped in wanted)
                )
            ):
                yield row


def quotas(payload, now, hub=False, selection=None):
    if not isinstance(payload.get("providers"), list):
        raise ValueError("quota-axi returned an unexpected format")
    generated = timestamp(payload.get("generatedAt"))
    result = {lane: Quota() for lane in PLANS}
    for lane, plan in PLANS.items():
        rows = [row for row in payload["providers"] if row.get("provider") == lane]
        if len(rows) != 1:
            continue
        provider = rows[0]
        state = provider.get("state") or {}
        status = state.get("status")
        if status in ("auth_required", "not_configured", "signed_out") or provider.get("notSetUp"):
            result[lane] = Quota(signed_out=True)
            continue
        refreshed = timestamp(state.get("refreshedAt"))
        if refreshed is None and not state.get("reused"):
            refreshed = generated
        if (
            status != "fresh"
            or state.get("stale")
            or state.get("authStatus") in {"expired", "unusable", "signed_out"}
            or refreshed is None
            or not -30 <= now - refreshed <= QUOTA_MAX_AGE
        ):
            continue
        availability = (provider.get("quotaSemantics") or {}).get("effectiveAvailability", [])
        model = (
            selection["model"]
            if selection and selection["instanceId"] == plan.instance
            else plan.selection(hub)["model"]
        )
        base = next((entry for entry in availability if entry.get("scope") == plan.scope), {})
        applicable = [*model_rows(availability, lane, model), base]
        if lane == "codex" and "spend_control" in (base.get("boundedBy") or []):
            continue
        if any(
            row.get("status") != "known" or number(row.get("effectivePercentRemaining")) is None
            for row in applicable
        ):
            continue
        row = min(applicable, key=lambda entry: entry["effectivePercentRemaining"])
        percent = row["effectivePercentRemaining"]
        if not 0 <= percent <= 100:
            continue
        projection = row.get("runway") or {}
        projected_end = timestamp(projection.get("projectedExhaustedAt"))
        runway = None
        if projection.get("status") == "exhausted_now":
            runway = 0
        elif (
            projection.get("status") == "projected_exhaustion"
            and projection.get("projectionConfidence") == "established"
        ):
            seconds = number(projection.get("usableRunwaySeconds"))
            if projected_end is not None:
                seconds = projected_end - now
            elif seconds is not None:
                seconds -= max(0, now - refreshed)
            if seconds is not None:
                runway = max(0, seconds)
        windows = {window.get("id"): window for window in provider.get("windows", [])}
        tight = set(row.get("limitingWindowIds") or [])
        if runway is not None and runway < 900 and projection.get("limitingWindowId"):
            tight.add(projection["limitingWindowId"])
        resets = [timestamp(windows.get(key, {}).get("resetsAt")) for key in tight]
        reset = max((value for value in resets if value is not None and value > now), default=None)
        if any(value is not None and value <= now for value in resets) and reset is None and percent <= 40:
            continue
        floors = []
        for key in row.get("boundedBy", []):
            window = windows.get(key, {})
            remaining = number(window.get("percentRemaining"))
            if remaining is not None:
                boundary = timestamp(window.get("resetsAt"))
                floors.append((remaining, boundary if boundary and boundary > now else None))
        result[lane] = Quota(
            percent,
            runway,
            reset,
            tuple(floors),
            refreshed=refreshed,
            hard_exhaustion=projection.get("status") == "exhausted_now",
        )
    return result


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


def thread_ids(path: Path | None = None, managed_names: tuple[str, ...] | None = None):
    """Return {role: thread_id} for explicitly managed failover roles only."""
    ids, _, managed = load_hierarchy(path)
    allowlist = managed_names if managed_names is not None else managed
    if not allowlist:
        raise ValueError("hierarchy config must explicitly list managed_failover_roles")
    selected = {name: ids[name] for name in allowlist if name in ids}
    if len(selected) != len(allowlist) or "hub" not in selected or len(set(selected.values())) != len(selected):
        raise ValueError("hierarchy config must identify all distinct managed threads including hub")
    return selected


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
        and LIMIT.search(snapshot.get("error") or "")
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
    denied = history.setdefault("rejectedUntil", {})
    for candidate in order:
        unavailable = reason(candidate)
        recovery = plans[candidate].blocked_reset(candidate, hub)
        if unavailable and recovery:
            recover_after[candidate] = recovery
        elif unavailable and unavailable != "quota unavailable" and recover_after.get(candidate, now) < now:
            recover_after.pop(candidate)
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
        if preferred not in available or boundary is None or now < boundary:
            continue
        if not hub and (preferred == hub_lane or (lane != hub_lane and counts[preferred] >= counts[lane])):
            continue
        return preferred, "preferred plan reset", boundary
    return None, "current plan usable", None


def parse_result(result):
    if result.returncode:
        if "T3 local-tool API contract changed" in result.stderr:
            raise RuntimeError("T3 local-tool API contract changed; plan failover is held")
        raise RuntimeError(f"local command exited {result.returncode}")
    try:
        return json.loads(result.stdout)
    except ValueError:
        for line in reversed(result.stdout.splitlines()):
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
        raise


def read_quotas(max_age="2m"):
    binary, env = quota_command()
    if not binary:
        raise RuntimeError("quota-axi unavailable")
    return parse_result(
        subprocess.run(
            [binary, "--json", "--no-credential-refresh", "--max-age", max_age, "--provider", ",".join(PLANS)],
            env=env,
            capture_output=True,
            text=True,
            timeout=50,
            stdin=subprocess.DEVNULL,
        )
    )


def reserve_delivery(state, key, role, thread, kind, now, message, failure=None):
    """Persist before queueing. A lost acknowledgement must not cause a replay."""
    pending = state.setdefault("pendingStarts", {})
    marker = "unconfirmed:" + key
    if marker in pending:
        raise RuntimeError("delivery already attempted")
    pending[marker] = dict(
        role=role,
        thread=thread,
        kind=kind,
        at=now,
        key=key,
        digest=hashlib.sha256(message.encode()).hexdigest(),
        failure=failure,
    )
    return marker


def projected_start(db, receipt):
    key = receipt["key"]
    if not re.fullmatch(r"[0-9a-f]{24}", key):
        return False
    suffix = ":thread-send:" + key
    rows = db.execute(
        """
        SELECT m.message_id, m.run_id, m.created_at,
               json_extract(m.payload_json, '$.text'),
               json_extract(m.payload_json, '$.createdBy'),
               json_extract(m.payload_json, '$.creationSource'),
               EXISTS (SELECT 1 FROM orchestration_v2_projection_run_attempts a
                       WHERE a.thread_id=m.thread_id AND a.run_id=m.run_id
                         AND a.status IN ('running','completed','failed','interrupted'))
          FROM orchestration_v2_projection_messages m
         WHERE m.thread_id=? AND m.role='user' AND m.streaming=0
           AND substr(m.message_id, -length(?))=? LIMIT 2
    """,
        (receipt["thread"], suffix, suffix),
    ).fetchall()
    if len(rows) != 1:
        return False
    mid, run, created, text, author, source, started = rows[0]
    at = timestamp(created)
    return bool(
        re.fullmatch(r"message:mcp:[^:]+:thread-send:" + key, mid)
        and started
        and run
        and run != receipt.get("failure")
        and at is not None
        and at >= receipt["at"] - 1
        and (author, source) == ("agent", "mcp")
        and isinstance(text, str)
        and hashlib.sha256(text.encode()).hexdigest() == receipt["digest"]
    )


def started_messages(db, receipts):
    """An unrelated later turn does not prove a queued message ran."""
    found = set()
    for mid, receipt in receipts.items():
        if mid.startswith("unconfirmed:"):
            if mid == "unconfirmed:" + receipt["key"] and projected_start(db, receipt):
                found.add(mid)
            continue
        row = db.execute(
            """
            SELECT m.run_id FROM orchestration_v2_projection_messages m
            JOIN orchestration_v2_projection_run_attempts a
              ON a.thread_id=m.thread_id AND a.run_id=m.run_id
            WHERE m.thread_id=? AND m.message_id=? AND m.role='user' AND m.streaming=0
              AND a.status IN ('running','completed','failed','interrupted')
            LIMIT 1
        """,
            (receipt["thread"], mid),
        ).fetchone()
        if row and row[0] and receipt.get("run") in (None, row[0]):
            found.add(mid)
    return found


def remember_start(state, reply, role, thread, kind, now):
    mid = reply.get("messageId")
    pending = state.setdefault("pendingStarts", {})
    if not isinstance(mid, str) or not mid.strip() or mid in pending:
        raise RuntimeError("missing or duplicate delivery receipt")
    pending[mid] = dict(role=role, thread=thread, kind=kind, at=now, run=reply.get("runId"))


class T3:
    def __init__(self):
        app = os.environ.get("PLAN_FAILOVER_T3_APP")
        if not app:
            apps = sorted(Path("/Applications").glob("T3 Code*.app"))
            if len(apps) != 1:
                raise RuntimeError("set PLAN_FAILOVER_T3_APP to the installed T3 app")
            app = apps[0]
        contents = Path(app) / "Contents"
        self.executable = contents / "MacOS" / Path(app).stem
        self.bundle = contents / "Resources/app.asar/apps/server/dist"
        self.helper = JS_DIR / "plan-failover-t3.mjs"

    def started(self, receipts):
        with closing(sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            return started_messages(db, receipts)

    def eligible(self, ids, snapshots):
        keys = [(hub, lane) for hub in (True, False) for lane in PLANS]
        targets = [
            dict(driver=DRIVERS[PLANS[lane].instance], selection=PLANS[lane].selection(hub))
            for hub, lane in keys
        ]
        for snapshot in snapshots.values():
            selection = snapshot["selection"]
            targets.append(dict(driver=DRIVERS.get(selection["instanceId"]), selection=selection))
        flags = self.call(ids["hub"], "catalog", targets=targets)["allowed"]
        if not isinstance(flags, list) or len(flags) != len(targets) or any(type(f) is not bool for f in flags):
            raise ValueError("invalid T3 catalog response")
        current = dict(zip(snapshots, flags[len(keys) :]))
        return current, {
            name: {lane for (hub, lane), ok in zip(keys, flags) if ok and hub == (name == "hub")}
            for name in snapshots
        }

    def call(self, thread_id, operation="read", snapshot=None, **kwargs):
        request = dict(threadId=thread_id, operation=operation, **kwargs)
        if snapshot is not None:
            target = kwargs.get("selection", snapshot["selection"])
            request["driver"] = DRIVERS[target["instanceId"]]
            thread = snapshot["thread"]
            request.update(
                expectedRunId=thread.get("latestRunId"),
                expectedActiveRunId=thread.get("activeRunId"),
                expectedSelection=snapshot["selection"],
            )
        environment = {**os.environ, "ELECTRON_RUN_AS_NODE": "1"}
        local = Path.home() / ".t3"
        override = environment.get("T3CODE_HOME")
        if operation != "probe" and override and Path(override).resolve() != local.resolve():
            raise RuntimeError("T3 environment differs from the local receipt database")
        environment["T3CODE_HOME"] = str(t3_home())
        return parse_result(
            subprocess.run(
                [str(self.executable), str(self.helper), str(self.bundle)],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                timeout=15,
                env=environment,
            )
        )


def save_state(path: Path, state):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(state, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def routines_active(pause_file: Path | str | None = None) -> bool:
    if pause_file is None:
        pause_file = load_settings().get("pause_file")
    return not is_paused(pause_file)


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


def display_reset(reset):
    return datetime.fromtimestamp(reset).astimezone().isoformat(timespec="minutes") if reset else "unknown"


def event_key(*values):
    return hashlib.sha256("\n".join(str(value) for value in values).encode()).hexdigest()[:24]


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
    for name in ids:
        if name not in enabled or name not in snapshots:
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
                    history.get("recoverAfter", {}).pop(current_lane(snapshot), None)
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
            if not eligible[name] or (lane and not current[name] and not destination):
                print(f"{name}: T3 catalog blocks routing ({reason})")
                errors = True
                continue
            if destination and destination != lane:
                target = PLANS[destination].selection(name == "hub")
                old = snapshot["selection"]
                key = event_key(name, now, fingerprint(old), fingerprint(target))
                line = (
                    f"[plan-failover] {name} {old['instanceId']}/{old['model']} -> "
                    f"{target['instanceId']}/{target['model']}. {reason}. Reset {display_reset(reset)}."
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch-active", action="store_true", help="check a turn near its limit every few seconds")
    parser.add_argument("--dry-run", action="store_true", help="read real quota and threads without changing them")
    parser.add_argument(
        "--check-adapter",
        action="store_true",
        help="validate installed CLI bindings without connecting to T3 or reading quota",
    )
    args = parser.parse_args(argv)
    if args.check_adapter:
        if args.dry_run or args.watch_active:
            parser.error("--check-adapter takes no other options")
        try:
            result = T3().call(None, "probe")
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            print("T3 adapter unavailable. Check the installed desktop build and CLI bindings.")
            return 1
        if result != {"outcome": "compatible", "contract": 1}:
            print("Unrecognized T3 adapter probe response.")
            return 1
        print("T3 CLI bindings verified offline. No thread or quota calls.")
        return 0
    cfg_dir = failover_config_dir()
    if not args.dry_run and (cfg_dir / "disabled").exists():
        print("plan-failover: disabled")
        return 0
    role_files = {"hub": cfg_dir / "enable-hub", "mates": cfg_dir / "enable-mates"}
    if not args.dry_run and not any(path.is_file() for path in role_files.values()):
        print("plan-failover: no roles enabled")
        return 0
    if not args.dry_run and not routine_host.active():
        print(routine_host.BLOCK)
        return 1
    ids = thread_ids()
    roles = {name for name in ids if args.dry_run or role_files["hub" if name == "hub" else "mates"].is_file()}
    if not roles:
        print("plan-failover: no roles enabled")
        return 0
    st_dir = failover_state_dir()
    st_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (st_dir / "owner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if not routines_active():
            print("plan-failover: held for pause")
            return 0
        ledger = st_dir / "state.json"
        state = json.loads(ledger.read_text()) if ledger.exists() else {}
        data = read_quotas()

        def enabled(name):
            role_enabled = (
                any(path.is_file() for path in role_files.values())
                if name == "report"
                else role_files["hub" if name == "hub" else "mates"].is_file()
            )
            return role_enabled and not (cfg_dir / "disabled").exists() and routine_host.active() and routines_active()

        controller = T3()
        deadline = time.monotonic() + 105
        while True:
            now = time.time()
            urgent = set()

            def plans_for(name, selection):
                return quotas(data, now, hub=name == "hub", selection=selection)

            result = run_cycle(
                controller,
                ids,
                roles,
                plans_for,
                state,
                lambda: save_state(ledger, state),
                now,
                not args.dry_run,
                enabled,
                urgent,
            )
            if not (args.watch_active and not args.dry_run and urgent and time.monotonic() < deadline and enabled("report")):
                return 0 if result else 1
            time.sleep(3)
            data = read_quotas("30s")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"plan-failover: check failed ({type(error).__name__})")
        raise SystemExit(1)
