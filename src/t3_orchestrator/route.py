"""Deterministic model and effort routing across subscription plans.

Same features in, same model and effort out. Task difficulty selects the model and
effort from configured dispatch rules; fresh quota from quota-axi orders eligible plans.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from t3_orchestrator.config import config_dir
from t3_orchestrator.provider_cli import quota_command

LAST_GOOD = "dispatch-rules.last-good.json"
ROUTE_RE = re.compile(
    r"^ROUTE v1 kind=(?P<kind>\S+) (?:difficulty=(?P<difficulty>\S+)|"
    r"ambiguity=(?P<ambiguity>\S+) blast=(?P<blast>\S+) check=(?P<check>\S+)(?: approved=(?P<approved>fable))?)"
    r" -> model=(?P<model>\S+) effort=(?P<effort>\S+)\s*$",
    re.M,
)
DIFFICULTIES = ("easy", "medium", "hard", "top")
EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]
NO_PLANS = "--difficulty requires a multi-plan providers section in routing.json"


def routing_config_path() -> Path:
    override = os.environ.get("AGENT_ROUTE_CONFIG")
    return Path(override).expanduser() if override else config_dir() / "routing.json"


def rules_path() -> Path:
    override = os.environ.get("AGENT_ROUTE_RULES")
    return Path(override).expanduser() if override else config_dir() / "dispatch-rules.json"


def load(path: Path | None = None) -> dict:
    with open(path or routing_config_path(), encoding="utf-8") as handle:
        return json.load(handle)


def resolve(kind, ambiguity=None, blast=None, check=None, approved_fable=False, cfg=None, difficulty=None):
    """Return (claude_model, effort, score_or_none)."""
    cfg = cfg or load()
    if cfg.get("providers"):
        level = difficulty_for(kind, ambiguity, blast, check, difficulty, cfg)
        if cfg["kinds"][kind]["model"] is None:
            raise ValueError(cfg["kinds"][kind]["claude_refusal"])
        profile = plan_profiles(kind, level, cfg).get("claude")
        if not profile:
            raise ValueError(
                f"{level} {kind} work does not run on the Claude plan under the active routing config; "
                f"`agent-route --pick --kind {kind} --difficulty {level}` lists eligible plans"
            )
        model, effort = profile["model"], effort_of("claude", profile, level, cfg)
        return model, effort, None if difficulty else score_for(kind, ambiguity, blast, check, cfg)
    if difficulty:
        raise ValueError(NO_PLANS)
    return score_route(kind, ambiguity, blast, check, cfg)


def difficulty_for(kind, ambiguity, blast, check, difficulty, cfg):
    """Map named difficulty or three-axis score to one difficulty tier."""
    if kind not in cfg["kinds"]:
        raise ValueError(f"unknown kind {kind!r}; one of {', '.join(cfg['kinds'])}")
    if difficulty:
        if difficulty not in DIFFICULTIES:
            raise ValueError(f"unknown difficulty {difficulty!r}; one of {', '.join(DIFFICULTIES)}")
        if kind == "fable" and difficulty != "top":
            raise ValueError("kind=fable is top-tier work; use --difficulty top")
        if kind == "writing" and difficulty in ("easy", "medium"):
            return "hard"
        return difficulty
    score_for(kind, ambiguity, blast, check, cfg)
    if cfg["kinds"][kind]["model"] is None:
        return "medium"
    return cfg["providers"]["tier_by_claude_model"][score_route(kind, ambiguity, blast, check, cfg)[0]]


def profile_for(provider, difficulty, cfg, kind):
    profile = plan_profiles(kind, difficulty, cfg).get(provider)
    if not profile:
        raise ValueError(f"dispatch rules for {difficulty} have no {provider} profile")
    return profile["model"], effort_of(provider, profile, difficulty, cfg)


def claude_limit(cfg, now=None):
    """Return providers.claude_limit once its start timestamp has passed, else None."""
    limit = (cfg.get("providers") or {}).get("claude_limit")
    if limit and (time.time() if now is None else now) >= datetime.fromisoformat(limit["starts"]).timestamp():
        return limit
    return None


def plan_profiles(kind, difficulty, cfg):
    """Return eligible {provider: profile} entries for this kind and difficulty."""
    table = dispatch_table(cfg)
    profiles = table[difficulty]
    if kind == "writing":
        tiers = {"claude": difficulty, **cfg["providers"].get("writing_tiers", {})}
        profiles = {plan: table[level][plan] for plan, level in tiers.items() if plan in table[level]}
    allowed = cfg["providers"].get("only", {}).get(kind, profiles)
    profiles = {provider: profile for provider, profile in profiles.items() if provider in allowed}
    limit = claude_limit(cfg)
    if not limit or "claude" not in profiles:
        return profiles
    profiles["claude"] = {**profiles["claude"], **limit.get("claude", {}).get(difficulty, {})}
    moved = limit.get("moved", {}).get(difficulty)
    if moved:
        if kind not in limit.get("stays", {}).get(difficulty, []):
            del profiles["claude"]
        if kind not in limit.get("not_for", []) and (kind != "writing" or "claude" not in profiles):
            profiles = {limit["row"]: {**limit["plan"], **moved}, **profiles}
    return profiles


def moved_route(kind, ambiguity, blast, check, difficulty, cfg):
    """Return (row, model, effort, ROUTE line) when Claude work moves to another lane."""
    limit = claude_limit(cfg)
    if not limit:
        return None
    level = difficulty_for(kind, ambiguity, blast, check, difficulty, cfg)
    profiles, row = plan_profiles(kind, level, cfg), limit["row"]
    if "claude" in profiles or row not in profiles:
        return None
    model, effort = profiles[row]["model"], effort_of(row, profiles[row], level, cfg)
    flags = "" if difficulty else f"ambiguity={ambiguity} blast={blast} check={check} "
    return (
        row,
        model,
        effort,
        f"ROUTE v1 harness={row} kind={kind} {flags}difficulty={level} -> model={model} effort={effort}",
    )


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


def score_route(kind, ambiguity, blast, check, cfg):
    kinds = cfg["kinds"]
    score = score_for(kind, ambiguity, blast, check, cfg)
    model = kinds[kind]["model"]
    if model is None:
        raise ValueError(kinds[kind]["claude_refusal"])
    if model == "haiku" and blast == "high":
        model = "sonnet"
    effort = cfg["effort_by_score"]["claude"][str(score)]
    esc = kinds[kind].get("escalate")
    if esc and score >= esc["min_score"]:
        model = esc["model"]
    if top_tier(kind, ambiguity, blast, score, cfg):
        model = cfg["top_tier"]["claude_model"]
    if model == "fable" or model == cfg.get("top_tier", {}).get("claude_model"):
        effort = cap_top_effort(effort, cfg)
    if model == "haiku" and EFFORT_ORDER.index(effort) > EFFORT_ORDER.index("medium"):
        effort = "medium"
    return model, effort, score


def cap_top_effort(effort, cfg):
    cap = cfg.get("top_tier", {}).get("max_effort", "high")
    if EFFORT_ORDER.index(effort) > EFFORT_ORDER.index(cap):
        return cap
    return effort


def top_tier(kind, ambiguity, blast, score, cfg):
    top = cfg.get("top_tier")
    if not top or kind not in top["kinds"]:
        return False
    return (ambiguity == "high" and blast == "high") or (
        kind == "architecture" and score >= top["architecture_min_score"]
    )


def score_for(kind, ambiguity, blast, check, cfg):
    kinds, axes = cfg["kinds"], cfg["axes"]
    if kind not in kinds:
        raise ValueError(f"unknown kind {kind!r}; one of {', '.join(kinds)}")
    for name, val in (("ambiguity", ambiguity), ("blast", blast), ("check", check)):
        if val not in axes[name]:
            raise ValueError(f"unknown {name} {val!r}; one of {', '.join(axes[name])}")
    return sum(axes[name][val] for name, val in (("ambiguity", ambiguity), ("blast", blast), ("check", check)))


def codex_route(kind, ambiguity=None, blast=None, check=None, difficulty=None, cfg=None):
    cfg = cfg or load()
    plans = cfg.get("providers")
    if difficulty and not plans:
        raise ValueError(NO_PLANS)
    if plans:
        difficulty_for(kind, ambiguity, blast, check, difficulty, cfg)
    score = None if difficulty else score_for(kind, ambiguity, blast, check, cfg)
    model = cfg["kinds"][kind]["codex_model"]
    if not model:
        raise ValueError(f"kind={kind} is Claude-only")
    if plans:
        level = difficulty_for(kind, ambiguity, blast, check, difficulty, cfg)
        model, effort = profile_for("codex", level, cfg, kind)
        flags = "" if difficulty else f"ambiguity={ambiguity} blast={blast} check={check} "
        return (
            model,
            effort,
            f"ROUTE v1 harness=codex kind={kind} {flags}difficulty={level} -> model={model} effort={effort}",
        )
    if blast == "high":
        model = cfg["codex"]["high_blast_models"].get(model, model)
    if top_tier(kind, ambiguity, blast, score, cfg):
        model = cfg["top_tier"]["codex_model"]
    requested = cfg["effort_by_score"]["codex"][str(score)]
    routine_efforts = EFFORT_ORDER[:4]
    supported = [
        level for level in routine_efforts if level in cfg["codex"]["supported_efforts"][model]
    ]
    if not supported:
        raise ValueError(f"{model} has no supported routine effort")
    effort = min(
        supported,
        key=lambda level: abs(EFFORT_ORDER.index(level) - EFFORT_ORDER.index(requested)),
    )
    if "astra" in model:
        effort = cap_top_effort(effort, cfg)
    line = (
        f"ROUTE v1 harness=codex kind={kind} ambiguity={ambiguity} blast={blast} "
        f"check={check} score={score} -> model={model} effort={effort}"
    )
    if effort != requested:
        why = "top-tier cap is high" if "astra" in model else "unsupported routine effort"
        line += f" (adjusted from {requested}: {why})"
    return model, effort, line


def read_quota():
    """Return {provider: {scope: row}} from quota-axi, or raise ValueError."""
    binary, env = quota_command()
    if not binary:
        raise ValueError("quota-axi was not found on PATH")
    try:
        done = subprocess.run(
            [binary, "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        providers = json.loads(done.stdout)["providers"] if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        providers = None
    if not isinstance(providers, list):
        raise ValueError("quota-axi gave no usable quota data")
    rows = {}
    for item in providers:
        if (item.get("state") or {}).get("stale"):
            continue
        available = (item.get("quotaSemantics") or {}).get("effectiveAvailability") or []
        rows[item.get("provider")] = {row.get("scope"): row for row in available}
    return rows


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
    except OSError:
        pass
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


def pick(kind, ambiguity=None, blast=None, check=None, difficulty=None, cfg=None, quota=None):
    """Rank eligible plans for a task by difficulty tier and live quota priority."""
    cfg = cfg or load()
    plans = cfg.get("providers")
    if not plans:
        raise ValueError(NO_PLANS)
    tier = difficulty_for(kind, ambiguity, blast, check, difficulty, cfg)
    quota = read_quota() if quota is None else quota
    ranked, skipped = [], []
    for provider, profile in plan_profiles(kind, tier, cfg).items():
        model, floor_spec = profile["model"], profile.get("floor") or {}
        row = (
            quota.get(profile.get("quota_provider", provider), {}).get(
                profile.get("quota_scope") or floor_spec.get("scope") or "all_models"
            )
            or {}
        )
        percent = row.get("effectivePercentRemaining")
        priority = (row.get("selection") or {}).get("spendPriority")
        runway = row.get("runway") or {}
        floor = floor_spec.get("min_percent")
        reason = None
        if percent is None:
            reason = "quota unavailable or stale"
        elif floor is not None and percent < floor:
            reason = f"{percent}% left, needs {floor}%"
        elif percent == 0 or runway.get("status") == "exhausted_now":
            reason = "quota spent"
        elif (
            runway.get("status") == "projected_exhaustion"
            and (runway.get("usableRunwaySeconds") or 0) < plans["min_runway_seconds"]
        ):
            reason = "quota runs out before the work would finish"
        if reason:
            skipped.append((provider, model, reason))
        else:
            ranked.append((provider, model, percent, priority, effort_of(provider, profile, tier, cfg)))
    ranked.sort(key=lambda item: (item[3] is None, -(item[3] or 0)))
    limit = claude_limit(cfg)
    if kind == "writing" and not limit:
        ranked.sort(key=lambda item: item[0] != "claude")
    elif limit and "normal_quota_kinds" in limit and kind not in limit["normal_quota_kinds"]:
        ranked.sort(key=lambda item: item[0] == "claude")
    return tier, ranked, skipped


def print_pick(kind, ambiguity, blast, check, difficulty=None):
    cfg = load()
    tier, ranked, skipped = pick(kind, ambiguity, blast, check, difficulty, cfg=cfg)
    plans = cfg["providers"]
    print(f"tier={tier}")
    for number, (provider, model, percent, priority, effort) in enumerate(ranked, 1):
        left = "unknown" if percent is None else f"{percent}%"
        cap = plans.get("max_live", {}).get(provider)
        limit = f"; at most {cap} live" if cap else ""
        via = plans.get("launch", {}).get(provider, provider)
        print(
            f"{number} {provider} {model} effort={effort} left={left} "
            f"priority={'unknown' if priority is None else priority} via {via}{limit}"
        )
    for provider, model, reason in skipped:
        print(f"skip {provider} {model}: {reason}")
    print("Several tasks at once: give one to each plan down this list before giving any plan a second.")


def route_line(kind, ambiguity, blast, check, approved_fable, model, effort, difficulty=None):
    if difficulty:
        return f"ROUTE v1 kind={kind} difficulty={difficulty} -> model={model} effort={effort}"
    appr = " approved=fable" if approved_fable else ""
    return f"ROUTE v1 kind={kind} ambiguity={ambiguity} blast={blast} check={check}{appr} -> model={model} effort={effort}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic model+effort for a subagent dispatch")
    ap.add_argument("--harness", choices=("claude", "codex"), default="claude")
    ap.add_argument("--kind")
    ap.add_argument("--ambiguity", help="low|medium|high: how open the task is")
    ap.add_argument("--blast", help="low|medium|high: cost of an undetected error")
    ap.add_argument("--check", help="direct|partial|none: how directly completion can be verified")
    ap.add_argument("--approved-fable", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument(
        "--difficulty",
        choices=("easy", "medium", "hard", "top"),
        help="names the difficulty instead of the three flags above",
    )
    ap.add_argument("--pick", action="store_true", help="rank eligible plans for this task by tier, then quota")
    ap.add_argument("--check-rules", action="store_true", help="exit 2 when dispatch rules are broken")
    ap.add_argument("--repair-rules", action="store_true", help="restore the last valid rules if they are broken")
    args = ap.parse_args(argv)
    if args.check_rules or args.repair_rules:
        cfg = load()
        if not cfg.get("providers"):
            print("this install does not use multi-plan dispatch rules")
            return 0
        try:
            if args.repair_rules:
                print(repair_rules(cfg))
            else:
                parse_rules(rules_path(), cfg)
                print("dispatch rules are valid")
        except (OSError, ValueError) as exc:
            print(f"agent-route: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.approved_fable and args.harness == "codex":
        ap.error("--approved-fable applies only to Claude")
    if args.list:
        field = "model" if args.harness == "claude" else "codex_model"
        for kind, entry in load()["kinds"].items():
            if entry[field]:
                print(f"{kind:13} {entry[field]:7} {entry['when']}")
        return 0
    if args.difficulty and any((args.ambiguity, args.blast, args.check)):
        ap.error("give --difficulty, or --ambiguity, --blast and --check, not both")
    for flag in ("kind",) if args.difficulty else ("kind", "ambiguity", "blast", "check"):
        if getattr(args, flag) is None:
            ap.error(f"--{flag} is required")
    try:
        if args.pick:
            print_pick(args.kind, args.ambiguity, args.blast, args.check, args.difficulty)
            return 0
        if args.harness == "codex":
            print(codex_route(args.kind, args.ambiguity, args.blast, args.check, args.difficulty)[2])
            return 0
        cfg = load()
        moved = moved_route(args.kind, args.ambiguity, args.blast, args.check, args.difficulty, cfg)
        if moved:
            row, model, effort, line = moved
            print(line)
            print(f"model={model} effort={effort} via {cfg['providers']['launch'][row]}")
            return 0
        model, effort, score = resolve(
            args.kind,
            args.ambiguity,
            args.blast,
            args.check,
            args.approved_fable,
            cfg=cfg,
            difficulty=args.difficulty,
        )
    except (OSError, KeyError, ValueError) as exc:
        print(f"agent-route: {exc}", file=sys.stderr)
        return 2
    print(route_line(args.kind, args.ambiguity, args.blast, args.check, args.approved_fable, model, effort, args.difficulty))
    print(
        f"model={model} effort={effort} "
        + (f"difficulty={args.difficulty}" if args.difficulty else f"score={score}")
    )
    cf = load().get("codex_first") or {}
    if args.kind in cf.get("kinds", []) and args.ambiguity not in cf.get("exempt_ambiguity", []):
        print(
            "MULTI-PLAN: run the same flags with --pick. A Claude Agent takes this kind only when Claude ranks first "
            f"or the prompt has a '{cf.get('override_marker', 'CLAUDE-BECAUSE:')} <reason>' line.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
