"""Rule checker for work plans. It may reject, delay or re-rank a plan; it never widens authority."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

from t3_orchestrator import outcomes, route
from t3_orchestrator.config import REPO_ROOT, t3_db_path
from t3_orchestrator.model_table import EFFORTS, TIERS, find

KIND_NEEDS = {"computer-use": "gui", "form-fill": "form", "image-gen": "image"}
SPLIT_REQUIRED = ("id", "title", "task", "kind", "difficulty", "writes", "after", "verify")
SPLIT_DEFAULTS = {
    "tabs": [], "needs": [], "gated": [], "check": "partial", "minutes": 10,
    "pick": None, "fallback": None, "reviewer": None,
}
RELEASES = {"send", "submit", "post", "publish", "merge", "deploy"}
VERBS = {
    "send": r"send|reply|e-?mail|dm|message",
    "submit": r"submit|apply",
    "post": r"post",
    "publish": r"publish",
    "spend": r"spend|buy|pay|purchase",
    "delete": r"delete|remove|prune|clean|trash|clear",
    "merge": r"merge",
    "deploy": r"deploy|ship",
    "account": r"sign ?up|create an? .*account|register",
}
GATED_TEXT = {
    "send": r"\bsend (?:the |an? |all |each )?(?:\w+ ){0,3}(?:e-?mails?|messages?|dms?|repl(?:y|ies))\b",
    "submit": r"\bsubmit (?:the |an? )?(?:\w+ ){0,2}(?:form|application|assignment)\b",
    "post": r"\bpost (?:the |an? )?(?:\w+ ){0,2}(?:reel|comment|reply|tweet|video)\b",
    "publish": r"\bpublish (?:the |an? |to )",
    "spend": r"\b(?:buy (?:the|it|one)|place (?:the|an) order|check ?out and pay)\b",
    "delete": r"\b(?:permanently )?(?:delete|prune) (?:the |all |any )?",
    "merge": r"\bmerge (?:the |both |all )?(?:\w+ ){0,2}(?:prs?\b|pull requests?\b|\w+ (?:in)?to main\b)",
    "deploy": r"\bdeploy (?:the |to )",
}
NEGATED = re.compile(r"\b(?:no|not|never|don't|without|nothing|zero|cannot|avoid|stop before|instead of)\b", re.I)
QUOTED = re.compile(r"[\"\u201c]([^\"\u201c\u201d]{4,600})[\"\u201d]")
KIN = {"cognition": "kimi"}
HANDOFF = 2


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


def validate(value, schema, root=None, where="plan"):
    """Check the JSON Schema keywords plan.schema.json uses. Raise ValueError on the first problem."""
    root = root or schema
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[1]]
    kinds = {"object": dict, "array": list, "string": str, "number": (int, float)}
    expected = schema.get("type")
    if expected and (not isinstance(value, kinds[expected]) or isinstance(value, bool)):
        raise ValueError(f"{where} must be {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{where} has unknown value {str(value)[:40]!r}")
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 10**9):
            raise ValueError(f"{where} has a bad length")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise ValueError(f"{where} does not match {schema['pattern']}")
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 10**9):
            raise ValueError(f"{where} has a bad number of items")
        for index, item in enumerate(value):
            validate(item, schema["items"], root, f"{where}[{index}]")
    elif isinstance(value, dict):
        missing = [key for key in schema.get("required", []) if key not in value]
        extra = [key for key in value if key not in schema["properties"]]
        if missing or (extra and schema.get("additionalProperties") is False):
            raise ValueError(f"{where} is missing {missing} or has unknown {extra}")
        for key, item in value.items():
            validate(item, schema["properties"][key], root, f"{where}.{key}")
    elif "minimum" in schema and not schema["minimum"] <= value <= schema["maximum"]:
        raise ValueError(f"{where} is out of range")


def load_plan(payload, split=False) -> list[dict]:
    """Validate a planner's or sender's plan and return its tasks with every field present."""
    schema = json.loads((REPO_ROOT / "data/plan.schema.json").read_text(encoding="utf-8"))
    if split:
        schema["properties"]["tasks"]["items"]["required"] = list(SPLIT_REQUIRED)
    validate(payload, schema)
    tasks = [deepcopy({**SPLIT_DEFAULTS, **task}) for task in payload["tasks"]]
    ids = [task["id"] for task in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("task ids repeat")
    for task in tasks:
        if any(edge["id"] not in ids or edge["id"] == task["id"] for edge in task["after"]):
            raise ValueError(f"{task['id']} waits for an unknown task")
        need = KIND_NEEDS.get(task["kind"])
        if need and need not in task["needs"]:
            task["needs"] = [*task["needs"], need]
        if task["kind"] == "writing" and task["difficulty"] in ("easy", "medium"):
            task["difficulty"] = "hard"
    return tasks


def norm(path: str) -> str:
    return re.sub(r"/\*+.*$", "", os.path.normpath(os.path.expanduser(path.strip())))


def overlap(first: list[str], second: list[str]) -> str | None:
    """Return a path both lists claim, counting a folder as every file inside it."""
    for a in map(norm, first):
        for b in map(norm, second):
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return max(a, b, key=len)
    return None


def clash(a: dict, b: dict) -> tuple[str, str] | None:
    path = overlap(a["writes"], b["writes"])
    if path:
        return "same_file", path
    tab = {t.lower() for t in a["tabs"]} & {t.lower() for t in b["tabs"]}
    return ("same_tab", tab.pop()) if tab else None


def reaches(graph: dict, start: str, goal: str) -> bool:
    return any(dep == goal or reaches(graph, dep, goal) for dep in graph[start])


def check_order(tasks: list[dict]) -> list[str]:
    """Drop waits that have no cause, add missing one-writer waits, and refuse cycles."""
    by_id, notes = {task["id"]: task for task in tasks}, []
    for task in tasks:
        kept = []
        for edge in task["after"]:
            other = by_id[edge["id"]]
            false_clash = edge["why"] in ("same_file", "same_tab") and (clash(task, other) or ("",))[0] != edge["why"]
            idle_review = edge["why"] == "review_before_merge" and not RELEASES & {g["action"] for g in task["gated"]}
            if false_clash or idle_review:
                notes.append(f"{task['id']} no longer waits for {edge['id']}: the plan shows no {edge['why']} cause")
            else:
                kept.append(edge)
        task["after"] = kept
    graph = {task["id"]: [edge["id"] for edge in task["after"]] for task in tasks}
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError:
        raise ValueError("tasks wait for each other in a circle") from None
    for index, later in enumerate(tasks):
        for earlier in tasks[:index]:
            found = clash(earlier, later)
            if found and not reaches(graph, later["id"], earlier["id"]) and not reaches(graph, earlier["id"], later["id"]):
                later["after"].append({"id": earlier["id"], "why": found[0], "detail": found[1]})
                graph[later["id"]].append(earlier["id"])
                notes.append(f"{later['id']} now waits for {earlier['id']}: both write {found[1]}")
    return notes


def approved(action: str, quote: str, brief: str) -> bool:
    """True when the brief holds this quote inside quotation marks and it plainly allows the action."""
    squash = lambda text: " ".join(text.split()).lower()  # noqa: E731
    wanted = squash(quote)
    return (
        len(wanted) >= 4
        and any(wanted in squash(span) for span in QUOTED.findall(brief))
        and bool(re.search(rf"\b(?:{VERBS[action]})", wanted))
        and not NEGATED.search(wanted)
    )


def check_authority(tasks: list[dict], brief: str) -> list[str]:
    """Hold every task whose outside action has no quoted approval in the brief."""
    notes = []
    for task in tasks:
        declared = {gate["action"] for gate in task["gated"]}
        for sentence in re.split(r"(?<=[.;!?])\s+|\n", task["task"]):
            if NEGATED.search(sentence):
                continue
            for action, pattern in GATED_TEXT.items():
                if action not in declared and re.search(pattern, sentence, re.I):
                    task["gated"].append({"action": action, "quote": ""})
                    declared.add(action)
        missing = sorted({g["action"] for g in task["gated"] if not approved(g["action"], g["quote"], brief)})
        if missing:
            task["hold"] = "needs quoted approval to " + ", ".join(missing)
            notes.append(f"{task['id']} is held: it {task['hold']}")
    return notes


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

    same_seat = lambda r: (r["plan"], r["model"]) == (row["plan"], row["model"])  # noqa: E731
    task["fallback"] = second(task["fallback"], task, same_seat, lambda r: r["plan"] != row["plan"])
    level = max(task["difficulty"], "medium", key=TIERS.index)
    review = {**task, "kind": "review", "difficulty": level, "needs": []}
    task["reviewer"] = second(
        task["reviewer"], review, lambda r: family(r["vendor"]) == family(row["vendor"]), lambda r: r["plan"] != row["plan"]
    )
    return notes


def longest(tasks: list[dict]) -> float:
    """Return the minutes from start to finish when every ready piece runs at once."""
    ends: dict[str, float] = {}
    for name in TopologicalSorter({t["id"]: [e["id"] for e in t["after"]] for t in tasks}).static_order():
        task = next(t for t in tasks if t["id"] == name)
        ends[name] = HANDOFF + task["minutes"] + max((ends[e["id"]] for e in task["after"]), default=0)
    return max(ends.values())


def join_if_slower(tasks: list[dict]) -> list[str]:
    """Replace a split that saves no time by one piece, unless the pieces need different tools or approvals."""
    alone = HANDOFF + sum(t["minutes"] for t in tasks)
    if len(tasks) < 2 or longest(tasks) < alone or len({(tuple(sorted(t["needs"])), bool(t["gated"])) for t in tasks}) > 1:
        return []
    count, hardest = len(tasks), max(tasks, key=lambda t: TIERS.index(t["difficulty"]))
    joined = {
        **hardest, "id": "T1", "task": " ".join(t["task"] for t in tasks), "after": [], "minutes": alone - HANDOFF,
        "gated": [g for t in tasks for g in t["gated"]], "verify": "; ".join(t["verify"] for t in tasks),
        **{key: sorted({value for t in tasks for value in t[key]}) for key in ("writes", "tabs")},
    }
    tasks[:] = [joined]
    return [f"{count} pieces became one: the split would not finish sooner than {alone:.0f} minutes"]


def check(tasks: list[dict], brief: str, context: Context, joinable: bool = True) -> list[str]:
    """Apply every rule to a validated plan in place. Return what changed and why."""
    notes = check_order(tasks) + (join_if_slower(tasks) if joinable else []) + check_authority(tasks, brief)
    load: Counter = Counter()
    for task in sorted(tasks, key=lambda t: -TIERS.index(t["difficulty"])):
        notes += assign(task, context, load)
    return notes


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
    if path.is_file():
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as db:
                for provider, count in db.execute(
                    "SELECT provider_instance_id, count(*) FROM orchestration_v2_projection_subagents "
                    "WHERE status IN ('running','queued','starting','preparing') GROUP BY 1"
                ):
                    if provider in by_provider:
                        live[by_provider[provider]] += count
        except sqlite3.Error:
            pass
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
