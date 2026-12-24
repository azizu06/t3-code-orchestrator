"""Link an inspected failed worker to a replacement. Never dispatch or write to T3."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from t3_orchestrator.config import load_hierarchy, state_dir, t3_db_path
from t3_orchestrator.dispatch_guard import claim, digest
from t3_orchestrator.route_worker import save

TABLE = "orchestration_v2_projection_subagents"


def token(owner, ident):
    return digest([owner, ident])[:24]


def epoch(value):
    if isinstance(value, (float, int)):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def workers(db, owner):
    db.create_function("worker_token", 2, token)
    cases = {}
    for key, status, stamp, delivery in db.execute(
        f"""
        SELECT worker_token(thread_id,subagent_id),status,coalesce(completed_at,updated_at),
               completion_delivery_state FROM {TABLE}
        WHERE thread_id=? AND status IN ('failed','interrupted')
        AND coalesce(completion_delivery_state,'')!='disposed'""",
        (owner,),
    ):
        try:
            at = epoch(stamp)
            if not 0 <= at < 253402300799:
                raise ValueError("invalid time")
        except (ValueError, TypeError, AttributeError, OSError, OverflowError):
            at = None
        cases[key] = (status, at, delivery)
    return cases


def evidence(db, owner, key, failure, replacement, now):
    if failure[1] is None:
        raise ValueError("unknown failure time")
    if not isinstance(replacement, str) or not re.fullmatch("[0-9a-f]{24}", replacement):
        raise ValueError("invalid replacement")
    rows = db.execute(
        f"""
        SELECT status,started_at,completed_at,payload_json FROM {TABLE}
        WHERE thread_id=? AND worker_token(thread_id,subagent_id) IN (?,?)""",
        (owner, key, replacement),
    ).fetchall()
    if len(rows) != 2:
        raise ValueError("missing or ambiguous replacement")
    done = [row for row in rows if row[0] == "completed"]
    if len(done) != 1:
        raise ValueError("missing completion")
    _, start, stamp, raw = done[0]
    original = json.loads(next(row[3] for row in rows if row[0] != "completed"))
    result = json.loads(raw)
    if not isinstance(original, dict) or not isinstance(result, dict):
        raise ValueError("invalid evidence")
    assignments = [
        original.get("prompt") or original.get("title"),
        result.get("prompt") or result.get("title"),
    ]
    answer = result.get("result")
    if (
        not start
        or not stamp
        or not failure[1] < epoch(start) <= epoch(stamp) <= now
        or not all(isinstance(x, str) and x.strip() for x in [*assignments, answer])
    ):
        raise ValueError("need both assignments and a later completed replacement")
    return dict(
        failed=key,
        replacement=replacement,
        proof=digest([owner, key, failure[:2], replacement, start, stamp, assignments, answer]),
    )


def record(db, ids, root: Path, role, key, replacement):
    root = Path(root)
    owner = ids[role]
    failure = workers(db, owner).get(key)
    if not failure:
        raise ValueError("unknown failure for owner")
    data = evidence(db, owner, key, failure, replacement, time.time())
    with claim(root, "links") as lock, claim(root, key) as path:
        if lock is None or path is None:
            raise ValueError("receipt unavailable")
        if path.exists():
            if json.loads(path.read_text()) != data:
                raise ValueError("existing recovery differs, inspect before changing")
            return
        for other in root.glob("*.json"):
            if other.is_symlink() or not other.is_file():
                raise ValueError("invalid recovery receipt")
            if json.loads(other.read_text()).get("replacement") == replacement:
                raise ValueError("replacement already linked")
        save(path, data)


def inspect(db, ids, root: Path, now):
    root = Path(root)
    alerts, pending, matched = [], [], 0
    replacements = Counter()
    if root.is_dir():
        for file in root.glob("*.json"):
            if file.is_symlink() or not file.is_file():
                continue
            try:
                value = json.loads(file.read_text()).get("replacement")
                if isinstance(value, str):
                    replacements[value] += 1
            except (AttributeError, OSError, ValueError):
                continue
    for role, owner in ids.items():
        for key, failure in workers(db, owner).items():
            state, stamp, delivery = failure
            path = root / (key + ".json")
            if stamp is None or stamp > now + 60:
                alerts.append(f"invalid crew failure time {role} {key}")
            elif path.is_symlink() or path.exists():
                try:
                    if path.is_symlink() or not path.is_file():
                        raise ValueError("invalid file")
                    receipt = json.loads(path.read_text())
                    if replacements[receipt["replacement"]] != 1:
                        raise ValueError("ambiguous replacement")
                    if receipt != evidence(db, owner, key, failure, receipt["replacement"], now):
                        raise ValueError("changed evidence")
                    matched += 1
                    continue
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    AttributeError,
                    OverflowError,
                ):
                    alerts.append(f"check changed recovery {role} {key}")
            elif now - stamp >= 300 and delivery in ("delivered", "acknowledged", None):
                alerts.append(f"inspect unfinished crew work {role} {key}")
            pending.append(
                dict(
                    owner=role,
                    worker=key,
                    status=state,
                    finished=stamp,
                    delivery=delivery,
                )
            )
    return dict(alerts=alerts, pending=pending, matched=matched)


def main(argv=None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role")
    parser.add_argument(
        "--reviewed",
        nargs=2,
        metavar=("FAILED", "REPLACEMENT"),
        help="Only after verifying both assignments and the replacement deliverable",
    )
    args = parser.parse_args(argv)
    ids, group, _ = load_hierarchy()
    if args.role not in ids:
        parser.error("unknown role")
    owner = ids[args.role]
    root = state_dir() / "mate-audit/recovery"
    db = sqlite3.connect(t3_db_path().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        db.execute("BEGIN")
        row = db.execute(
            """SELECT title, json_extract(payload_json,'$.group.id'),archived_at,deleted_at
               FROM orchestration_v2_projection_threads WHERE thread_id=?""",
            (owner,),
        ).fetchone()
        if row != (args.role, group, None, None):
            parser.error("role binding changed")
        if args.reviewed:
            record(db, ids, root, args.role, *args.reviewed)
        summary = inspect(db, {args.role: owner}, root, time.time())
        print(json.dumps(summary))
        if summary["pending"]:
            cutoff = (
                datetime.fromtimestamp(
                    min(case["finished"] or 0 for case in summary["pending"]),
                    timezone.utc,
                )
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
            for key, ident, state, stamp in db.execute(
                f"""SELECT worker_token(thread_id,subagent_id),
                 subagent_id,status,completed_at FROM {TABLE} WHERE thread_id=?
                 AND status IN ('failed','interrupted','completed') ORDER BY completed_at DESC""",
                (owner,),
            ):
                if key in {case["worker"] for case in summary["pending"]} or (
                    state == "completed" and stamp and stamp >= cutoff
                ):
                    print(key, state, stamp, ident)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
