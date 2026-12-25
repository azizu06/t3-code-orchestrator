"""Dispatch rule loading, validation, expiry and repair for agent-route."""
from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import sys
import time

from t3_orchestrator.config import config_dir

LAST_GOOD = "dispatch-rules.last-good.json"
EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]


def rules_path() -> Path:
    override = os.environ.get("AGENT_ROUTE_RULES")
    return Path(override).expanduser() if override else config_dir() / "dispatch-rules.json"


def effort_of(provider, profile, difficulty, cfg):
    """Validate and return the profile effort, honoring top-tier effort cap."""
    effort = profile.get("effort")
    if provider == "agy":
        named = profile["model"].rsplit("-", 1)[-1]
        if effort not in (None, named):
            raise ValueError(
                f"dispatch rule for {difficulty} gives Gemini effort={effort} but model {profile['model']}"
            )
        effort = named
    if effort not in EFFORT_ORDER:
        raise ValueError(f"dispatch rule for {difficulty} sets no valid effort for {provider}")
    return cap_top_effort(effort, cfg) if difficulty == "top" else effort


def cap_top_effort(effort, cfg):
    cap = cfg.get("top_tier", {}).get("max_effort", "high")
    if EFFORT_ORDER.index(effort) > EFFORT_ORDER.index(cap):
        return cap
    return effort


def expired(profile, today=None) -> bool:
    """A profile's optional `expires` date is the last local day its plan may be picked."""
    last = profile.get("expires")
    return last is not None and (today or date.today()) > date.fromisoformat(last)


def ended_providers(today=None) -> set:
    """Return providers whose every dispatch profile has expired, or none when rules are unreadable."""
    try:
        rules = json.loads(rules_path().read_text(encoding="utf-8"))["rules"]
        live = {}
        for rule in rules:
            for use in rule["use"] if isinstance(rule["use"], list) else [rule["use"]]:
                live.setdefault(use.get("provider", use["harness"]), []).append(not expired(use, today))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()
    return {provider for provider, flags in live.items() if not any(flags)}


def parse_rules(path: Path, cfg: dict):
    """Return {difficulty: {provider: profile}} from dispatch-rules.json, or raise ValueError."""
    try:
        rules = [
            (rule["when"], rule["use"] if isinstance(rule["use"], list) else [rule["use"]])
            for rule in json.loads(path.read_text(encoding="utf-8"))["rules"]
        ]
        table = {}
        for tier, start in cfg["providers"]["rules"].items():
            found = table[tier] = {}
            for when, uses in rules:
                if when.startswith(start):
                    for use in uses:
                        found.setdefault(use.get("provider", use["harness"]), use)
            if not found:
                raise ValueError(f"dispatch rules have no entry starting {start!r}")
            for provider in ("claude", "codex"):
                if provider not in found:
                    raise ValueError(f"dispatch rules for {tier} have no {provider} profile")
            for provider, profile in found.items():
                if not isinstance(profile["model"], str) or not profile["model"]:
                    raise ValueError(f"dispatch rules for {tier} name no model for {provider}")
                effort_of(provider, profile, tier, cfg)
                expired(profile)
    except (
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ) as error:
        raise ValueError(f"cannot read dispatch rules at {path} ({type(error).__name__})") from None
    return table


def replace_file(path: Path, content: bytes):
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_bytes(content)
    os.replace(temporary, path)


def dispatch_table(cfg: dict):
    """Return validated difficulty table, falling back to last-good snapshot on corruption."""
    path = rules_path()
    saved = path.with_name(LAST_GOOD)
    try:
        before = path.read_bytes()
    except OSError:
        before = None
    try:
        table = parse_rules(path, cfg)
    except ValueError as error:
        try:
            table = parse_rules(saved, cfg)
        except ValueError:
            table = None
        if table is None:
            raise error
        print(f"agent-route: {error}; using the last valid rules", file=sys.stderr)
        return table
    try:
        content = path.read_bytes()
        if content == before and (not saved.is_file() or saved.read_bytes() != content):
            replace_file(saved, content)
    except OSError as error:
        print(f"agent-route: could not save the last valid rules ({type(error).__name__})", file=sys.stderr)
    return table


def repair_rules(cfg: dict) -> str:
    """Restore the last valid dispatch rules while keeping the broken file beside them."""
    path = rules_path()
    try:
        parse_rules(path, cfg)
        return f"dispatch rules at {path} are valid"
    except ValueError as error:
        problem = error
    saved = path.with_name(LAST_GOOD)
    parse_rules(saved, cfg)
    content = saved.read_bytes()
    kept = "the file was missing"
    if os.path.lexists(path):
        broken = path.with_name(f"{path.name}.broken-{time.strftime('%Y%m%d-%H%M%S')}")
        os.replace(path, broken)
        kept = f"the broken file is kept at {broken}"
    replace_file(path, content)
    parse_rules(path, cfg)
    return f"restored the last valid rules: {problem}; {kept}"
