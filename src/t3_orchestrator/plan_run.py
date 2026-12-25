"""Turn a brief into parallel work: plan once, check the plan, launch what is ready, track the rest."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time

from t3_orchestrator import model_table, outcomes, planner, route
from t3_orchestrator import plan_rules as rules
from t3_orchestrator.config import config_dir, state_dir
from t3_orchestrator.dispatch_guard import claim
from t3_orchestrator.route_worker import save

RUN_ID = re.compile(r"^[a-z0-9-]{6,60}$")
ROLES = {"research": "research", "review": "review", "ui": "design"}
ACTIVE = ("running", "reviewing")
FINISHED = ("done", "review", "reviewing")
WORKER_RULES = (
    "You own one piece of a larger brief. Do only this piece, do it yourself, and start no other agents.\n"
    "Change only the listed paths. Take no outside action (send, submit, post, publish, spend, delete, merge, deploy) "
    "unless it is listed as approved below. Included quota only.\n"
    "If the piece is much larger than described, stop and report BIGGER with what you found.\n"
    "Finish with what you did, the proof, the files changed and anything open."
)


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
    context = context or rules.context_now(config, known_models(config))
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


def message(run: dict, task: dict, review: bool) -> str:
    allowed = [f"{g['action']}: \"{g['quote']}\"" for g in task["gated"]]
    head = f"Piece {task['id']}: {task['title']}\n{task['task']}\n"
    if review:
        body = (
            f"Review this finished piece. Change nothing.\n{head}Check: {task['verify']}\n"
            "Read the changed files and run the check yourself. Reply PASS or FAIL first, then findings with file and line."
        )
    else:
        results = [f"{e['id']}: {e['detail']}" for e in task["after"]]
        body = (
            f"{WORKER_RULES}\n\n{head}Paths you may change: {', '.join(task['writes']) or 'none, this piece is read-only'}\n"
            f"Approved outside actions: {'; '.join(allowed) or 'none'}\nProve it with: {task['verify']}\n"
            + (f"Earlier pieces you build on: {'; '.join(results)}\n" if results else "")
            + (f"Last attempt: {task['feedback']}\n" if task.get("feedback") else "")
        )
    return f"{body}\nWhole brief, for context and limits:\n<brief>\n{run['brief'].strip()}\n</brief>\n"


def launch_call(run: dict, task: dict, seat: dict, config: dict, review: bool) -> dict:
    """Return the exact call that starts this worker. The same request id makes a repeat harmless."""
    settings, text = config["plans"][seat["plan"]], message(run, task, review)
    name = f"{task['id']}{' review' if review else ''}"
    request = f"{run['id']}:{task['id']}:{'review' if review else 'work'}:{task['attempt']}"
    base = {"run": run["id"], "task": name, "plan": seat["plan"], "model": seat["model"], "effort": seat["effort"]}
    if settings.get("command"):
        kind = "review" if review else task["kind"]
        slug = re.sub(r"\d+", "", run["id"].replace("-", ""))[:6] or "x"
        words = f"plan-{slug}-t{task['id'][1:]}{'-review' if review else ''}-try{task['attempt']}"
        command = [settings["command"], "--plan", seat["plan"], "--name", words, "--kind", kind,
                   "--difficulty", task["difficulty"], "--dir", os.path.expanduser(run["directory"])]
        return {**base, "command": shlex.join(command), "stdin": text}
    return {**base, "tool": "delegate_task", "arguments": {
        "title": f"{task['title']}{' review' if review else ''}"[:80],
        "role": "review" if review else ROLES.get(task["kind"], "implementation"),
        "task": text,
        "target": {"providerInstanceId": settings["provider"], "model": seat["id"],
                   "options": {settings["effort_option"]: seat["effort"]}},
        "clientRequestId": request,
    }}


def launch_ready(run: dict, context: rules.Context) -> tuple[list, dict]:
    """Start every ready piece that quota, slots, memory and file ownership allow. Explain each wait."""
    waits, calls = {}, []
    slots, memory_reason = rules.room(context)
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


def seat_now(task: dict, review: bool, context: rules.Context, live: Counter) -> tuple[dict | None, str]:
    """Return a seat with live quota and a free slot, preferring the planned one."""
    if task.get("routed_by") == "agent-route" and task["attempt"] == 1 and not review:
        return task["pick"], ""
    aim = {**task, "kind": "review", "needs": [], "difficulty": max(task["difficulty"], "medium", key=rules.TIERS.index)} if review else task
    full = {plan for plan, settings in context.config["plans"].items() if live[plan] >= settings["slots"]}
    tried = {tuple(seat) for seat in task.get("tried", [])}
    author = rules.family((task.get("seat") or {}).get("vendor", ""))

    def barred(row):
        return row["plan"] in full or (rules.family(row["vendor"]) == author if review else (row["plan"], row["model"]) in tried)

    for seat in [task["reviewer"]] if review else [task["pick"], task["fallback"]]:
        row = model_table.find(context.models, seat["plan"], seat["model"]) if seat else None
        if row and not barred(row) and not rules.problem(row, aim, context):
            return seat, ""
    row = rules.choose(aim, context, live, barred)
    if row:
        return rules.as_route(row, rules.effort_for(row, context.config["effort"][aim["difficulty"]], context.config)), ""
    resets = sorted(q["resets_at"] for q in context.quota.values() if q["blocked"] and q["resets_at"])
    full_note = f"no free slot on {', '.join(sorted(full))}" if full else "no plan has quota for it"
    return None, full_note + (f"; next reset {resets[0]}" if resets else "")


def finish(run: dict, name: str, result: str, note: str, context: rules.Context, caller=planner.ask) -> None:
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


def replan(run: dict, task: dict, note: str, context: rules.Context, caller) -> None:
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


def show(run: dict) -> str:
    info = run["planner"]
    by = f"{info['plan']} {info['model']} in {info['seconds']} s" if info else run["source"]
    lines = [f"run {run['id']} planned by {by}"]
    for number, names in enumerate(waves(run), 1):
        lines.append(f"round {number}: {', '.join(names)}")
    for task in run["tasks"]:
        seat = task.get("seat") or task["pick"]
        who = f"{seat['plan']} {seat['model']} {seat['effort']}" if seat else "no plan"
        lines.append(f"{task['id']} [{task['status']}] {task['title']} -> {who}")
        lines += [f"   waits for {e['id']}: {e['why']}, {e['detail']}" for e in task["after"]]
        lines += [f"   held: {task['hold']}"] if task["status"] == "held" else []
    return "\n".join(lines + [f"note: {note}" for note in run["notes"]])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="agent-plan", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("plan", help="plan a brief from a file or stdin; launches nothing")
    make.add_argument("brief", nargs="?", default="-")
    make.add_argument("--dir", default=os.getcwd())
    make.add_argument("--kind", default="bounded-impl", help="used when no planner runs")
    make.add_argument("--difficulty", choices=rules.TIERS, default="medium", help="used when no planner runs")
    make.add_argument("--split", help="JSON file with the sender's own split; it is checked, not redone")
    make.add_argument("--single", action="store_true", help="one job: skip the planner")
    for name, text in (("next", "print launch calls for every ready piece and mark them running"), ("show", "print a run")):
        commands.add_parser(name, help=text).add_argument("run")
    done = commands.add_parser("done", help="record a result, then print the next launch calls")
    done.add_argument("run")
    done.add_argument("task", help="T1, or 'T1 review' for its reviewer")
    done.add_argument("--result", required=True, choices=("pass", "fail", "refused", "quota", "bigger"))
    done.add_argument("--note", default="")
    allow = commands.add_parser("approve", help="clear a held outside action with the person's exact words")
    allow.add_argument("run")
    allow.add_argument("task")
    allow.add_argument("--action", required=True, choices=sorted(rules.VERBS))
    allow.add_argument("--quote", required=True)
    models = commands.add_parser("models", help="print the live model table with our own results")
    models.add_argument("--refresh", action="store_true")
    models.add_argument("--json", action="store_true")
    learn = commands.add_parser("learn", help="import finished T3 tasks and worker receipts into the outcome log")
    learn.add_argument("--days", type=int, default=14)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        config = model_table.load_config()
        if args.command == "learn":
            print(f"added {outcomes.collect(config['plans'], args.days)} results to {outcomes.log_path()}")
        elif args.command == "models":
            print_models(model_table.table(config, args.refresh), args.json)
        elif args.command == "plan":
            text = sys.stdin.read() if args.brief == "-" else Path(args.brief).read_text(encoding="utf-8")
            if not text.strip():
                raise ValueError("the brief is empty")
            split = json.loads(Path(args.split).read_text(encoding="utf-8")) if args.split else None
            run = create(text, args.dir, args.kind, args.difficulty, split, args.single)
            print(show(run))
            return 0 if run["tasks"] else 3
        elif args.command == "approve":
            with open_run(args.run) as run:
                approve(run, args.task, args.action, args.quote)
                print(show(run))
        elif args.command == "show":
            with open_run(args.run) as run:
                print(show(run))
        else:
            with open_run(args.run) as run:
                if (config_dir() / "disabled").exists():
                    raise ValueError("t3-orchestrator is paused; remove its disabled file first")
                context = rules.context_now(config, known_models(config), others(args.run))
                if args.command == "done":
                    finish(run, args.task, args.result, args.note, context)
                calls, waits = launch_ready(run, context)
                print(json.dumps({"run": args.run, "launch": calls, "waiting": waits}, indent=1))
    except (OSError, ValueError, KeyError, StopIteration) as error:
        print(f"agent-plan: {error}", file=sys.stderr)
        return 2
    return 0


def print_models(data: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=1))
        return
    history = outcomes.read()
    print(f"{data['catalog_ids']} Devin catalog ids. Price: {data['price_source']}.")
    for name, source in data["score_sources"].items():
        print(f"{name}: {source['name']}, {source['url']}, read {data['scores_read_on']}")
    print("plan model tier relative_cost efforts scores ours(good/bad/refused)")
    for row in data["models"]:
        if row["latest"]:
            ours = outcomes.record(history, row["plan"], row["model"])
            scores = " ".join(f"{name}={score['score']}@{score['effort']}" for name, score in row["scores"].items())
            print(f"{row['plan']} {row['model']} {row['tier'] or 'unrated'} {row['relative_cost']} {','.join(row['efforts']) or '-'} "
                  f"{scores or 'no cited score'} {ours['good']}/{ours['bad']}/{ours['refused']}{' demoted' if ours['demoted'] else ''}")


if __name__ == "__main__":
    sys.exit(main())
