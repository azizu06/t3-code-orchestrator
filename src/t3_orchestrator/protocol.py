"""Unified message protocol across First Mate, Second Mate, and Crew Mate legs."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any

from t3_orchestrator.workers import TASK

ALL_KINDS = ("TASK", "ACK", "UPDATE", "ASK", "ANSWER", "BLOCKED", "DONE", "FAILED")
DOWNWARD_KINDS = ("TASK", "ANSWER")
UPWARD_KINDS = ("ACK", "UPDATE", "ASK", "BLOCKED", "DONE", "FAILED")

ENVELOPE_RE = re.compile(
    r"^\[([a-z0-9][a-z0-9_-]{0,63})\]\s+"
    r"(TASK|ACK|UPDATE|ASK|ANSWER|BLOCKED|DONE|FAILED):\s*"
    r"\[id=([a-zA-Z0-9_-]{1,96})\]\s+(.+)$",
    re.S,
)
EVIDENCE_RE = re.compile(r"(?im)^Evidence:[ \t]*\S")


class ProtocolError(ValueError):
    """Raised when an envelope violates hierarchy direction, fields, or depth rules."""


@dataclass(frozen=True)
class Envelope:
    sender: str
    target: str
    kind: str
    task_id: str
    body: str
    sender_level: int
    target_level: int
    client_request_id: str
    message: str
    target_thread_id: str | None = None

    def to_send_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": "auto",
            "clientRequestId": self.client_request_id,
            "message": self.message,
        }
        if self.target_thread_id:
            payload["threadId"] = self.target_thread_id
        return payload


def validate_leg(sender: str, target: str, sender_level: int, target_level: int, kind: str) -> None:
    """Enforce one-level-up or one-level-down messaging and forbid Crew-to-person messages."""
    if sender == target:
        raise ProtocolError("sender and target cannot be identical")
    if sender_level < 0 or target_level < 0 or sender_level > 2 or target_level > 2:
        raise ProtocolError("hierarchy levels must be 0 (first-mate), 1 (second-mate), or 2 (crew-mate)")
    if sender_level == 2 and target == "person":
        raise ProtocolError("Crew Mates never address the person")
    if kind not in ALL_KINDS:
        raise ProtocolError(f"unknown message kind {kind!r}")
    delta = target_level - sender_level
    if kind in DOWNWARD_KINDS:
        if delta not in (1, 2):
            raise ProtocolError(f"{kind} must travel downward (sender level {sender_level} -> {target_level})")
        # Direct First Mate -> Crew Mate (0 -> 2) is valid when there is no Second Mate in between.
    else:
        if delta not in (-1, -2):
            raise ProtocolError(f"{kind} must travel upward (sender level {sender_level} -> {target_level})")


def make_client_request_id(
    sender: str, target: str, kind: str, task_id: str, revision: int | str | None, message: str
) -> str:
    digest = hashlib.sha256(
        json.dumps([sender, target, kind, task_id, revision, message], sort_keys=True).encode("utf-8")
    ).hexdigest()
    return f"fm-{digest[:40]}"


def build_envelope(
    *,
    sender: str,
    target: str,
    sender_level: int,
    target_level: int,
    kind: str,
    task_id: str,
    body: str,
    target_thread_id: str | None = None,
    revision: int | str | None = None,
    strict_adjacent: bool = True,
) -> Envelope:
    """Build and validate a typed message envelope for any hierarchy leg."""
    if not TASK.fullmatch(task_id):
        raise ProtocolError(f"invalid task id {task_id!r}")
    cleaned = body.strip()
    if not cleaned:
        raise ProtocolError("message body cannot be empty")
    if len(cleaned) > 19000:
        raise ProtocolError("message body exceeds 19000 characters")
    if strict_adjacent and abs(target_level - sender_level) != 1:
        raise ProtocolError(
            f"messages travel one level up or down only ({sender_level} -> {target_level})"
        )
    validate_leg(sender, target, sender_level, target_level, kind)
    if kind == "DONE" and not EVIDENCE_RE.search(cleaned):
        raise ProtocolError("DONE requires a non-empty 'Evidence: ...' line")
    message = f"[{sender}] {kind}: [id={task_id}] {cleaned}"
    cid = make_client_request_id(sender, target, kind, task_id, revision, message)
    return Envelope(
        sender=sender,
        target=target,
        kind=kind,
        task_id=task_id,
        body=cleaned,
        sender_level=sender_level,
        target_level=target_level,
        client_request_id=cid,
        message=message,
        target_thread_id=target_thread_id,
    )


def parse_envelope(text: str) -> dict[str, str]:
    """Parse a wire envelope string into its components or raise ProtocolError."""
    match = ENVELOPE_RE.match(text.strip())
    if not match:
        raise ProtocolError("text does not match protocol envelope format")
    sender, kind, task_id, body = match.groups()
    if kind == "DONE" and not EVIDENCE_RE.search(body):
        raise ProtocolError("DONE envelope missing Evidence line")
    return {"sender": sender, "kind": kind, "task_id": task_id, "body": body.strip()}
