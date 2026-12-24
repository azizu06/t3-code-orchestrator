"""Build a bound T3 handoff tool argument. Does not send or grant authority."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys

from t3_orchestrator.config import load_hierarchy, t3_db_path
from t3_orchestrator.handoffs import reserve
from t3_orchestrator.mate_status import PREFIX, audit_state_dir, snapshot
from t3_orchestrator.workers import TASK


def build(ids, state, sender, target, kind, key, body):
    if (
        sender not in ids
        or target not in ids
        or sender == target
        or "hub" not in (sender, target)
        or not TASK.fullmatch(key)
        or not body.strip()
        or len(body) > 19000
    ):
        raise ValueError("invalid hierarchy path, id or body")
    if kind not in ("TASK", "ASK", "BLOCKED", "UPDATE", "DONE", "ANSWER"):
        raise ValueError("invalid kind")
    roles = state["roles"]
    if sender not in roles or target not in roles or roles[target]["pending"]:
        raise ValueError("unavailable role or pending approval")
    if kind == "TASK" and set(ids) != set(roles):
        raise ValueError("incomplete role history. Reconcile before assigning new work")
    if key in state.get("disputed", []):
        raise ValueError("disputed handoff. Inspect original T3 messages before continuing")
    ticket = state["tickets"].get(key)
    if kind == "ANSWER":
        if (
            sender != "hub"
            or not ticket
            or ticket["owner"] != target
            or ticket["state"] not in ("question", "blocked")
        ):
            raise ValueError("answer requires an outstanding question for this owner")
    elif sender == "hub":
        if kind != "TASK" or ticket:
            raise ValueError("assignment already exists or invalid direction")
        body += (
            f"\nPipe replies to mate-message {target} hub DONE {key} and use its JSON with "
            "t3_thread_send. Include an Evidence: line on DONE."
        )
    elif (
        kind == "TASK"
        or not ticket
        or ticket["owner"] != sender
        or ticket["state"] == "reported"
    ):
        raise ValueError("no open assignment for this owner")
    if kind == "DONE" and not re.search(r"(?im)^Evidence: *\S", body):
        raise ValueError("missing evidence")
    message = f"[{sender}] {kind}: [id={key}] {body}"
    revision = ticket["updated"] if ticket else None
    token = hashlib.sha256(
        json.dumps(
            [
                ids[sender],
                ids[target],
                kind,
                key,
                revision,
                None if kind == "TASK" else message,
            ]
        ).encode()
    ).hexdigest()
    return dict(
        threadId=ids[target],
        mode="auto",
        clientRequestId="mate-" + token,
        message=message,
    )


def original(db, hub, mid):
    row = db.execute(
        f"""SELECT created_at,json_extract(payload_json,'$.text') FROM {PREFIX}messages
        WHERE thread_id=? AND message_id=? AND role='user' AND streaming=0
        AND json_extract(payload_json,'$.createdBy')='user'
        AND json_extract(payload_json,'$.senderThreadId') IS NULL""",
        (hub, mid),
    ).fetchone()
    if not row or not row[1]:
        raise ValueError("no matching original user message")
    return row


def validate_quote(body, words):
    """Require one exact full quote and a separate Scope line outside that quote."""
    quote = words.strip()
    if not quote:
        raise ValueError("empty approval quote")
    before, match, after = ("\n" + body + "\n").partition("\n" + quote + "\n")
    outside = before + "\n" + after
    scopes = re.findall(r"(?im)^[ \t]*Scope:[ \t]*(.*)$", outside)
    if (
        not match
        or len(scopes) != 1
        or not scopes[0].strip()
        or "\n" + quote + "\n" in "\n" + after
    ):
        raise ValueError("one exact full quote and separate Scope line required")


def main(argv=None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("sender", "target", "kind", "key"):
        parser.add_argument(arg)
    parser.add_argument("--source", help="Original user message ID for an approval quote")
    args = parser.parse_args(argv)
    ids, _, _ = load_hierarchy()
    body = sys.stdin.read().strip()
    if args.sender == "hub" and re.search(r"(?im)^[ \t]*Scope:", body) and not args.source:
        raise ValueError("relayed approval requires --source. Use a plain brief for ordinary work")
    if args.source:
        if args.sender != "hub" or args.kind not in ("TASK", "ANSWER"):
            raise ValueError("approval references only on assignments and answers")
        db = sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True)
        try:
            stamp, words = original(db, ids["hub"], args.source)
        finally:
            db.close()
        validate_quote(body, words)
        body += f"\nOriginal user message {args.source} at {stamp}. No wider authority."
    state = snapshot()
    envelope = build(ids, state, args.sender, args.target, args.kind, args.key, body)
    previous = state["tickets"].get(args.key, {}).get("updated")
    reserve(
        audit_state_dir(),
        args.key,
        args.sender,
        args.target,
        args.kind,
        previous,
        envelope,
        args.source,
    )
    print(json.dumps(envelope))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError, sqlite3.Error) as error:
        sys.exit("Cannot prepare handoff: " + str(error))
