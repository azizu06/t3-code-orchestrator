"""Unified local SQLite task ledger extending handoffs.sqlite (mode 0600)."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from t3_orchestrator.config import state_dir
from t3_orchestrator.contracts import MAX_HIERARCHY_DEPTH, TaskContract, validate_contract
from t3_orchestrator.dispatch_guard import digest
from t3_orchestrator.protocol import ALL_KINDS, Envelope, EVIDENCE_RE
from t3_orchestrator.workers import TASK

SCHEMA_VERSION = 2

VALID_STATES = (
    "pending",
    "assigned",
    "active",
    "question",
    "blocked",
    "reported",
    "verified",
    "delivered",
    "failed",
    "cancelled",
)
TERMINAL_STATES = ("delivered", "cancelled")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS intents (
    slot TEXT PRIMARY KEY,
    task TEXT NOT NULL,
    sender TEXT NOT NULL,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    source TEXT,
    prepared REAL NOT NULL,
    observed REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_approval
    ON intents(source) WHERE source IS NOT NULL;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    parent_task_id TEXT REFERENCES tasks(task_id),
    depth INTEGER NOT NULL CHECK (depth >= 0 AND depth <= 2),
    owner_role TEXT NOT NULL,
    parent_role TEXT NOT NULL,
    level TEXT NOT NULL CHECK (level IN ('first-mate', 'second-mate', 'crew-mate')),
    contract_json TEXT NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    thread_id TEXT,
    run_id TEXT,
    worktree_path TEXT,
    branch TEXT,
    provider_instance TEXT,
    model TEXT,
    evidence_json TEXT,
    verification_json TEXT,
    delivery_summary TEXT,
    last_error_class TEXT,
    last_error_detail TEXT,
    last_event_at REAL NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_role);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);

CREATE TABLE IF NOT EXISTS task_attempts (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt_no INTEGER NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,
    provider_instance TEXT,
    model TEXT,
    thread_id TEXT,
    run_id TEXT,
    status TEXT NOT NULL,
    error_class TEXT,
    error_detail TEXT,
    created_at REAL NOT NULL,
    finished_at REAL,
    PRIMARY KEY (task_id, attempt_no)
);

CREATE TABLE IF NOT EXISTS envelopes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    sender TEXT NOT NULL,
    target TEXT NOT NULL,
    sender_level INTEGER NOT NULL,
    target_level INTEGER NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    client_request_id TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_envelopes_task ON envelopes(task_id);

CREATE TABLE IF NOT EXISTS wakes (
    wake_id TEXT PRIMARY KEY,
    target_role TEXT NOT NULL,
    task_id TEXT,
    incident_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    client_request_id TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    sent_at REAL,
    acked_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wakes_open_incident
    ON wakes(incident_key) WHERE acked_at IS NULL;

CREATE TABLE IF NOT EXISTS incidents (
    incident_key TEXT PRIMARY KEY,
    task_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    notified_at REAL,
    cleared_at REAL
);
"""


class LedgerError(ValueError):
    """Raised when a ledger operation violates state transitions or invariants."""


def default_ledger_root() -> Path:
    return state_dir() / "mate-audit"


class TaskLedger:
    """Single source of truth for tasks, attempts, envelopes, wakes, and incidents."""

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else default_ledger_root()
        self.db_path = self.root / "handoffs.sqlite"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _secure_mode(self) -> None:
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            with conn:
                conn.executescript(SCHEMA_SQL)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('version', ?)",
                    (str(SCHEMA_VERSION),),
                )
        self._secure_mode()

    def _row_to_task(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["contract"] = json.loads(d.pop("contract_json"))
        d["evidence"] = json.loads(d.pop("evidence_json")) if d["evidence_json"] else None
        d["verification"] = (
            json.loads(d.pop("verification_json")) if d["verification_json"] else None
        )
        return d

    def create_task(
        self,
        *,
        task_id: str,
        owner_role: str,
        parent_role: str,
        level: str,
        contract: dict[str, Any] | TaskContract,
        parent_task_id: str | None = None,
        thread_id: str | None = None,
        worktree_path: str | None = None,
        branch: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not TASK.fullmatch(task_id):
            raise LedgerError(f"invalid task_id {task_id!r}")
        if level not in ("first-mate", "second-mate", "crew-mate"):
            raise LedgerError(f"invalid level {level!r}")
        level_depth = {"first-mate": 0, "second-mate": 1, "crew-mate": 2}[level]
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                if parent_task_id is not None:
                    parent = conn.execute(
                        "SELECT depth, level, owner_role FROM tasks WHERE task_id=?",
                        (parent_task_id,),
                    ).fetchone()
                    if parent is None:
                        raise LedgerError(f"unknown parent_task_id {parent_task_id!r}")
                    if parent["depth"] >= MAX_HIERARCHY_DEPTH or parent["level"] == "crew-mate":
                        raise LedgerError("Crew Mates cannot start workers (depth cap is 3)")
                    depth = max(level_depth, parent["depth"] + 1)
                else:
                    depth = level_depth
                validated = validate_contract(contract, depth=depth)
                try:
                    conn.execute(
                        """INSERT INTO tasks (
                            task_id, parent_task_id, depth, owner_role, parent_role, level,
                            contract_json, state, attempts, max_retries, thread_id, run_id,
                            worktree_path, branch, provider_instance, model,
                            evidence_json, verification_json, delivery_summary,
                            last_error_class, last_error_detail, last_event_at, created_at, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,0,?,?,NULL,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,?,?,?)""",
                        (
                            task_id,
                            parent_task_id,
                            depth,
                            owner_role,
                            parent_role,
                            level,
                            json.dumps(validated.to_dict(), sort_keys=True),
                            "pending",
                            validated.retry_limit,
                            thread_id,
                            worktree_path,
                            branch,
                            stamp,
                            stamp,
                            stamp,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise LedgerError(f"task {task_id!r} already exists") from exc
                row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                return self._row_to_task(row)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def list_tasks(
        self,
        *,
        owner_role: str | None = None,
        state: str | None = None,
        parent_task_id: str | None = None,
        include_terminal: bool = True,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if owner_role is not None:
            clauses.append("owner_role=?")
            params.append(owner_role)
        if state is not None:
            clauses.append("state=?")
            params.append(state)
        if parent_task_id is not None:
            clauses.append("parent_task_id=?")
            params.append(parent_task_id)
        if not include_terminal:
            clauses.append("state NOT IN ('delivered', 'cancelled')")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks{where} ORDER BY created_at ASC, task_id ASC", params
            ).fetchall()
            return [self._row_to_task(r) for r in rows]  # type: ignore[misc]

    def bind_thread(
        self,
        task_id: str,
        *,
        thread_id: str,
        run_id: str | None = None,
        worktree_path: str | None = None,
        branch: str | None = None,
        provider_instance: str | None = None,
        model: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                cur = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if cur is None:
                    raise LedgerError(f"unknown task {task_id!r}")
                conn.execute(
                    """UPDATE tasks SET
                        thread_id=?,
                        run_id=COALESCE(?, run_id),
                        worktree_path=COALESCE(?, worktree_path),
                        branch=COALESCE(?, branch),
                        provider_instance=COALESCE(?, provider_instance),
                        model=COALESCE(?, model),
                        updated_at=?
                    WHERE task_id=?""",
                    (
                        thread_id,
                        run_id,
                        worktree_path,
                        branch,
                        provider_instance,
                        model,
                        stamp,
                        task_id,
                    ),
                )
                row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                return self._row_to_task(row)  # type: ignore[return-value]

    def reserve_attempt(
        self,
        task_id: str,
        action: str,
        *,
        provider_instance: str | None = None,
        model: str | None = None,
        thread_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Reserve a bounded, idempotent attempt with one deterministic request_id per (task, attempt)."""
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if task is None:
                    raise LedgerError(f"unknown task {task_id!r}")
                existing = conn.execute(
                    """SELECT * FROM task_attempts
                       WHERE task_id=? AND status='pending'
                       ORDER BY attempt_no DESC LIMIT 1""",
                    (task_id,),
                ).fetchone()
                if existing is not None:
                    if existing["action"] != action:
                        raise LedgerError(
                            f"task {task_id!r} already has pending attempt #{existing['attempt_no']} ({existing['action']})"
                        )
                    return dict(existing)
                attempt_no = int(task["attempts"]) + 1
                req_id = f"fm-{task_id}-a{attempt_no}-{action}"
                conn.execute(
                    """INSERT INTO task_attempts (
                        task_id, attempt_no, request_id, action, provider_instance, model,
                        thread_id, run_id, status, error_class, error_detail, created_at, finished_at
                    ) VALUES (?,?,?,?,?,?,?,NULL,'pending',NULL,NULL,?,NULL)""",
                    (
                        task_id,
                        attempt_no,
                        req_id,
                        action,
                        provider_instance or task["provider_instance"],
                        model or task["model"],
                        thread_id or task["thread_id"],
                        stamp,
                    ),
                )
                conn.execute(
                    "UPDATE tasks SET attempts=?, updated_at=?, last_event_at=? WHERE task_id=?",
                    (attempt_no, stamp, stamp, task_id),
                )
                row = conn.execute(
                    "SELECT * FROM task_attempts WHERE task_id=? AND attempt_no=?",
                    (task_id, attempt_no),
                ).fetchone()
                return dict(row)

    def finish_attempt(
        self,
        task_id: str,
        attempt_no: int,
        status: str,
        *,
        run_id: str | None = None,
        thread_id: str | None = None,
        provider_instance: str | None = None,
        model: str | None = None,
        error_class: str | None = None,
        error_detail: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """UPDATE task_attempts SET
                        status=?, run_id=COALESCE(?, run_id),
                        thread_id=COALESCE(?, thread_id),
                        provider_instance=COALESCE(?, provider_instance),
                        model=COALESCE(?, model),
                        error_class=?, error_detail=?, finished_at=?
                    WHERE task_id=? AND attempt_no=?""",
                    (
                        status,
                        run_id,
                        thread_id,
                        provider_instance,
                        model,
                        error_class,
                        error_detail,
                        stamp,
                        task_id,
                        attempt_no,
                    ),
                )
                conn.execute(
                    """UPDATE tasks SET
                        run_id=COALESCE(?, run_id),
                        thread_id=COALESCE(?, thread_id),
                        provider_instance=COALESCE(?, provider_instance),
                        model=COALESCE(?, model),
                        last_error_class=COALESCE(?, last_error_class),
                        last_error_detail=COALESCE(?, last_error_detail),
                        last_event_at=?, updated_at=?
                    WHERE task_id=?""",
                    (
                        run_id,
                        thread_id,
                        provider_instance,
                        model,
                        error_class,
                        error_detail,
                        stamp,
                        stamp,
                        task_id,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM task_attempts WHERE task_id=? AND attempt_no=?",
                    (task_id, attempt_no),
                ).fetchone()
                if row is None:
                    raise LedgerError(f"unknown attempt {task_id}#{attempt_no}")
                return dict(row)

    def list_attempts(self, task_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM task_attempts WHERE task_id=? ORDER BY attempt_no ASC", (task_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def record_envelope(self, envelope: Envelope, *, now: float | None = None) -> dict[str, Any]:
        """Record a protocol envelope idempotently and advance task state."""
        if envelope.kind not in ALL_KINDS:
            raise LedgerError(f"invalid kind {envelope.kind!r}")
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                task = conn.execute(
                    "SELECT * FROM tasks WHERE task_id=?", (envelope.task_id,)
                ).fetchone()
                if task is None:
                    raise LedgerError(f"unknown task {envelope.task_id!r}")
                dup = conn.execute(
                    "SELECT * FROM envelopes WHERE client_request_id=?",
                    (envelope.client_request_id,),
                ).fetchone()
                if dup is not None:
                    return self._row_to_task(task)  # type: ignore[return-value]

                cur_state = task["state"]
                if cur_state in TERMINAL_STATES:
                    raise LedgerError(f"task {envelope.task_id!r} is already {cur_state}")

                evidence_json = task["evidence_json"]
                if envelope.kind == "DONE":
                    if not EVIDENCE_RE.search(envelope.body):
                        raise LedgerError("DONE requires non-empty Evidence")
                    evidence_lines = [
                        line.strip()
                        for line in envelope.body.splitlines()
                        if EVIDENCE_RE.match(line)
                    ]
                    evidence_json = json.dumps(
                        {"lines": evidence_lines, "body": envelope.body, "reported_at": stamp},
                        sort_keys=True,
                    )
                    next_state = "reported"
                elif envelope.kind == "TASK":
                    next_state = "assigned"
                elif envelope.kind == "ACK":
                    next_state = "active"
                elif envelope.kind == "UPDATE":
                    next_state = cur_state if cur_state in ("question", "blocked") else "active"
                elif envelope.kind == "ASK":
                    next_state = "question"
                elif envelope.kind == "ANSWER":
                    if cur_state not in ("question", "blocked"):
                        raise LedgerError(
                            f"ANSWER requires task in question/blocked state, got {cur_state!r}"
                        )
                    next_state = "active"
                elif envelope.kind == "BLOCKED":
                    next_state = "blocked"
                elif envelope.kind == "FAILED":
                    next_state = "failed"
                else:
                    raise LedgerError(f"unhandled kind {envelope.kind!r}")

                conn.execute(
                    """INSERT INTO envelopes (
                        task_id, sender, target, sender_level, target_level,
                        kind, body, client_request_id, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        envelope.task_id,
                        envelope.sender,
                        envelope.target,
                        envelope.sender_level,
                        envelope.target_level,
                        envelope.kind,
                        envelope.body,
                        envelope.client_request_id,
                        stamp,
                    ),
                )
                conn.execute(
                    """UPDATE tasks SET state=?, evidence_json=?, last_event_at=?, updated_at=?
                       WHERE task_id=?""",
                    (next_state, evidence_json, stamp, stamp, envelope.task_id),
                )
                row = conn.execute(
                    "SELECT * FROM tasks WHERE task_id=?", (envelope.task_id,)
                ).fetchone()
                return self._row_to_task(row)  # type: ignore[return-value]

    def list_envelopes(self, task_id: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if task_id is None:
                rows = conn.execute("SELECT * FROM envelopes ORDER BY id ASC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM envelopes WHERE task_id=? ORDER BY id ASC", (task_id,)
                ).fetchall()
            return [dict(r) for r in rows]

    def set_state(
        self,
        task_id: str,
        state: str,
        *,
        error_class: str | None = None,
        error_detail: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        if state not in VALID_STATES:
            raise LedgerError(f"invalid state {state!r}")
        if state in ("verified", "delivered"):
            raise LedgerError("use verify_task() and deliver_task() for verification/delivery")
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is None:
                    raise LedgerError(f"unknown task {task_id!r}")
                conn.execute(
                    """UPDATE tasks SET
                        state=?,
                        last_error_class=COALESCE(?, last_error_class),
                        last_error_detail=COALESCE(?, last_error_detail),
                        last_event_at=?, updated_at=?
                    WHERE task_id=?""",
                    (state, error_class, error_detail, stamp, stamp, task_id),
                )
                updated = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                return self._row_to_task(updated)  # type: ignore[return-value]

    def verify_task(
        self,
        task_id: str,
        *,
        verifier_role: str,
        checks_passed: bool,
        detail: str,
        evidence_ref: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Verify a reported DONE claim. Fails closed if evidence is missing or checks failed."""
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is None:
                    raise LedgerError(f"unknown task {task_id!r}")
                if row["state"] != "reported":
                    raise LedgerError(
                        f"cannot verify task {task_id!r} in state {row['state']!r}; must be 'reported'"
                    )
                if not row["evidence_json"]:
                    raise LedgerError(f"task {task_id!r} has no recorded evidence")
                if not detail.strip():
                    raise LedgerError("verification detail is required")
                verification = {
                    "verifier": verifier_role,
                    "passed": bool(checks_passed),
                    "detail": detail.strip(),
                    "evidence_ref": evidence_ref,
                    "verified_at": stamp,
                }
                next_state = "verified" if checks_passed else "failed"
                conn.execute(
                    """UPDATE tasks SET
                        state=?, verification_json=?, last_event_at=?, updated_at=?
                    WHERE task_id=?""",
                    (next_state, json.dumps(verification, sort_keys=True), stamp, stamp, task_id),
                )
                updated = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                return self._row_to_task(updated)  # type: ignore[return-value]

    def deliver_task(
        self, task_id: str, *, summary: str, now: float | None = None
    ) -> dict[str, Any]:
        """Deliver a verified task to the person. Refuses if only 'reported' or unverified."""
        if not summary.strip():
            raise LedgerError("delivery summary cannot be empty")
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is None:
                    raise LedgerError(f"unknown task {task_id!r}")
                if row["state"] != "verified":
                    raise LedgerError(
                        f"refusing to deliver task {task_id!r} in state {row['state']!r}; parent must verify first"
                    )
                ver = json.loads(row["verification_json"] or "{}")
                if ver.get("passed") is not True:
                    raise LedgerError(f"refusing to deliver task {task_id!r}; verification did not pass")
                conn.execute(
                    """UPDATE tasks SET state='delivered', delivery_summary=?, last_event_at=?, updated_at=?
                       WHERE task_id=?""",
                    (summary.strip(), stamp, stamp, task_id),
                )
                updated = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                return self._row_to_task(updated)  # type: ignore[return-value]

    # --- Durable wake queue and incident deduplication ---

    def enqueue_wake(
        self,
        *,
        target_role: str,
        incident_key: str,
        kind: str,
        payload: dict[str, Any],
        task_id: str | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Durably enqueue a wake keyed by incident_key. Returns (wake_row, created)."""
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                existing = conn.execute(
                    "SELECT * FROM wakes WHERE incident_key=? AND acked_at IS NULL",
                    (incident_key,),
                ).fetchone()
                if existing is not None:
                    return self._row_to_wake(existing), False
                wake_id = f"wake-{digest([target_role, incident_key, stamp])[:16]}"
                cid = f"fm-wake-{digest([target_role, incident_key, kind])[:32]}"
                # If a previous acked wake had the exact same incident_key, salt cid with stamp.
                if conn.execute(
                    "SELECT 1 FROM wakes WHERE client_request_id=?", (cid,)
                ).fetchone():
                    cid = f"fm-wake-{digest([target_role, incident_key, kind, stamp])[:32]}"
                conn.execute(
                    """INSERT INTO wakes (
                        wake_id, target_role, task_id, incident_key, kind,
                        payload_json, client_request_id, created_at, sent_at, acked_at
                    ) VALUES (?,?,?,?,?,?,?,?,NULL,NULL)""",
                    (
                        wake_id,
                        target_role,
                        task_id,
                        incident_key,
                        kind,
                        json.dumps(payload, sort_keys=True),
                        cid,
                        stamp,
                    ),
                )
                row = conn.execute("SELECT * FROM wakes WHERE wake_id=?", (wake_id,)).fetchone()
                return self._row_to_wake(row), True

    def mark_wake_sent(self, wake_id: str, *, now: float | None = None) -> dict[str, Any]:
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "UPDATE wakes SET sent_at=COALESCE(sent_at, ?) WHERE wake_id=?",
                    (stamp, wake_id),
                )
                row = conn.execute("SELECT * FROM wakes WHERE wake_id=?", (wake_id,)).fetchone()
                if row is None:
                    raise LedgerError(f"unknown wake {wake_id!r}")
                return self._row_to_wake(row)

    def ack_wake(self, wake_id: str, *, now: float | None = None) -> dict[str, Any]:
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                row = conn.execute("SELECT * FROM wakes WHERE wake_id=?", (wake_id,)).fetchone()
                if row is None:
                    raise LedgerError(f"unknown wake {wake_id!r}")
                conn.execute(
                    "UPDATE wakes SET acked_at=COALESCE(acked_at, ?) WHERE wake_id=?",
                    (stamp, wake_id),
                )
                updated = conn.execute("SELECT * FROM wakes WHERE wake_id=?", (wake_id,)).fetchone()
                return self._row_to_wake(updated)

    def pending_wakes(self, *, target_role: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if target_role is None:
                rows = conn.execute(
                    "SELECT * FROM wakes WHERE acked_at IS NULL ORDER BY created_at ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM wakes WHERE acked_at IS NULL AND target_role=? ORDER BY created_at ASC",
                    (target_role,),
                ).fetchall()
            return [self._row_to_wake(r) for r in rows]

    def _row_to_wake(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["payload"] = json.loads(d.pop("payload_json"))
        return d

    def record_incident(
        self,
        incident_key: str,
        *,
        kind: str,
        detail: str,
        task_id: str | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Record an incident. Returns (incident, is_new_unnotified)."""
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                existing = conn.execute(
                    "SELECT * FROM incidents WHERE incident_key=?", (incident_key,)
                ).fetchone()
                if existing is not None and existing["cleared_at"] is None:
                    conn.execute(
                        "UPDATE incidents SET last_seen=?, detail=? WHERE incident_key=?",
                        (stamp, detail, incident_key),
                    )
                    updated = conn.execute(
                        "SELECT * FROM incidents WHERE incident_key=?", (incident_key,)
                    ).fetchone()
                    return dict(updated), updated["notified_at"] is None
                conn.execute(
                    """INSERT OR REPLACE INTO incidents (
                        incident_key, task_id, kind, detail, first_seen, last_seen, notified_at, cleared_at
                    ) VALUES (?,?,?,?,?,?,NULL,NULL)""",
                    (incident_key, task_id, kind, detail, stamp, stamp),
                )
                created = conn.execute(
                    "SELECT * FROM incidents WHERE incident_key=?", (incident_key,)
                ).fetchone()
                return dict(created), True

    def mark_incident_notified(self, incident_key: str, *, now: float | None = None) -> None:
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "UPDATE incidents SET notified_at=COALESCE(notified_at, ?) WHERE incident_key=?",
                    (stamp, incident_key),
                )

    def clear_incident(self, incident_key: str, *, now: float | None = None) -> None:
        stamp = time.time() if now is None else now
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "UPDATE incidents SET cleared_at=? WHERE incident_key=? AND cleared_at IS NULL",
                    (stamp, incident_key),
                )

    def open_incidents(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM incidents WHERE cleared_at IS NULL ORDER BY first_seen ASC"
            ).fetchall()
            return [dict(r) for r in rows]
