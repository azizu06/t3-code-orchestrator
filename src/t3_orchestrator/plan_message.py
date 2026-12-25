"""Build the exact launch call and brief for one worker or reviewer."""
from __future__ import annotations

import os
import re
import shlex

ROLES = {"research": "research", "review": "review", "ui": "design"}
WORKER_RULES = (
    "You own one piece of a larger brief. Do only this piece, do it yourself, and start no other agents.\n"
    "Change only the listed paths. Take no outside action (send, submit, post, publish, spend, delete, merge, deploy) "
    "unless it is listed as approved below. Included quota only.\n"
    "If the piece is much larger than described, stop and report BIGGER with what you found.\n"
    "Finish with what you did, the proof, the files changed and anything open."
)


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
