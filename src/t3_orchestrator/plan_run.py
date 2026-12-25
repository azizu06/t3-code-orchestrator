"""Turn a brief into parallel work: plan once, check the plan, launch what is ready, track the rest."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import time

from t3_orchestrator import model_table, outcomes, planner, route
from t3_orchestrator import plan_capacity as capacity
from t3_orchestrator import plan_rules as rules
from t3_orchestrator import plan_seats as seats
from t3_orchestrator.config import state_dir
from t3_orchestrator.dispatch_guard import claim
from t3_orchestrator.plan_message import launch_call
from t3_orchestrator.route_worker import save

RUN_ID = re.compile(r"^[a-z0-9-]{6,60}$")
ACTIVE = ("running", "reviewing")
FINISHED = ("done", "review", "reviewing")


def runs_root() -> Path:
    return state_dir() / "plans"


@contextmanager
def open_run(run_id: str):
    """Lock one run file, yield its data and save it on a clean exit."""
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("unknown run id")
    with claim(runs_root(), run_id) as path:
        if path is None:
            raise ValueError("this run is being changed by another command")
        if not path.is_file():
            raise ValueError("unknown run id")
        run = json.loads(path.read_text(encoding="utf-8"))
        yield run
        save(path, run)


def others(run_id: str) -> dict:
    """Return paths held by running pieces of other runs."""
    held = {}
    for path in runs_root().glob("*.json"):
        if path.stem == run_id:
            continue
        try:
            tasks = json.loads(path.read_text(encoding="utf-8"))["tasks"]
        except (OSError, ValueError, KeyError):
            continue
        for task in tasks:
            if task["status"] in ACTIVE:
                held[f"{path.stem} {task['id']}"] = {"writes": task["writes"], "tabs": task["tabs"]}
    return held


def known_models(config: dict) -> list:
    """Return the model rows, or none when no catalog was ever read."""
    try:
        return model_table.table(config)["models"]
    except ValueError:
        return []


def whole(brief: str, kind: str, difficulty: str, text: str = "Do the whole brief.") -> dict:
    """Return the brief as one validated piece."""
    task = {"id": "T1", "title": brief.strip().splitlines()[0][:80].ljust(3, "."), "task": text, "kind": kind,
            "difficulty": difficulty, "writes": [], "after": [], "verify": "Checks named in the brief"}
    return rules.load_plan({"tasks": [task]}, split=True)[0]


def fallback_plan(brief: str, kind: str, difficulty: str, models: list) -> tuple[list, str]:
    """Give the whole brief to the plan agent-route ranks first."""
    tier, ranked, skipped = route.pick(kind, difficulty=difficulty)
    if not ranked:
        reasons = "; ".join(f"{plan}: {why}" for plan, _, why in skipped)
        return [], f"agent-route has no eligible plan ({reasons})"
    plan, model, _, _, effort = ranked[0]
    lane = plan.split("_")[0]
    row = model_table.find(models, lane, model) or {}
    task = {
        **whole(brief, kind, tier), "pick": {"plan": lane, "model": model_table.slug(model), "id": row.get("id", model), "effort": effort,
                 "vendor": row.get("vendor", "")},
        "routed_by": "agent-route",
    }
    return [task], f"agent-route picked {plan} {model}"


def create(brief: str, directory: str, kind: str, difficulty: str, split=None, single=False, context=None, caller=planner.ask) -> dict:
    """Plan a brief and store the run. A planner failure falls back to agent-route."""
    config = context.config if context else model_table.load_config()
    if len(brief) > config["brief_chars"]:
        raise ValueError(f"the brief has {len(brief)} characters and the limit is {config['brief_chars']}; send a shorter one")
    context = context or capacity.context_now(config, known_models(config))
    notes, info = [], {}
    if split is not None:
        tasks, source = rules.load_plan(split, split=True), "sender"
    elif context.models and (single or planner.single_step(brief)):
        source = "single"
        tasks = [whole(brief, kind, difficulty, brief.strip()[:1500].ljust(10, "."))]
    else:
        source = "planner"
        try:
            tasks, info = planner.plan(brief, context, directory, caller=caller)
        except planner.PlannerDown as error:
            source, notes = "agent-route", [f"planner unavailable: {error}"]
            tasks, note = fallback_plan(brief, kind, difficulty, context.models)
            notes.append(note)
    if source != "agent-route":
        notes += rules.check(tasks, brief, context, joinable=source == "planner")
    for task in tasks:
        task.update(status="held" if task.get("hold") else "waiting", attempt=1)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}-{hashlib.sha256(brief.encode()).hexdigest()[:6]}"
    run = {"id": stamp, "brief": brief, "directory": directory, "source": source, "planner": info, "notes": notes,
           "created_at": time.time(), "tasks": tasks}
    with claim(runs_root(), stamp) as path:
        save(path, run)
    return run


def ready(run: dict, task: dict) -> bool:
    by_id = {t["id"]: t for t in run["tasks"]}
    return all(
        by_id[edge["id"]]["status"] in (("done",) if edge["why"] == "review_before_merge" else FINISHED)
        for edge in task["after"]
    )


def path_minutes(run: dict, task_id: str) -> float:
    """Return the minutes of work on the longest chain that starts at this task."""
    task = next(t for t in run["tasks"] if t["id"] == task_id)
    later = [t["id"] for t in run["tasks"] if any(e["id"] == task_id for e in t["after"])]
    return task["minutes"] + max((path_minutes(run, name) for name in later), default=0)


def launch_ready(run: dict, context: capacity.Context) -> tuple[list, dict]:
    """Start every ready piece that quota, slots, memory and file ownership allow. Explain each wait."""
    waits, calls = {}, []
    slots, memory_reason = capacity.room(context)
    live = Counter(context.live)
    queue = [(t, True) for t in run["tasks"] if t["status"] == "review"]
    queue += [(t, False) for t in run["tasks"] if t["status"] == "waiting"]
    queue.sort(key=lambda item: -path_minutes(run, item[0]["id"]))
    for task, review in queue:
        label = task["id"] + (" review" if review else "")
        if not review and not ready(run, task):
            waits[label] = "; ".join(f"{e['why']} {e['id']}: {e['detail']}" for e in task["after"])
            continue
        if len(calls) >= slots:
            waits[label] = memory_reason or f"memory allows {slots} new workers now"
            continue
        owner = next((name for name, held in {**context.busy, **{
            t["id"]: t for t in run["tasks"] if t["status"] in ACTIVE and t is not task
        }}.items() if rules.clash(task, held)), None)
        if owner and not review:
            waits[label] = f"{owner} is using the same file or tab"
            continue
        seat, why = seat_now(task, review, context, live)
        if not seat:
            waits[label] = why
            continue
        live[seat["plan"]] += 1
        calls.append(launch_call(run, task, seat, context.config, review))
        task["status"] = "reviewing" if review else "running"
        task["seat" if not review else "review_seat"] = seat
        task["started_at"] = time.time()
        task["quota_before"] = (context.quota.get(seat["plan"]) or {}).get("percent")
    for task in run["tasks"]:
        if task["status"] == "held":
            waits[task["id"]] = task["hold"]
    return calls, waits


def seat_now(task: dict, review: bool, context: capacity.Context, live: Counter) -> tuple[dict | None, str]:
    """Return a seat with live quota and a free slot, preferring the planned one."""
    if task.get("routed_by") == "agent-route" and task["attempt"] == 1 and not review:
        return task["pick"], ""
    aim = {**task, "kind": "review", "needs": [], "difficulty": max(task["difficulty"], "medium", key=rules.TIERS.index)} if review else task
    full = {plan for plan, settings in context.config["plans"].items() if live[plan] >= settings["slots"]}
    tried = {tuple(seat) for seat in task.get("tried", [])}
    author = seats.family((task.get("seat") or {}).get("vendor", ""))

    def barred(row):
        return row["plan"] in full or (seats.family(row["vendor"]) == author if review else (row["plan"], row["model"]) in tried)

    for seat in [task["reviewer"]] if review else [task["pick"], task["fallback"]]:
        row = model_table.find(context.models, seat["plan"], seat["model"]) if seat else None
        if row and not barred(row) and not seats.problem(row, aim, context):
            return seat, ""
    row = seats.choose(aim, context, live, barred)
    if row:
        return seats.as_route(row, seats.effort_for(row, context.config["effort"][aim["difficulty"]], context.config)), ""
    resets = sorted(q["resets_at"] for q in context.quota.values() if q["blocked"] and q["resets_at"])
    full_note = f"no free slot on {', '.join(sorted(full))}" if full else "no plan has quota for it"
    return None, full_note + (f"; next reset {resets[0]}" if resets else "")


def finish(run: dict, name: str, result: str, note: str, context: capacity.Context, caller=planner.ask) -> None:
    """Record a worker's or reviewer's result and move its piece on."""
    task_id, _, part = name.partition(" ")
    task = next((t for t in run["tasks"] if t["id"] == task_id), None)
    review = part == "review"
    if not task or task["status"] != ("reviewing" if review else "running"):
        raise ValueError(f"{name} is not running")
    seat = task["review_seat"] if review else task["seat"]
    logged = "pass" if review and result == "fail" else "completed" if result == "bigger" else result
    after = (context.quota.get(seat["plan"]) or {}).get("percent")
    outcomes.append([{
        "id": f"{run['id']}:{name}:{task['attempt']}", "source": "plan", "plan": seat["plan"], "model": seat["model"],
        "effort": seat["effort"], "kind": "review" if review else task["kind"], "difficulty": task["difficulty"],
        "at": time.time(), "minutes": round((time.time() - task["started_at"]) / 60, 1), "result": logged,
        "quota_before": task["quota_before"], "quota_after": after, "note": note[:300],
    }])
    if review and result == "fail":
        worker = task["seat"]
        outcomes.append([{
            "id": f"{run['id']}:{task_id}:{task['attempt']}:rejected", "source": "review", "plan": worker["plan"],
            "model": worker["model"], "effort": worker["effort"], "kind": task["kind"], "difficulty": task["difficulty"],
            "at": time.time(), "minutes": None, "result": "fail", "note": note[:300],
        }])
    if result == "bigger":
        return replan(run, task, note, context, caller)
    if result == "pass":
        needs_review = not review and task["writes"] and (task["difficulty"] in ("hard", "top") or task["check"] != "direct")
        task["status"] = "review" if needs_review else "done"
        return None
    if review and result != "fail":
        task["status"] = "review"
        task["reviewer"] = None
        return None
    task["feedback"] = note[:1500] or f"it ended with {result}"
    if result != "fail" or not review:
        task.setdefault("tried", []).append([seat["plan"], seat["model"]])
    if task["attempt"] >= 3:
        task.update(status="held", hold=f"it did not pass in 3 attempts: {task['feedback'][:200]}")
    else:
        task.update(status="waiting", attempt=task["attempt"] + 1)
    return None


def approve(run: dict, task_id: str, action: str, quote: str) -> None:
    """Record the person's exact words for one held action. Each action needs its own quote."""
    task = next((t for t in run["tasks"] if t["id"] == task_id and t["status"] == "held"), None)
    gate = next((g for g in task["gated"] if g["action"] == action), None) if task else None
    if not gate or not rules.approved(action, quote, f'"{quote}"'):
        raise ValueError(f"{task_id} has no held {action}, or the quote does not plainly allow it")
    gate["quote"], gate["approved_later"] = quote, True
    spoken = run["brief"] + "".join(f'\n"{g["quote"]}"' for g in task["gated"] if g.get("approved_later"))
    task.pop("hold")
    rules.check_authority([task], spoken)
    task["status"] = "held" if task.get("hold") else "waiting"


def replan(run: dict, task: dict, note: str, context: capacity.Context, caller) -> None:
    """Split one piece again after its worker found it much larger than described. Allowed once."""
    if task.get("replanned"):
        task.update(status="held", hold="it was split once already; its owner must decide")
        return
    extra = f"Plan only this piece of the brief: {task['task']}\nIts worker reported: {note}\nIt may change only: {', '.join(task['writes']) or 'nothing'}\n"
    try:
        parts, _ = planner.plan(run["brief"], context, run["directory"], note=extra, caller=caller)
    except planner.PlannerDown as error:
        task.update(status="waiting", attempt=task["attempt"] + 1, feedback=note, difficulty="hard" if task["difficulty"] != "top" else "top")
        run["notes"].append(f"{task['id']} could not be split again: {error}")
        return
    start = max(int(t["id"][1:]) for t in run["tasks"])
    names = {part["id"]: f"T{start + index}" for index, part in enumerate(parts, 1)}
    for part in parts:
        part["id"] = names[part["id"]]
        part["after"] = [{**edge, "id": names[edge["id"]]} for edge in part["after"]]
        part["replanned"] = True
        if any(not rules.overlap([path], task["writes"]) for path in part["writes"]):
            part["hold"] = "the new split writes outside the original piece"
    run["notes"] += rules.check(parts, run["brief"], context, joinable=False)
    waited = {edge["id"] for part in parts for edge in part["after"]}
    for part in parts:
        part["after"] += [edge for edge in task["after"] if edge not in part["after"]]
        part.update(status="held" if part.get("hold") else "waiting", attempt=1)
    ends = [part["id"] for part in parts if part["id"] not in waited]
    for other in run["tasks"]:
        for edge in [e for e in other["after"] if e["id"] == task["id"]]:
            other["after"].remove(edge)
            other["after"] += [{**edge, "id": end} for end in ends]
    run["tasks"] = [t for t in run["tasks"] if t is not task] + parts


def waves(run: dict) -> list[list[str]]:
    """Group pieces by the earliest round they could start in."""
    depth: dict[str, int] = {}
    by_id = {t["id"]: t for t in run["tasks"]}

    def level(name):
        if name not in depth:
            depth[name] = 1 + max((level(e["id"]) for e in by_id[name]["after"]), default=-1)
        return depth[name]

    result: list[list[str]] = []
    for name in by_id:
        while len(result) <= level(name):
            result.append([])
        result[level(name)].append(name)
    return result
