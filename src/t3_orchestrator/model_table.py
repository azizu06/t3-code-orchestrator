"""Live table of the models each plan can run: line, version, price, efforts and cited scores."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import time

from t3_orchestrator.config import JS_DIR, REPO_ROOT, config_dir, local_bin_dir, state_dir
from t3_orchestrator.provider_cli import provider_cli
from t3_orchestrator.route_worker import save, subscription_env

EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
TIERS = ("easy", "medium", "hard", "top")
VENDORS = {"swe": "cognition", "adaptive": "cognition", "fusion": "cognition"}
SPEED = re.compile(r"-(?:fast|priority|lightning)$")
ROW = re.compile(r"^  (\S+)\s{2,}.*\[(.*)\]\s*$")
FAMILY = re.compile(r"^(\S.*) \(([a-z0-9.-]+)\)$")
MAX_AGE = 86400


def load_config() -> dict:
    """Return planner settings, with ~/.config values replacing the shipped defaults key by key."""
    base = json.loads((REPO_ROOT / "data/planner.json").read_text(encoding="utf-8"))
    path = config_dir() / "planner.json"
    if path.is_file():
        for key, value in json.loads(path.read_text(encoding="utf-8")).items():
            base[key] = {**base[key], **value} if isinstance(base.get(key), dict) else value
    return base


def slug(model_id: str) -> str:
    """Return the family slug for any provider's spelling of a model id."""
    name = SPEED.sub("", model_id.lower())
    name = re.sub(r"-(?:none|minimal|low|medium|high|xhigh|max)(?:-thinking)?$", "", name)
    name = re.sub(r"(?<=\d)-(?=\d{1,2}(?:-|$))", ".", name)
    return re.sub(r"^muse-wonder.*", "muse-wonder", name)


def line_version(family: str) -> tuple[str, tuple]:
    """Split a slug into its product line and a sortable version."""
    found = re.search(r"-?[kv]?(\d+(?:\.\d+)?)", family)
    if not found:
        return family, (0.0, 0)
    tail = re.search(r"-(\d{4})$", family)
    line = re.sub(r"-\d{4}$", "", family[: found.start()] + family[found.end() :])
    return line.strip("-"), (float(found[1]), int(tail[1]) if tail else 0)


def vendor_of(line: str) -> str:
    head = line.split("-")[0]
    return VENDORS.get(head, head)


def parse_devin(text: str) -> dict:
    """Parse `devin models`: price, context and effort ids per family. Paid speed variants are skipped."""
    families, current = {}, None
    for raw in text.splitlines():
        head = FAMILY.match(raw)
        if head:
            current = families.setdefault(head[2], {"ids": {}, "usd": None, "context": None})
            continue
        row = ROW.match(raw)
        if not row or current is None or SPEED.search(row[1]) or "-fast-" in row[1]:
            continue
        effort = re.search(r"-(none|minimal|low|medium|high|xhigh|max)$", row[1])
        current["ids"][effort[1] if effort else "default"] = row[1]
        prices = [float(p) for p in re.findall(r"\$([\d.]+) / 1M", row[2])]
        current["usd"] = [0.0, 0.0, 0.0] if "Free" in row[2] else (prices or current["usd"])
        context = re.search(r"([\d.]+[KM]) context", row[2])
        current["context"] = context[1] if context else current["context"]
    return {name: family for name, family in families.items() if family["ids"]}


def parse_capabilities(payload: dict, plans: dict) -> dict:
    """Return {plan: {family: {id, efforts}}} from T3's orchestrator_capabilities."""
    by_provider = {plan["provider"]: name for name, plan in plans.items() if plan.get("provider")}
    found: dict[str, dict] = {}
    for provider in payload.get("providers") or []:
        plan = by_provider.get(provider.get("providerInstanceId"))
        if not plan or not provider.get("canRunChildTask"):
            continue
        for model in provider.get("models") or []:
            if SPEED.search(model["id"]) or model["id"].startswith("fusion-"):
                continue
            values = next(
                (o["values"] for o in model.get("options") or [] if o["id"] == plans[plan]["effort_option"]), []
            )
            entry = {"id": model["id"], "efforts": [e for e in EFFORTS if e in values]}
            found.setdefault(plan, {}).setdefault(slug(model["id"]), entry)
    return found


def t3_capabilities(search: str | None = None) -> dict:
    command = ["node", str(JS_DIR / "t3-mcp.mjs"), "capabilities"] + (["--search", search] if search else [])
    done = subprocess.run(command, capture_output=True, text=True, timeout=45)
    payload = json.loads(done.stdout)
    if done.returncode or not payload.get("ok"):
        raise ValueError("T3 returned no model catalog")
    return payload


def devin_models() -> str:
    binary = provider_cli("devin", local_bin_dir())
    if not binary:
        return ""
    done = subprocess.run([binary, "models"], env=subscription_env(), capture_output=True, text=True, timeout=45)
    return done.stdout if done.returncode == 0 else ""


def evidence() -> dict:
    override = config_dir() / "model-evidence.json"
    path = override if override.is_file() else REPO_ROOT / "data/model-evidence.json"
    return json.loads(path.read_text(encoding="utf-8"))


def tier_for(scores: dict, floors: dict) -> str | None:
    """Return the hardest tier for which any cited score meets its floor."""
    best = None
    for tier in TIERS:
        if any(scores.get(source, {}).get("score", -1) >= floor for source, floor in floors[tier].items()):
            best = tier
    return best


def build(config: dict, capabilities: list[dict], devin_text: str) -> dict:
    prices, proof = parse_devin(devin_text), evidence()
    plans: dict[str, dict] = {}
    for payload in capabilities:
        for plan, models in parse_capabilities(payload, config["plans"]).items():
            for family, entry in models.items():
                plans.setdefault(plan, {}).setdefault(family, entry)
    for plan, settings in config["plans"].items():
        for model in settings.get("models", []):
            plans.setdefault(plan, {})[slug(model)] = {"id": model, "efforts": settings.get("efforts", [])}
    rows = []
    for plan, models in plans.items():
        allowed = config["plans"][plan]["vendors"]
        for family, entry in models.items():
            line, version = line_version(family)
            vendor = vendor_of(line)
            if "*" not in allowed and vendor not in allowed:
                continue
            price = prices.get(family, {})
            scores = proof["models"].get(family, {})
            usd = price.get("usd")
            rows.append(
                {
                    "plan": plan,
                    "model": family,
                    "id": entry["id"],
                    "cli_ids": price.get("ids", {}) if plan == "devin" else {},
                    "line": line,
                    "version": list(version),
                    "vendor": vendor,
                    "efforts": entry["efforts"],
                    "usd": usd,
                    "relative_cost": None if not usd else round(usd[-1] / 10, 3),
                    "context": price.get("context"),
                    "scores": scores,
                    "tier": tier_for(scores, config["tier_floor"]),
                }
            )
    newest: dict = {}
    for row in rows:
        key = (row["plan"], row["line"])
        newest[key] = max(newest.get(key, [0, 0]), row["version"])
    for row in rows:
        row["latest"] = row["version"] == newest[(row["plan"], row["line"])]
    rows.sort(key=lambda r: (r["plan"], -TIERS.index(r["tier"]) if r["tier"] else 1, r["model"]))
    return {
        "refreshed_at": time.time(),
        "catalog_ids": sum(len(f["ids"]) for f in prices.values()),
        "price_source": "`devin models`, USD list price per 1M tokens; relative cost 1.0 = GPT-6.2 Sol output",
        "score_sources": proof["sources"],
        "scores_read_on": proof["read_on"],
        "models": rows,
    }


def table_path() -> Path:
    return state_dir() / "model-table.json"


def table(config: dict, refresh: bool = False) -> dict:
    """Return the saved table, refreshing it daily. A failed refresh keeps the last good one."""
    path = table_path()
    saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    if saved and not refresh and time.time() - saved["refreshed_at"] < MAX_AGE:
        return saved
    try:
        text = devin_models()
        lines = sorted({line_version(name)[0].split("-")[0] for name in parse_devin(text)} - {"fusion"})
        fresh = build(config, [t3_capabilities()] + [t3_capabilities(line) for line in lines] + [
            t3_capabilities(line) for line in ("claude-sonnet", "claude-haiku", "gpt-6-2", "gpt-6-1", "gemini-helium")
        ], text)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        if saved:
            return saved
        raise ValueError("no model catalog is available and none was saved") from None
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    save(path, fresh)
    os.chmod(path, 0o600)
    return fresh


def find(models: list[dict], plan: str, model: str) -> dict | None:
    """Resolve a plan and any spelling of a model name to one table row."""
    name = slug(model)
    return next((r for r in models if r["plan"] == plan and name in (r["model"], slug(r["id"]))), None)
