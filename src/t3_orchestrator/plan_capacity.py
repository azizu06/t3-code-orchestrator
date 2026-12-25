"""What this machine and these subscriptions can take right now: quota, slots and memory."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

from t3_orchestrator import outcomes, route
from t3_orchestrator.config import t3_db_path


@dataclass
class Context:
    config: dict
    models: list
    quota: dict
    history: list = field(default_factory=list)
    live: Counter = field(default_factory=Counter)
    busy: dict = field(default_factory=dict)
    free_percent: float | None = None
    total_gb: float = 0.0

    def open_plans(self) -> dict:
        return {plan: row for plan, row in self.quota.items() if not row["blocked"]}


def plan_quota(config: dict, providers: list, ended: set | None = None) -> dict:
    """Return {plan: {percent, priority, resets_at, blocked}} from live quota rows."""
    ended = route.ended_providers() if ended is None else ended
    by_name = {item.get("provider"): item for item in providers}
    result = {}
    for plan, settings in config["plans"].items():
        item = by_name.get(plan) or {}
        rows = (item.get("quotaSemantics") or {}).get("effectiveAvailability") or []
        row = next((r for r in rows if r.get("scope") == settings["scope"]), {})
        percent, runway = row.get("effectivePercentRemaining"), row.get("runway") or {}
        limits = set(row.get("limitingWindowIds") or [])
        resets = sorted(w["resetsAt"] for w in item.get("windows") or [] if w.get("id") in limits and w.get("resetsAt"))
        blocked = None
        if (item.get("state") or {}).get("stale") or percent is None:
            blocked = "quota unavailable or stale"
        elif plan in ended:
            blocked = "the plan has ended"
        elif percent <= 0 or runway.get("status") == "exhausted_now":
            blocked = "quota spent"
        elif percent < settings["floor"]:
            blocked = f"{percent}% left, needs {settings['floor']}%"
        elif (
            runway.get("status") == "projected_exhaustion"
            and (runway.get("usableRunwaySeconds") or 0) < config["min_runway_seconds"]
        ):
            blocked = "quota runs out before the work would finish"
        result[plan] = {
            "percent": percent,
            "priority": (row.get("selection") or {}).get("spendPriority"),
            "resets_at": resets[0] if resets else None,
            "blocked": blocked,
        }
    return result


def memory() -> tuple[float | None, float]:
    """Return (free percent, total GB) for this machine."""
    try:
        if sys.platform == "darwin":
            text = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True, timeout=10).stdout
            total = int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout)
            return float(re.search(r"free percentage: (\d+)%", text)[1]), total / 2**30
        fields = dict(re.findall(r"^(\w+):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
        total = int(fields["MemTotal"])
        return 100 * int(fields["MemAvailable"]) / total, total / 2**20
    except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError):
        return None, 0.0


def live_workers(config: dict) -> Counter:
    """Count running T3 child tasks per plan from T3's read-only projection."""
    by_provider = {plan["provider"]: name for name, plan in config["plans"].items() if plan.get("provider")}
    path, live = t3_db_path(), Counter()
    if not path.is_file():
        return live
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as db:
        for provider, count in db.execute(
            "SELECT provider_instance_id, count(*) FROM orchestration_v2_projection_subagents "
            "WHERE status IN ('running','queued','starting','preparing') GROUP BY 1"
        ):
            if provider in by_provider:
                live[by_provider[provider]] += count
    return live


def room(context: Context) -> tuple[int, str | None]:
    """Return how many workers memory allows now, and the reason when it allows none."""
    limits = context.config["memory"]
    if context.free_percent is None:
        return 1, "free memory is unknown, so one worker at a time"
    spare = context.free_percent - limits["min_free_percent"]
    if spare < 0:
        return 0, f"{context.free_percent:.0f}% memory free, needs {limits['min_free_percent']}%"
    return max(1, int(spare / 100 * context.total_gb / limits["gb_per_task"])), None


def context_now(config: dict, models: list, busy: dict | None = None) -> Context:
    free, total = memory()
    try:
        quota = plan_quota(config, route.quota_providers())
    except ValueError:
        quota = plan_quota(config, [])
    return Context(config, models, quota, outcomes.read(), live_workers(config), busy or {}, free, total)
