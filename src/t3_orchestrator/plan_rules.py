"""Rule checker for work plans. It may reject, delay or re-rank a plan; it never widens authority."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from graphlib import CycleError, TopologicalSorter
import json
import os
import re

from t3_orchestrator.config import REPO_ROOT
from t3_orchestrator.model_table import TIERS
from t3_orchestrator.plan_capacity import Context
from t3_orchestrator.plan_seats import assign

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
HANDOFF = 2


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


def squash(text: str) -> str:
    return " ".join(text.split()).lower()


def approved(action: str, quote: str, brief: str) -> bool:
    """True when the brief holds this quote inside quotation marks and it plainly allows the action."""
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
