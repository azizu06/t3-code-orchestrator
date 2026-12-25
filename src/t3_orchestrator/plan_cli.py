"""agent-plan: turn a brief into parallel work, launch what is ready and track the rest."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from t3_orchestrator import model_table, outcomes, plan_run
from t3_orchestrator import plan_capacity as capacity
from t3_orchestrator import plan_rules as rules
from t3_orchestrator.config import config_dir


def show(run: dict) -> str:
    info = run["planner"]
    by = f"{info['plan']} {info['model']} in {info['seconds']} s" if info else run["source"]
    lines = [f"run {run['id']} planned by {by}"]
    for number, names in enumerate(plan_run.waves(run), 1):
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
            run = plan_run.create(text, args.dir, args.kind, args.difficulty, split, args.single)
            print(show(run))
            return 0 if run["tasks"] else 3
        elif args.command == "approve":
            with plan_run.open_run(args.run) as run:
                plan_run.approve(run, args.task, args.action, args.quote)
                print(show(run))
        elif args.command == "show":
            with plan_run.open_run(args.run) as run:
                print(show(run))
        else:
            with plan_run.open_run(args.run) as run:
                if (config_dir() / "disabled").exists():
                    raise ValueError("t3-orchestrator is paused; remove its disabled file first")
                context = capacity.context_now(config, plan_run.known_models(config), plan_run.others(args.run))
                if args.command == "done":
                    plan_run.finish(run, args.task, args.result, args.note, context)
                calls, waits = plan_run.launch_ready(run, context)
                print(json.dumps({"run": args.run, "launch": calls, "waiting": waits}, indent=1))
    except (OSError, ValueError, KeyError, StopIteration, sqlite3.Error) as error:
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
