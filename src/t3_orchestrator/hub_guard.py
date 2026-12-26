"""Hub dispatch safeguards and long-sleep refusal for T3 tool events."""
from __future__ import annotations

from contextlib import closing
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

from t3_orchestrator.config import hierarchy_path, load_hierarchy, t3_db_path
from t3_orchestrator.shell_scan import shell_commands

TERMINAL = {"Bash", "Shell", "exec", "exec_command", "run_in_terminal"}
EDITORS = {"edit", "write", "multiedit", "notebookedit", "notebook_edit", "apply_patch", "strreplace"}
SCREEN = re.compile(r"browser|chrome|playwright|computer|desktop|argent|phone|(?:^|_)preview_|(?:^|_)device_", re.I)
COORDINATION = {
    "acp-mcp-call",
    "agent-dispatch",
    "agent-route",
    "claude-cloud",
    "codex-cloud",
    "codex-worker",
    "crew-batch",
    "first-mate",
    "mate-message",
    "mate-recovery",
    "mate-status",
    "plan-failover",
    "plan-worker",
    "quota-axi",
    "routine-owners",
    "t3-delegate-guard",
    "t3-hub-deliver",
}
HELPERS = {
    "", "[", "cat", "cd", "cut", "date", "done", "echo", "export", "false", "fi", "for", "grep", "head", "jq",
    "printf", "rg", "sed", "set", "sleep", "sort", "tail", "tr", "true", "uniq", "wc",
}
REDIRECT = re.compile(r"1?>{1,2}(?P<target>[^&\s]\S*)?")
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
DURATION = re.compile(r"(\d+(?:\.\d+)?|\.\d+)([smhd]?)")
NUMBER = r"(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?"
CODE_SLEEP = re.compile(rf"\bsleep\(\s*(?:delay\s*=\s*)?({NUMBER}(?:\s*\*\s*{NUMBER})*)\s*[,)]")
TIMER_TOOL = re.compile(r"(?:^|[_. ])(?:schedule|schedulewakeup|sleep|timer|wait|wait_agent)$", re.I)
TIMER_KEY = re.compile(r"(?:duration|delay|timeout)?(?:(?P<ms>ms|milliseconds)|seconds)")
WAIT_REASON = "WAITS-BECAUSE:"
QUEUE_ADVICE = (
    f"Start a separate delegate_task now, or resend with a {WAIT_REASON} line "
    "naming the needed result, file, tab or live system."
)


def budget(policy):
    """Return (warn, block) from delegate-guard.json, or None when the limits are unusable."""
    limits = policy.get("hub_budget") or {}
    warn, block = limits.get("warn"), limits.get("block")
    if type(warn) is int and type(block) is int and 0 < warn < block:
        return warn, block
    return None


def object_arg(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def unwrap(name, args):
    """Name the tool behind an MCP or T3 tool_call wrapper."""
    for _ in range(3):
        if name == "mcp_call_tool":
            name = f"mcp__{args.get('server_name', '')}__{args.get('tool_name', '')}"
        elif name.endswith("__tool_call"):
            name = str(args.get("name") or args.get("tool_name") or "")
        else:
            break
        args = object_arg(args.get("arguments")) or {}
    return name, args


def queued_response(raw):
    """Read the delivery field from a direct result or an MCP response."""
    result = object_arg(raw)
    if result is not None:
        if "structuredContent" in result:
            return (object_arg(result["structuredContent"]) or {}).get("delivery") == "queued"
        if "delivery" in result:
            return result["delivery"] == "queued"
        raw = result.get("content")
    return isinstance(raw, list) and any(
        (object_arg(block.get("text")) or {}).get("delivery") == "queued"
        for block in raw
        if isinstance(block, dict) and block.get("type") == "text"
    )


def check_send(args, caller, phase, response, *, nested=False):
    """Require a dependency on explicit Hub queues and advise on queued deliveries."""
    if nested or not caller or caller != load_hierarchy()[0]["hub"]:
        return [], []
    if phase == "PostToolUse" and queued_response(response):
        return [], [f"Delivery was queued. For future sends: {QUEUE_ADVICE}"]
    message = args.get("message")
    if phase != "PreToolUse" or args.get("mode") != "queue" or not isinstance(message, str):
        return [], []
    if any(line.startswith(WAIT_REASON) and line[len(WAIT_REASON) :].strip() for line in message.splitlines()):
        return [], []
    return [QUEUE_ADVICE], []


def command_of(args):
    command = args.get("command") or args.get("cmd")
    return command if isinstance(command, str) else ""


def writes_file(executable, words):
    if executable == "sed" and any(re.match(r"-\w*i|--in-place", word) for word in words):
        return True
    for index, word in enumerate(words):
        found = REDIRECT.fullmatch(word)
        if found and (found["target"] or " ".join(words[index + 1 : index + 2])) != "/dev/null":
            return True
    return False


def hands_on(name, args, scanner=shell_commands):
    """Return True for shell work, edits, browser and GUI calls that a Second Mate could own."""
    name, args = unwrap(name, args)
    if name in TERMINAL:
        calls = [(executable, words) for executable, words, _ in scanner(command_of(args))]
        coordinating = [
            executable for executable, words in calls if executable in COORDINATION or "acp-mcp-call" in words[:2]
        ]
        return not coordinating or any(
            executable not in coordinating and (executable not in HELPERS or writes_file(executable, words))
            for executable, words in calls
        )
    return name.lower() in EDITORS or bool(SCREEN.search(name))


def sleep_seconds(name, args, scanner=shell_commands):
    """Return the longest literal wait this call would hold the turn for."""
    name, args = unwrap(name, args)
    waits = [0.0]
    if name in TERMINAL:
        command = command_of(args)
        for executable, words, heredocs in scanner(command) if "sleep" in command else ():
            if executable == "sleep":
                parts = [DURATION.fullmatch(word) for word in words]
                waits.append(sum(float(part[1]) * UNITS[part[2]] for part in parts if part))
                waits.extend(float("inf") for word in words if word == "infinity")
            elif executable.startswith("python"):
                waits.extend(
                    math.prod(float(factor) for factor in product.replace("_", "").split("*"))
                    for product in CODE_SLEEP.findall("\n".join([*words, *heredocs]))
                )
    elif TIMER_TOOL.search(name):
        for key, value in args.items():
            unit = TIMER_KEY.fullmatch(key.lower().replace("_", ""))
            if unit and type(value) in (int, float):
                waits.append(value / 1000 if unit["ms"] else float(value))
    return max(waits)


def owner_for(args, ids, path: Path | None = None):
    """Name the Second Mate whose role or configured domain words best match this call."""
    try:
        domains = json.loads((path or hierarchy_path()).read_text(encoding="utf-8")).get("domains")
    except (OSError, ValueError, AttributeError):
        domains = None
    domains = domains if isinstance(domains, dict) else {}
    text = json.dumps(args, ensure_ascii=False).lower()
    mates = sorted(role for role in ids if role != "hub")
    scores = {}
    for role in mates:
        words = domains.get(role) if isinstance(domains.get(role), list) else []
        scores[role] = sum(
            bool(re.search(rf"(?<![a-z0-9]){re.escape(word.lower())}(?![a-z0-9])", text))
            for word in [role, *words]
            if isinstance(word, str) and word
        )
    best = max(scores, key=scores.get, default=None)
    if best and scores[best]:
        return best
    return "its owner (" + ", ".join(mates) + ")" if mates else "a Second Mate"


def last_user_message(thread):
    """Return the id of the newest message a person typed; routed and queued agent text never counts."""
    with closing(sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        row = db.execute(
            """
            SELECT message_id FROM orchestration_v2_projection_messages
            WHERE thread_id=? AND role='user' AND json_extract(payload_json,'$.createdBy')='user'
              AND json_extract(payload_json,'$.creationSource')<>'server'
            ORDER BY created_at DESC LIMIT 1
        """,
            (thread,),
        ).fetchone()
    return row[0] if row else None


def append(path, row):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as stream:
        stream.write(json.dumps(row) + "\n")


def update_count(root, message, change):
    """Apply change(state) to the counter for one user message while holding its lock."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root / "hub-budget.json", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            state = json.loads(stream.read() or "{}")
        except ValueError:
            state = {}
        if not isinstance(state, dict) or state.get("message") != message:
            state = {"message": message, "count": 0, "extra": 0}
        change(state)
        stream.seek(0)
        stream.truncate()
        json.dump(state, stream)
    return state


def grant_override(reason, policy, root, caller):
    """Log a reason and allow one more block-sized allowance until the next user message."""
    ids, _, _ = load_hierarchy()
    limits = budget(policy)
    if caller != ids["hub"] or not limits:
        raise ValueError("the override applies only inside the hub thread with a budget set")
    if len(reason.split()) < 3:
        raise ValueError("give a reason of at least three words")

    def extend(state):
        append(
            root / "hub-overrides.jsonl",
            dict(at=int(time.time()), message=state["message"], count=state["count"], reason=reason),
        )
        state["extra"] += limits[1]

    return update_count(root, last_user_message(caller), extend)


def check(name, args, caller, policy, root, nested=False):
    """Return (denials, notes) for one tool call made by the given T3 thread."""
    if not caller:
        return [], []
    limit = policy.get("max_sleep_seconds")
    wait = sleep_seconds(name, args)
    if type(limit) is int and wait > limit:
        return [
            f"a {wait:g} s in-turn wait exceeds {limit} s; end the turn and use schedule_task or a completion wake"
        ], []
    limits = budget(policy)
    ids, _, _ = load_hierarchy()
    if nested or not limits or caller != ids["hub"] or not hands_on(name, args):
        return [], []
    warn, block = limits
    denied = []

    def count(state):
        if state["count"] >= block + state["extra"]:
            denied.append(True)
        else:
            state["count"] += 1

    used = update_count(root, last_user_message(caller), count)["count"]
    if not denied and used < warn:
        return [], []
    owner = owner_for(unwrap(name, args)[1], ids)
    if denied:
        return [
            f"{used} hands-on calls since the last user message; send this to {owner}, "
            'or log why not: t3-delegate-guard --hub-override "<reason>"'
        ], []
    return [], [f"{used} hands-on calls since the last user message (blocks after {block}); hand this to {owner}"]
