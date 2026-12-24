"""Durable handoff identities and single-incident escalation. Never run work from a receipt."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time

from t3_orchestrator.dispatch_guard import claim, digest
from t3_orchestrator.route_worker import save


def revision_slot(key, previous, kind):
    return digest([key, previous, "assignment" if kind == "TASK" else "response"])


def reserve(root: Path, key, sender, target, kind, previous, envelope, source=None):
    """Reserve before exposing a send argument. Exact recovery returns the identical request ID."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(root / "handoffs.sqlite", timeout=3)
    try:
        with db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS intents (
                slot TEXT PRIMARY KEY, task TEXT NOT NULL, sender TEXT NOT NULL,
                target TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL,
                source TEXT, prepared REAL NOT NULL, observed REAL)"""
            )
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS one_approval ON intents(source) WHERE source IS NOT NULL"
            )
            slot = revision_slot(key, previous, kind)
            fingerprint = digest(
                [
                    sender,
                    envelope["threadId"],
                    envelope["clientRequestId"],
                    envelope["message"],
                ]
            )
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT fingerprint,source FROM intents WHERE slot=?", (slot,)
            ).fetchone()
            if row:
                if row != (fingerprint, source):
                    raise ValueError(
                        "conflicting handoff already prepared. Check receipt before recovery"
                    )
                return
            try:
                db.execute(
                    "INSERT INTO intents VALUES (?,?,?,?,?,?,?,?,NULL)",
                    (slot, key, sender, target, kind, fingerprint, source, time.time()),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("approval already bound to a different handoff") from exc
    finally:
        db.close()


def reconcile_intents(root: Path, observed, now, record=False):
    path = Path(root) / "handoffs.sqlite"
    if not path.is_file():
        return []
    db = sqlite3.connect(path, timeout=2)
    try:
        with db:
            pending = db.execute(
                "SELECT slot,task,fingerprint,prepared FROM intents WHERE observed IS NULL"
            ).fetchall()
            alerts = []
            for slot, task, fp, stamp in pending:
                if fp in observed:
                    if record:
                        db.execute("UPDATE intents SET observed=? WHERE slot=?", (now, slot))
                elif now - stamp >= 600:
                    alerts.append("unconfirmed handoff " + task)
            return alerts
    finally:
        db.close()


def emit_once(inbox: Path, identity):
    """Publish atomically to the routine inbox. Never copy chat text."""
    inbox = Path(inbox)
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = inbox / ("mate-watch-" + identity + ".json")
    receipt = {
        "routine": "mate-watch",
        "status": "blocked",
        "needs_claude": True,
        "summary": "A handoff or service check needs investigation. Check mate-status and current T3 evidence. For queued reports inspect mate-status --inbox.",
        "needs_claude_reason": "Check the current owner before acting. For pending reports verify actual evidence, then pipe the reference to mate-status --reviewed TASK CHAIN. For a failed worker use mate-recovery <role> and inspect both T3 assignments and actual outputs before linking a replacement with --reviewed. Never re-send a message or repeat an external action from this alert.",
    }
    with tempfile.NamedTemporaryFile(dir=inbox, delete=False, mode="w") as handle:
        temp = handle.name
        json.dump(receipt, handle)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.link(temp, target)
    except FileExistsError:
        pass
    finally:
        os.unlink(temp)


def escalate(root: Path, inbox: Path, report, now):
    """Two consecutive samples, one note per unresolved incident. Respect disabled operation."""
    root = Path(root)
    if (root / "disable-alerts").exists():
        return
    with claim(root, "incidents") as ledger:
        if ledger is None:
            return
        previous = json.loads(ledger.read_text()) if ledger.exists() else {}
        if not isinstance(previous, dict):
            raise ValueError("invalid incident state")
        events = set(report["alerts"])
        live = {} if report.get("roles_complete") is True else dict(previous)
        due = []
        for event in sorted(events):
            key = digest(event)
            item = dict(previous.get(key, {"first": now, "notified": False}))
            if not item["notified"]:
                if not 0 <= now - item.get("last", item["first"]) <= 150:
                    item["first"] = now
                item["last"] = now
            if not item["notified"] and now - item["first"] >= 55:
                due.append([key, item["first"]])
            live[key] = item
        if due:
            emit_once(inbox, digest(due))
            for key, _ in due:
                live[key]["notified"] = True
        if previous != live:
            save(ledger, live)


def bindings_for_read(root: Path):
    """Load exact local intents and any optional frozen pre-ledger index."""
    root = Path(root)
    expected = {}
    required = {}
    revisions = {}
    legacy = root / "pre-ledger.json"
    if legacy.is_file():
        required.update(json.loads(legacy.read_text()))
        expected.update(required)
    path = root / "handoffs.sqlite"
    if path.is_file():
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            for fp, key, seen, slot, sender, target, kind in db.execute(
                "SELECT fingerprint,task,observed,slot,sender,target,kind FROM intents"
            ):
                if fp in revisions:
                    raise ValueError("duplicate handoff fingerprint")
                revisions[fp] = (slot, sender, target, kind)
                expected[fp] = key
                if seen is not None:
                    required[fp] = key
        finally:
            db.close()
    return expected, required, revisions


def consistent_revisions(key, events, revisions):
    """Verify continuity even if a missing message was never marked observed."""
    previous = None
    for stamp, fp, sender, target, kind in sorted(events):
        if previous is not None and stamp <= previous:
            return False
        if fp in revisions:
            expected = (revision_slot(key, previous, kind), sender, target, kind)
            if revisions[fp] != expected:
                return False
        previous = stamp
    return True


def review(root: Path, report, key, reference):
    """Record a Hub review attestation. No delivery or approval authority."""
    ticket = report["tickets"].get(key)
    if not ticket or ticket["state"] != "reported" or not ticket.get("chain"):
        raise ValueError("no bound final report")
    if len(reference.strip()) < 8 or key in report.get("disputed", []):
        raise ValueError("inspect the disputed handoff or supply an evidence reference")
    with claim(Path(root) / "reviewed", digest(key)) as path:
        if path is None:
            raise ValueError("review unavailable")
        record = dict(chain=ticket["chain"], reference=digest(reference.strip()))
        if path.exists():
            if json.loads(path.read_text()) != record:
                raise ValueError("prior review differs")
            return
        save(path, record)


def check_reviews(root: Path, report, chains, now):
    root = Path(root)
    for key, ticket in report["tickets"].items():
        if ticket["state"] != "reported":
            continue
        ticket["chain"] = digest(sorted(chains[key]))
        path = root / "reviewed" / (digest(key) + ".json")
        ticket["review"] = "pending"
        if key in report["disputed"]:
            continue
        if path.exists() or path.is_symlink():
            try:
                if not path.is_symlink() and path.is_file():
                    receipt = json.loads(path.read_text())
                    if (
                        isinstance(receipt, dict)
                        and set(receipt) == {"chain", "reference"}
                        and receipt["chain"] == ticket["chain"]
                        and isinstance(receipt["reference"], str)
                        and re.fullmatch(r"[0-9a-f]{64}", receipt["reference"])
                    ):
                        ticket["review"] = "checked"
                        continue
            except (OSError, ValueError, KeyError, TypeError):
                pass
            report["alerts"].append("review receipt changed " + key)
        elif now - ticket["updated"] >= 1800:
            report["alerts"].append("review report " + key)
