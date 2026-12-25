"""Choose the plan, model, effort, fallback and reviewer for one piece of work."""
from __future__ import annotations

from collections import Counter

from t3_orchestrator import outcomes
from t3_orchestrator.model_table import EFFORTS, TIERS, find
from t3_orchestrator.plan_capacity import Context

KIN = {"cognition": "kimi"}


def family(vendor: str) -> str:
    return KIN.get(vendor, vendor)


def effort_for(row: dict, wanted: str, config: dict) -> str:
    """Return the closest supported effort at or under the cap for this line."""
    caps = config["effort_cap"]
    ceiling = min(EFFORTS.index(wanted), EFFORTS.index(caps.get(row["line"], caps["*"])))
    usable = [e for e in row["efforts"] if EFFORTS.index(e) <= ceiling]
    return usable[-1] if usable else (row["efforts"] or [wanted])[0]


def problem(row: dict, task: dict, context: Context) -> str | None:
    """Return why this model may not take this task, or None."""
    config, plan = context.config, row["plan"]
    quota = context.quota.get(plan) or {"blocked": "quota unavailable or stale"}
    if quota["blocked"]:
        return quota["blocked"]
    hosts = [set(config["host_only"][need]) for need in task["needs"]]
    if any(plan not in host for host in hosts):
        return f"{plan} has no tools for {', '.join(task['needs'])}"
    if not row["latest"]:
        return "a newer version is available"
    if row["tier"] is None or TIERS.index(row["tier"]) < TIERS.index(task["difficulty"]):
        return f"no cited score reaches the {task['difficulty']} tier"
    if task["kind"] == "writing":
        return None if row["line"] in config["writing_lines"] else "not a writing model"
    cap = config["cost_cap"].get(task["difficulty"])
    if cap is not None and (row["relative_cost"] is None or row["relative_cost"] > cap):
        return f"costs more than {task['difficulty']} work needs"
    return None


def share(context: Context, plan: str) -> float:
    """Weight a plan by the quota it would leave unused. A plan ahead of its pace gets very little."""
    priority = context.quota[plan]["priority"] or 0
    return max(priority, 1.0) if priority > 0 else 0.25


def strength(row: dict) -> float:
    return row["scores"].get("aa", {}).get("score") or row["scores"].get("frontiercode", {}).get("score") or 0


def choose(task: dict, context: Context, load: Counter, avoid=lambda row: False) -> dict | None:
    """Return the best allowed model row for this task given the work already assigned."""
    rows = [row for row in context.models if not problem(row, task, context) and not avoid(row)]
    if not rows:
        return None
    lines = context.config["writing_lines"]

    def key(row):
        plan = row["plan"]
        fit = (row["relative_cost"], -strength(row)) if task["difficulty"] in ("easy", "medium") else (
            -strength(row), row["relative_cost"])
        return (
            outcomes.record(context.history, plan, row["model"], task["kind"])["demoted"],
            bool(context.config["plans"][plan].get("last")),
            (load[plan] + 1) / share(context, plan),
            lines.index(row["line"]) if task["kind"] == "writing" else 0,
            *fit,
        )

    return min(rows, key=key)


def keeps(row: dict, task: dict, context: Context, load: Counter) -> str | None:
    """Return why the planner's own pick should give way, or None to keep it."""
    reason = problem(row, task, context)
    if reason:
        return reason
    if outcomes.record(context.history, row["plan"], row["model"], task["kind"])["demoted"]:
        return "it failed or refused too often on our recent work"
    best = choose(task, context, load)
    plans = context.config["plans"]
    if plans[row["plan"]].get("last") and not plans[best["plan"]].get("last"):
        return f"{best['plan']} has quota, so the small {row['plan']} plan is saved"
    mine, theirs = share(context, row["plan"]), share(context, best["plan"])
    spare = mine >= 1 and not load[row["plan"]]
    if not spare and (load[row["plan"]] + 1) / mine > 2 * (load[best["plan"]] + 1) / theirs:
        return f"{best['plan']} would leave more quota unused"
    return None


def as_route(row: dict, effort: str) -> dict:
    return {"plan": row["plan"], "model": row["model"], "id": row["id"], "effort": effort, "vendor": row["vendor"]}


def assign(task: dict, context: Context, load: Counter) -> list[str]:
    """Set pick, fallback and reviewer on one task. Keep the planner's valid choices."""
    notes, config = [], context.config
    asked = task["pick"]
    row = find(context.models, asked["plan"], asked["model"]) if asked else None
    why = "unknown model" if asked and not row else keeps(row, task, context, load) if row else None
    if why or not row:
        row = choose(task, context, load)
        if asked and row:
            notes.append(f"{task['id']} moved from {asked['plan']} {asked['model']} to {row['plan']} {row['model']}: {why}")
    if not row:
        task.update(pick=None, fallback=None, reviewer=None)
        task.setdefault("hold", "no plan can take it now")
        return [f"{task['id']} is held: no plan can take it now"]
    wanted = asked["effort"] if asked else config["effort"][task["difficulty"]]
    task["pick"] = as_route(row, effort_for(row, wanted, config))
    load[row["plan"]] += 1

    def second(asked_route, target, avoid, prefer):
        found = find(context.models, asked_route["plan"], asked_route["model"]) if asked_route else None
        if not found or avoid(found) or problem(found, target, context):
            found = choose(target, context, load, lambda r: avoid(r) or not prefer(r)) or choose(target, context, load, avoid)
        level = asked_route["effort"] if asked_route else config["effort"][target["difficulty"]]
        return as_route(found, effort_for(found, level, config)) if found else None

    def same_seat(r):
        return (r["plan"], r["model"]) == (row["plan"], row["model"])

    task["fallback"] = second(task["fallback"], task, same_seat, lambda r: r["plan"] != row["plan"])
    level = max(task["difficulty"], "medium", key=TIERS.index)
    review = {**task, "kind": "review", "difficulty": level, "needs": []}
    task["reviewer"] = second(
        task["reviewer"], review, lambda r: family(r["vendor"]) == family(row["vendor"]), lambda r: r["plan"] != row["plan"]
    )
    return notes
