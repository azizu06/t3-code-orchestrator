"""Record how each model did on real work, and read it back for later picks."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from t3_orchestrator.config import state_dir, t3_db_path
from t3_orchestrator.model_table import slug

RESULTS = ("pass", "fail", "refused", "quota", "completed", "cancelled")
REFUSED = re.compile(r"\b403\b|can't help with that request|terms of service|content policy", re.I)
QUOTA = re.compile(r"quota|rate limit|usage limit|weekly usage|credits? exhaust|\b429\b", re.I)
KIND = re.compile(r"ROUTE v1 .*?kind=(\S+)(?:.*?difficulty=(\w+))?")
EFFORT_IDS = ("thought_level", "effort", "reasoningEffort", "reasoning_effort")
OWN_RUN = re.compile(r"(?:work|review)(?:%(?:25)?3A|:)\d+$")
WINDOW = 14 * 86400
CODE_KINDS = {"mechanical", "bounded-impl", "engineering", "ui", "architecture"}


def log_path() -> Path:
    return state_dir() / "model-outcomes.jsonl"


def read() -> list[dict]:
    path = log_path()
    return [json.loads(line) for line in path.read_text().splitlines() if line] if path.is_file() else []


def append(rows: list[dict]) -> int:
    """Append rows whose id is new. Return how many were added."""
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    seen = {row["id"] for row in read()}
    fresh = [row for row in rows if row["id"] not in seen]
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        for row in fresh:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    return len(fresh)


def seconds(value: str | None) -> float | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None


def classify(status: str, text: str) -> str:
    if status == "completed":
        return "completed"
    if status in ("interrupted", "cancelled"):
        return "cancelled"
    if REFUSED.search(text):
        return "refused"
    return "quota" if QUOTA.search(text) else "fail"


def row(ident, source, plan, model, effort, started, ended, result, prompt="", **extra) -> dict:
    kind = KIND.search(prompt or "")
    return {
        "id": ident,
        "source": source,
        "plan": plan,
        "model": slug(model or ""),
        "effort": effort,
        "kind": kind[1] if kind else None,
        "difficulty": kind[2] if kind else None,
        "at": ended or started,
        "minutes": round((ended - started) / 60, 1) if started and ended else None,
        "result": result,
        **extra,
    }


def from_t3(plans: dict, since: float) -> list[dict]:
    """Read finished T3 child tasks. The database is opened read-only."""
    by_provider = {plan["provider"]: name for name, plan in plans.items() if plan.get("provider")}
    by_provider["cursor"] = "grok"
    path = t3_db_path()
    if not path.is_file():
        return []
    rows = []
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as db:
        for (raw,) in db.execute(
            "SELECT payload_json FROM orchestration_v2_projection_subagents "
            "WHERE origin='app_owned' AND status IN ('completed','failed','interrupted','cancelled') AND started_at>=?",
            (datetime.fromtimestamp(since).astimezone().isoformat(),),
        ):
            item = json.loads(raw)
            plan = by_provider.get(item.get("providerInstanceId"))
            if not plan or OWN_RUN.search(item["id"]):
                continue
            options = (item.get("modelSelection") or {}).get("options") or []
            effort = next((o["value"] for o in options if o["id"] in EFFORT_IDS), None)
            result = classify(item["status"], str(item.get("result") or ""))
            rows.append(
                row(item["id"], "t3", plan, item.get("model"), effort, seconds(item.get("startedAt")),
                    seconds(item.get("completedAt")), result, item.get("prompt"))
            )
    return rows


def from_receipts(since: float) -> list[dict]:
    """Read plan-worker receipts, where API refusals show up only in stderr."""
    rows = []
    for meta_path in (state_dir() / "plan-workers").glob("*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        started = seconds(meta.get("started_at"))
        if meta.get("state") != "finished" or not started or started < since:
            continue
        stderr = meta_path.with_name("stderr.log")
        text = stderr.read_text(errors="replace")[-4000:] if stderr.is_file() else ""
        result = "completed" if meta.get("exit_code") == 0 else classify("failed", text)
        rows.append(
            row("plan-worker:" + meta_path.parent.name, "plan-worker", meta["plan"], meta["model"], meta["effort"],
                started, seconds(meta.get("finished_at")), result, meta.get("route", ""))
        )
    return rows


def collect(plans: dict, days: int = 14) -> int:
    since = time.time() - days * 86400
    return append(from_t3(plans, since) + from_receipts(since))


def typical(rows: list[dict]) -> tuple[float, float] | None:
    """Return the median and 90th percentile minutes of finished work, once there is enough of it."""
    times = sorted(r["minutes"] for r in rows if r["minutes"] and r["result"] in ("pass", "completed"))
    return (times[len(times) // 2], times[int(len(times) * 0.9)]) if len(times) >= 10 else None


def record(rows: list[dict], plan: str, model: str, kind: str | None = None, now: float | None = None) -> dict:
    """Summarize recent results on code or on other work. Quota stops and cancellations say nothing about the model."""
    cutoff = (time.time() if now is None else now) - WINDOW
    mine = [
        r for r in rows
        if r["plan"] == plan and r["model"] == model and (r["at"] or 0) >= cutoff
        and (not kind or not r.get("kind") or (r["kind"] in CODE_KINDS) == (kind in CODE_KINDS))
    ]
    good = sum(r["result"] in ("pass", "completed") for r in mine)
    bad = sum(r["result"] in ("fail", "refused") for r in mine)
    times = sorted(r["minutes"] for r in mine if r["minutes"] and r["result"] in ("pass", "completed"))
    return {
        "good": good,
        "verified": sum(r["result"] == "pass" for r in mine),
        "bad": bad,
        "refused": sum(r["result"] == "refused" for r in mine),
        "quota": sum(r["result"] == "quota" for r in mine),
        "median_minutes": times[len(times) // 2] if times else None,
        "demoted": bad >= 2 and bad / (good + bad) >= 0.15,
    }
