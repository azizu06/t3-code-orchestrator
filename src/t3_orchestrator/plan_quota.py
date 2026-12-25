"""Plan lanes and included-quota readings for plan failover."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import re
import subprocess

from t3_orchestrator.provider_cli import quota_command

COOLDOWN = 30 * 60
QUOTA_MAX_AGE = 5 * 60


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
EFFORT_OPTION = {
    "claude": "effort",
    "devin": "thought_level",
    "codex": "reasoningEffort",
    "agy": "thought_level",
    "grok": "reasoning_effort",
}
HUB_ORDER = ("claude", "devin", "codex", "agy", "grok")
MATE_ORDER = ("devin", "claude", "codex", "agy", "grok")


@dataclass(frozen=True)
class QuotaWindow:
    key: str
    label: str
    percent: float | None
    reset: float | None


@dataclass(frozen=True)
class Quota:
    percent: float | None = None
    runway: float | None = None
    reset: float | None = None
    floors: tuple = ()
    signed_out: bool = False
    refreshed: float | None = None
    reused: bool = False
    hard_exhaustion: bool = False
    ended: bool = False
    windows: tuple = ()

    def blocked_reset(self, lane, hub):
        if self.reason(lane, hub) is None:
            return None
        if self.windows:
            blockers = [
                window.reset
                for window in self.windows
                if window.percent is not None and below_floor(window.percent, lane, hub)
            ]
        else:
            blockers = [reset for percent, reset in self.floors if below_floor(percent, lane, hub)]
        if blockers and any(reset is None for reset in blockers):
            return None
        return max(blockers) if blockers else self.reset

    def reason(self, lane, hub):
        if self.ended:
            return "plan ended"
        if self.signed_out:
            return "signed out"
        if self.percent is None:
            return "quota unavailable"
        unknown_window = False
        for window in self.windows:
            if window.percent is None:
                unknown_window = True
                continue
            if window.percent <= 0:
                return "quota exhausted"
            if below_floor(window.percent, lane, hub):
                label = f"{window.label} " if window.label else ""
                return f"{label}{window.percent:g}% left"
        if self.percent <= 0 or self.hard_exhaustion:
            return "quota exhausted"
        if below_floor(self.percent, lane, hub):
            return f"{self.percent:g}% left"
        if self.runway is not None and self.runway < 900:
            return f"{int(self.runway // 60)} min runway"
        if unknown_window:
            return "quota unavailable"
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


def quotas(payload, now, hub=False, selection=None, ended=()):
    if not isinstance(payload.get("providers"), list):
        raise ValueError("quota-axi returned an unexpected format")
    generated = timestamp(payload.get("generatedAt"))
    result = {lane: Quota() for lane in PLANS}
    for lane, plan in PLANS.items():
        if lane in ended:
            result[lane] = Quota(ended=True)
            continue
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
        bounded = []
        for entry in applicable:
            for key in entry.get("boundedBy", []):
                if key not in bounded:
                    bounded.append(key)
        if not bounded:
            bounded = list(row.get("limitingWindowIds") or [])
        floors = []
        quota_windows = []
        for key in bounded:
            window = windows.get(key, {})
            remaining = number(window.get("percentRemaining"))
            boundary = timestamp(window.get("resetsAt"))
            boundary = boundary if boundary and boundary > now else None
            if remaining is not None:
                floors.append((remaining, boundary))
            quota_windows.append(
                QuotaWindow(
                    str(key),
                    str(window.get("label") or ""),
                    remaining,
                    boundary,
                )
            )
        result[lane] = Quota(
            percent,
            runway,
            reset,
            tuple(floors),
            refreshed=refreshed,
            reused=bool(state.get("reused")),
            hard_exhaustion=projection.get("status") == "exhausted_now",
            windows=tuple(quota_windows),
        )
    return result


def display_reset(reset):
    return datetime.fromtimestamp(reset).astimezone().isoformat(timespec="minutes") if reset else "unknown"


def format_quota_windows(windows):
    parts = []
    for window in windows:
        percent = "unknown" if window.percent is None else f"{window.percent:g}%"
        label = window.label or window.key or "window"
        parts.append(f"{label} {percent} left, reset {display_reset(window.reset)}")
    return "; ".join(parts)


def event_key(*values):
    return hashlib.sha256("\n".join(str(value) for value in values).encode()).hexdigest()[:24]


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
