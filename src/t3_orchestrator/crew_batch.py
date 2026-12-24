"""Run a bounded DAG of independent, non-private local analyses from JSON stdin."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from graphlib import TopologicalSorter
import json
from pathlib import Path
import subprocess
import sys

from t3_orchestrator.config import runs_dir
from t3_orchestrator.dispatch_guard import claim, digest, parent, replay, signature_for
from t3_orchestrator.route_worker import save
from t3_orchestrator.workers import TASK, UUID


def validate(plan):
    if set(plan) != {"thread", "request", "tasks"} or not UUID.fullmatch(parent(plan["thread"])):
        raise ValueError("invalid parent or plan fields")
    if not TASK.fullmatch(plan["request"]) or not 1 <= len(plan["tasks"]) <= 32:
        raise ValueError("invalid request or size")
    tasks = {}
    seen = set()
    for task in plan["tasks"]:
        if set(task) - {
            "name",
            "kind",
            "difficulty",
            "directory",
            "task",
            "after",
            "resource",
            "expect",
        }:
            raise ValueError("unsupported task fields")
        name = task["name"]
        if (
            not TASK.fullmatch(name)
            or name in tasks
            or task["kind"] not in ("research", "review", "mechanical")
        ):
            raise ValueError("invalid or duplicate analysis")
        if task["difficulty"] not in ("easy", "medium", "hard", "top") or not Path(task["directory"]).is_dir():
            raise ValueError("invalid tier or directory")
        deps = task.get("after", [])
        if (
            not isinstance(deps, list)
            or any(not isinstance(dep, str) for dep in deps)
            or len(set(deps)) != len(deps)
            or not TASK.fullmatch(task.get("resource", name))
        ):
            raise ValueError("invalid dependency or resource")
        if "expect" in task and (not isinstance(task["expect"], str) or not task["expect"].strip()):
            raise ValueError("invalid expected result")
        key = (Path(task["directory"]).resolve(), task["task"].strip())
        if not key[1] or key in seen:
            raise ValueError("empty or duplicate assignment")
        seen.add(key)
        tasks[name] = task
    graph = {name: set(task.get("after", [])) for name, task in tasks.items()}
    for deps in graph.values():
        if not deps <= tasks.keys():
            raise ValueError("unknown dependency")
    tuple(TopologicalSorter(graph).static_order())
    if any("expect" not in tasks[dep] for deps in graph.values() for dep in deps):
        raise ValueError("dependencies need explicit acceptance checks")
    return tasks, graph


def launch(plan, task):
    argv = [
        sys.executable,
        "-m",
        "t3_orchestrator.route_worker",
        "--thread",
        plan["thread"],
        "--request-id",
        digest([plan["request"], task["name"]]),
        "--files",
        "--read-only",
    ]
    for key in ("name", "kind", "difficulty", "directory", "expect", "resource"):
        if key in task:
            argv.append("--" + key + "=" + task[key])
    proc = subprocess.run(argv, input=task["task"], capture_output=True, text=True)
    if proc.returncode:
        return {"status": {3: "unavailable", 4: "held"}.get(proc.returncode, "interrupted")}
    return checked_receipt(plan, task, json.loads(proc.stdout))


def checked_receipt(plan, task, receipt, runs_root: Path | None = None):
    root = runs_root or runs_dir()
    request = digest([plan["request"], task["name"]])
    key = digest([parent(plan["thread"]), request])
    signature = signature_for(
        plan["thread"],
        task["directory"],
        task["kind"],
        task["difficulty"],
        "auto",
        task.get("expect"),
        True,
        task.get("resource"),
        task["task"],
        read_only=True,
    )
    checked = replay(
        root / ".claims" / (key + ".json"),
        signature,
        root,
        name=task["name"],
        thread=plan["thread"],
        expect=task.get("expect"),
    )
    if not checked or any(receipt[k] != checked[k] for k in ("status", "result", "provider")):
        raise ValueError("invalid receipt")
    return receipt


def run(plan, execute=launch, runs_root: Path | None = None):
    tasks, graph = validate(plan)
    if execute is launch:
        root = runs_root or runs_dir()
        key = digest([parent(plan["thread"]), plan["request"]])
        normalized = [dict(t, directory=str(Path(t["directory"]).resolve())) for t in tasks.values()]
        signature = digest(normalized)
        with claim(root / ".batches", key) as record:
            if record is None or (record.exists() and json.loads(record.read_text()) != signature):
                raise ValueError("busy or changed batch")
            if not record.exists():
                save(record, signature)
            return schedule(plan, tasks, graph, execute)
    return schedule(plan, tasks, graph, execute)


def recheck(plan, tasks, graph, results, names):
    """A completed prerequisite can drift while a parallel task runs."""
    seen = set()

    def valid(name):
        if name in seen:
            return results[name]["status"] == "completed"
        seen.add(name)
        if results[name]["status"] != "completed":
            return False
        if not all(valid(dep) for dep in sorted(graph[name])):
            results[name] = {"status": "unverified"}
            return False
        try:
            checked_receipt(plan, tasks[name], results[name])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            results[name] = {"status": "unverified"}
            return False
        return True

    return all([valid(name) for name in sorted(names)])


def schedule(plan, tasks, graph, execute):
    pending = list(tasks)
    results, running = {}, {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        while pending or running:
            occupied = {resource for _, resource in running.values()}
            for name in pending.copy():
                if not graph[name] <= results.keys():
                    continue
                task = tasks[name]
                resource = task.get("resource", name)
                if any(results[dep]["status"] != "completed" for dep in graph[name]):
                    results[name] = {"status": "blocked"}
                elif resource in occupied or len(running) >= 3:
                    continue
                elif execute is launch and not recheck(plan, tasks, graph, results, graph[name]):
                    results[name] = {"status": "blocked"}
                else:
                    occupied.add(resource)
                    running[pool.submit(execute, plan, task)] = (name, resource)
                pending.remove(name)
            if running:
                for future in wait(running, return_when=FIRST_COMPLETED).done:
                    name, _ = running.pop(future)
                    try:
                        results[name] = future.result()
                    except (
                        OSError,
                        ValueError,
                        KeyError,
                        TypeError,
                        AttributeError,
                        subprocess.SubprocessError,
                    ):
                        results[name] = {"status": "unverified"}
    if execute is launch:
        recheck(plan, tasks, graph, results, results)
    return results


def main() -> int:
    try:
        outcome = run(json.load(sys.stdin))
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        sys.exit("Invalid analysis plan. Check task names, kinds, dependencies and directories.")
    print(json.dumps(outcome, sort_keys=True))
    return int(any(r["status"] != "completed" for r in outcome.values()))


if __name__ == "__main__":
    sys.exit(main())
