"""Quota-aware default plan selection for First Mate launches."""
from __future__ import annotations

import json
import re
import subprocess
import time
from typing import Any

from t3_orchestrator.plan_quota import PLANS, Quota, model_rows, number, quotas, timestamp
from t3_orchestrator.provider_cli import quota_command
from t3_orchestrator.recovery import default_plan_selector
from t3_orchestrator.t3_client import T3Client

PLAN_WORDS = {
    "devin": "devin",
    "codex": "codex",
    "claude": "claude",
    "gemini": "agy",
    "antigravity": "agy",
    "agy": "agy",
    "grok": "grok",
}
PLAN_WORD_RE = re.compile(r"\b(devin|codex|claude|gemini|antigravity|agy|grok)\b", re.I)
NEGATION_RE = re.compile(r"\b(?:not|avoid|except|without|no)(?:\s+\w+){0,3}\s+$", re.I)


def brief_plan_preference(text: str | None) -> str | None:
    if not text:
        return None
    for match in PLAN_WORD_RE.finditer(text):
        prefix = text[max(0, match.start() - 32):match.start()]
        if NEGATION_RE.search(prefix):
            continue
        return PLAN_WORDS[match.group(1).lower()]
    return None


def pick_default_selection(
    client: T3Client,
    explicit_model: str | None,
    *,
    brief: str | None = None,
) -> dict[str, Any]:
    if explicit_model:
        if ":" not in explicit_model:
            raise ValueError("--model must use '<providerInstanceId>:<modelId>'")
        inst, model = explicit_model.split(":", 1)
        return {"instanceId": inst.strip(), "model": model.strip()}
    caps = client.capabilities()
    providers = caps.get("providers") or []
    preferred = brief_plan_preference(brief)
    if preferred:
        instance = PLANS[preferred].instance
        preferred_providers = [provider for provider in providers if provider.get("providerInstanceId") == instance]
        selection = default_plan_selector(None, preferred_providers)
        if selection is not None:
            return selection
    selection = default_plan_selector(None, providers)
    if selection is not None:
        return selection
    raise ValueError("no usable provider instance found in T3 orchestrator_capabilities")


def read_quota_payload() -> dict[str, Any] | None:
    binary, env = quota_command()
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, "--json", "--no-credential-refresh", "--max-age", "10m"],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
        if proc.returncode != 0:
            return None
        payload = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def last_known_quota(provider: dict[str, Any], lane: str) -> tuple[float | None, float | None]:
    plan = PLANS[lane]
    availability = (provider.get("quotaSemantics") or {}).get("effectiveAvailability") or []
    base = next((entry for entry in availability if entry.get("scope") == plan.scope), {})
    applicable = [*model_rows(availability, lane, plan.selection(False)["model"]), base]
    known = [
        row
        for row in applicable
        if row.get("status") == "known" and number(row.get("effectivePercentRemaining")) is not None
    ]
    if not known:
        return None, None
    row = min(known, key=lambda entry: entry["effectivePercentRemaining"])
    windows = {window.get("id"): window for window in provider.get("windows", [])}
    resets = [
        timestamp((windows.get(key) or {}).get("resetsAt"))
        for key in row.get("limitingWindowIds") or []
    ]
    reset = max((value for value in resets if value is not None), default=None)
    return row["effectivePercentRemaining"], reset


def plan_quota_rows(now: float | None = None) -> list[dict[str, Any]]:
    stamp = time.time() if now is None else now
    payload = read_quota_payload()
    parsed = {lane: Quota() for lane in PLANS}
    states: dict[str, dict[str, Any]] = {}
    providers: dict[str, dict[str, Any]] = {}
    if payload is not None:
        try:
            parsed = quotas(payload, stamp, hub=False)
        except ValueError:
            pass
        for provider in payload.get("providers") or []:
            if isinstance(provider, dict) and isinstance(provider.get("provider"), str):
                providers[provider["provider"]] = provider
                state = provider.get("state")
                states[provider["provider"]] = state if isinstance(state, dict) else {}
    rows = []
    for lane in PLANS:
        quota = parsed.get(lane)
        percent = getattr(quota, "percent", None)
        reset = (quota.blocked_reset(lane, False) or quota.reset) if quota is not None else None
        if percent is None and lane in providers:
            percent, reset = last_known_quota(providers[lane], lane)
        state = states.get(lane) or {}
        rows.append(
            {
                "plan": lane,
                "percent": percent,
                "reset": reset,
                "state": state.get("status") or "unavailable",
                "stale": bool(state.get("stale")),
                "reused": bool(state.get("reused")),
            }
        )
    return rows
