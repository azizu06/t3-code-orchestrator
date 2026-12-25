"""Validated task contracts enforced before launching any worker."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

EFFECT_LEVELS = ("none", "local", "external")
DELIVERY_MODES = ("report", "branch", "pr")
CHECK_KINDS = ("command", "file", "pr_green", "assertion")
MAX_HIERARCHY_DEPTH = 2  # 0 = first-mate, 1 = second-mate, 2 = crew-mate
MAX_RETRY_LIMIT = 5


class ContractError(ValueError):
    """Raised when a task contract is incomplete or violates hierarchy bounds."""


@dataclass(frozen=True)
class ApprovalQuote:
    quote: str
    scope: str
    source_message_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"quote": self.quote, "scope": self.scope}
        if self.source_message_id:
            data["source_message_id"] = self.source_message_id
        return data


@dataclass(frozen=True)
class DoneCheck:
    kind: str
    value: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "value": self.value}


@dataclass(frozen=True)
class TaskContract:
    goal: str
    done_when: tuple[DoneCheck, ...]
    allowed_scope: tuple[str, ...]
    effects: str
    delivery: str
    retry_limit: int = 2
    approval_quote: ApprovalQuote | None = None

    def allows_auto_restart(self) -> bool:
        return self.effects != "external" and self.retry_limit > 0

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "goal": self.goal,
            "done_when": [check.to_dict() for check in self.done_when],
            "allowed_scope": list(self.allowed_scope),
            "effects": self.effects,
            "delivery": self.delivery,
            "retry_limit": self.retry_limit,
        }
        if self.approval_quote is not None:
            data["approval_quote"] = self.approval_quote.to_dict()
        return data


def _parse_done_when(raw: Any) -> tuple[DoneCheck, ...]:
    if not isinstance(raw, list) or not raw:
        raise ContractError("contract missing done_when: at least one check is required")
    checks: list[DoneCheck] = []
    for item in raw:
        if isinstance(item, str):
            text = item.strip()
            if not text:
                raise ContractError("done_when entry cannot be blank")
            checks.append(DoneCheck(kind="assertion", value=text))
        elif isinstance(item, dict):
            kind = item.get("kind")
            value = item.get("value") or item.get("command") or item.get("path") or item.get("text")
            if kind not in CHECK_KINDS or not isinstance(value, str) or not value.strip():
                raise ContractError(
                    f"invalid done_when entry; expected kind in {CHECK_KINDS} and non-empty value"
                )
            checks.append(DoneCheck(kind=kind, value=value.strip()))
        else:
            raise ContractError("done_when entries must be strings or check objects")
    return tuple(checks)


def _parse_scope(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ContractError("allowed_scope cannot be blank")
        return (text,)
    if not isinstance(raw, list) or not raw:
        raise ContractError("contract missing allowed_scope")
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ContractError("allowed_scope entries must be non-empty strings")
        cleaned.append(item.strip())
    return tuple(cleaned)


def _parse_approval(raw: Any) -> ApprovalQuote | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ContractError("approval_quote must be an object with quote and scope")
    quote = raw.get("quote")
    scope = raw.get("scope")
    source_id = raw.get("source_message_id")
    if not isinstance(quote, str) or not quote.strip():
        raise ContractError("approval_quote.quote must be non-empty")
    if not isinstance(scope, str) or not scope.strip():
        raise ContractError("approval_quote.scope must be non-empty")
    if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
        raise ContractError("approval_quote.source_message_id must be a non-empty string")
    return ApprovalQuote(
        quote=quote.strip(),
        scope=scope.strip(),
        source_message_id=source_id.strip() if isinstance(source_id, str) else None,
    )


def validate_contract(raw: dict[str, Any] | TaskContract, *, depth: int = 1) -> TaskContract:
    """Validate a task contract and enforce the three-level hierarchy depth cap."""
    if not isinstance(depth, int) or isinstance(depth, bool) or depth < 0:
        raise ContractError("depth must be a non-negative integer")
    if depth > MAX_HIERARCHY_DEPTH:
        raise ContractError(
            f"hierarchy depth {depth} exceeds maximum {MAX_HIERARCHY_DEPTH}; Crew Mates cannot start workers"
        )
    if isinstance(raw, TaskContract):
        raw = raw.to_dict()
    if not isinstance(raw, dict):
        raise ContractError("contract must be a JSON object")

    goal = raw.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise ContractError("contract missing goal")

    effects = raw.get("effects")
    if effects not in EFFECT_LEVELS:
        raise ContractError(f"contract missing or invalid effects; expected one of {EFFECT_LEVELS}")

    delivery = raw.get("delivery")
    if delivery not in DELIVERY_MODES:
        raise ContractError(f"contract missing or invalid delivery; expected one of {DELIVERY_MODES}")

    done_when = _parse_done_when(raw.get("done_when"))
    allowed_scope = _parse_scope(raw.get("allowed_scope"))
    approval_quote = _parse_approval(raw.get("approval_quote"))

    retry_limit = raw.get("retry_limit", 0 if effects == "external" else 2)
    if (
        not isinstance(retry_limit, int)
        or isinstance(retry_limit, bool)
        or not 0 <= retry_limit <= MAX_RETRY_LIMIT
    ):
        raise ContractError(f"retry_limit must be an integer between 0 and {MAX_RETRY_LIMIT}")

    return TaskContract(
        goal=goal.strip(),
        done_when=done_when,
        allowed_scope=allowed_scope,
        effects=effects,
        delivery=delivery,
        retry_limit=retry_limit,
        approval_quote=approval_quote,
    )
