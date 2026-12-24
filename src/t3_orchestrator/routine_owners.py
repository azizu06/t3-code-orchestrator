"""Read-only ownership check across recurring job schedulers.

Checks configured scheduler homes (launchd, Codex desktop app automations,
Claude desktop app scheduled tasks, T3 Code scheduled tasks, and recorded cloud
snapshots).

Exit codes:
  0  Every mapped job has at most one enabled owner, every active AI routine has
     exactly one, every configured home was readable, and no unmapped job was found.
  1  A job has two or more enabled owners, has overlapping T3 fixed-time slots,
     or an AI routine marked "one owner" has none.
  2  A configured home could not be read (including a cloud check older than
     cloud_max_age_days) or an unmapped job was found.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import subprocess
import sys

from t3_orchestrator.config import config_dir

T3_PROMPT_RE = re.compile(r"\bcodex-routine-t3\s+([A-Za-z0-9][A-Za-z0-9._-]*)")
TOML_KV_RE = re.compile(r'^\s*([A-Za-z0-9_]+)\s*=\s*"([^"]*)"\s*$')
DISABLED_RE = re.compile(r'^\s*"([^"]+)"\s*=>\s*(disabled|enabled)\s*$')
ALL_HOMES = ("launchd", "codex-app", "claude-app", "t3", "cloud")


def as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value if v]
    return [str(value)]


def parse_iso_utc(text):
    if not text or not isinstance(text, str):
        raise ValueError("missing timestamp")
    normalized = text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_now():
    override = os.environ.get("ROUTINE_OWNERS_NOW")
    if override:
        return parse_iso_utc(override)
    return datetime.now(timezone.utc)


def get_home():
    override = os.environ.get("ROUTINE_OWNERS_HOME") or os.environ.get("HOME")
    return Path(override).expanduser() if override else Path.home()


def load_config(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, "cannot read routine-owners config (%s): %s" % (path, exc)
    if not isinstance(data, dict) or not isinstance(data.get("routines"), dict):
        return None, "invalid routine-owners config (%s): missing routines object" % path
    return data, None


def read_launchd(home: Path, ignore_prefixes, owned_prefixes):
    """Return (items, error). items maps label -> {'enabled': bool}."""
    launchctl = os.environ.get("LAUNCHCTL_BIN", "launchctl")
    uid = os.environ.get("ROUTINE_OWNERS_UID") or str(os.getuid())
    try:
        list_proc = subprocess.run([launchctl, "list"], capture_output=True, text=True, timeout=15)
        if list_proc.returncode != 0:
            return {}, "launchd: launchctl list failed (exit %d)" % list_proc.returncode
        dis_proc = subprocess.run(
            [launchctl, "print-disabled", "gui/%s" % uid],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if dis_proc.returncode != 0:
            return {}, "launchd: launchctl print-disabled failed (exit %d)" % dis_proc.returncode
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, "launchd: cannot query launchctl: %s" % exc

    loaded = set()
    for line in list_proc.stdout.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) >= 3 and parts[2].strip():
            loaded.add(parts[2].strip())

    disabled = {}
    for line in dis_proc.stdout.splitlines():
        match = DISABLED_RE.match(line)
        if match:
            disabled[match.group(1)] = match.group(2) == "disabled"

    la_dir = home / "Library/LaunchAgents"
    if not la_dir.is_dir():
        return {}, "launchd: LaunchAgents directory missing (%s)" % la_dir

    def ignored(label):
        return any(label.startswith(prefix) for prefix in ignore_prefixes)

    items = {}
    for entry in sorted(la_dir.iterdir()):
        if not entry.is_file() or not entry.name.endswith(".plist"):
            continue
        try:
            plist = plistlib.loads(entry.read_bytes())
        except Exception as exc:
            return {}, "launchd: unreadable plist %s: %s" % (entry.name, exc)
        label = str(plist.get("Label") or "").strip()
        if not label or ignored(label):
            continue
        items[label] = {"enabled": (label in loaded) and (not disabled.get(label, False))}

    for label in sorted(loaded):
        if label in items or ignored(label):
            continue
        if any(label.startswith(prefix) for prefix in owned_prefixes):
            items[label] = {"enabled": not disabled.get(label, False)}

    return items, None


def read_codex_app(home: Path):
    base = home / ".codex/automations"
    if not base.is_dir():
        return {}, "codex-app: automations directory missing (%s)" % base

    items = {}
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        toml_path = entry / "automation.toml"
        if not toml_path.is_file():
            continue
        try:
            text = toml_path.read_text(encoding="utf-8")
        except OSError as exc:
            return {}, "codex-app: cannot read %s: %s" % (toml_path, exc)
        fields = {}
        for line in text.splitlines():
            match = TOML_KV_RE.match(line)
            if match:
                key, val = match.group(1), match.group(2)
                if key in ("id", "name", "status") and key not in fields:
                    fields[key] = val
        status = fields.get("status")
        if status is None:
            return {}, "codex-app: missing status in %s" % toml_path
        items[entry.name] = {
            "enabled": status.strip().upper() == "ACTIVE",
            "id": fields.get("id", entry.name),
            "name": fields.get("name", entry.name),
        }
    return items, None


def read_claude_app(home: Path):
    app_support = home / "Library/Application Support/Claude"
    roots = [
        app_support / "scheduled-task-grants",
        app_support / "local-agent-mode-sessions",
    ]
    files = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(root.glob("*/*/scheduled-tasks.json")))
    if not files:
        return {}, "claude-app: no scheduled-tasks.json found under %s" % app_support

    items = {}
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {}, "claude-app: unreadable %s: %s" % (path, exc)
        tasks = data.get("scheduledTasks")
        if not isinstance(tasks, list):
            return {}, "claude-app: invalid scheduledTasks in %s" % path
        for task in tasks:
            if not isinstance(task, dict) or not task.get("id"):
                continue
            tid = str(task["id"])
            enabled = bool(task.get("enabled") is True)
            if tid in items:
                items[tid]["enabled"] = items[tid]["enabled"] or enabled
            else:
                items[tid] = {"enabled": enabled}
    return items, None


def t3_slots(raw):
    """Comparable occurrences for fixed local schedules and one-time instants."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid schedule")
    if data.get("type") == "fixed_time":
        clock = str(data.get("timeOfDay")).strip()
        days = data.get("weekdays", list(range(7)))
        if (
            not re.fullmatch(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", clock)
            or not isinstance(days, list)
            or any(type(day) is not int or not 0 <= day <= 6 for day in days)
        ):
            raise ValueError("invalid fixed schedule")
        return {("weekly", day, clock.zfill(5)) for day in (days or range(7))}
    if data.get("type") == "once":
        instant = datetime.fromisoformat(str(data.get("runAt")).replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError("missing time zone")
        return {("once", instant.astimezone(timezone.utc))}
    if data.get("type") in ("interval", "webhook"):
        return set()
    raise ValueError("unsupported schedule")


def read_t3(home: Path):
    """Read T3 scheduled tasks without touching secrets or launching work."""
    t3_home = Path(os.environ.get("T3CODE_HOME") or (home / ".t3")).expanduser()
    db_path = t3_home / "userdata/statev2.sqlite"
    if not db_path.is_file():
        return [], "t3: state database missing (%s)" % db_path
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        try:
            rows = con.execute(
                "SELECT task_id, title, prompt, enabled, schedule_json FROM scheduled_tasks"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return [], "t3: cannot query scheduled_tasks in %s: %s" % (db_path, exc)

    tasks = []
    for task_id, title, prompt, enabled, schedule in rows:
        try:
            slots = t3_slots(schedule) if enabled else set()
        except (TypeError, ValueError, OverflowError):
            return [], "t3: unreadable enabled task schedule"
        tasks.append(
            {
                "slots": slots,
                "task_id": str(task_id or ""),
                "title": str(title or ""),
                "prompt": str(prompt or ""),
                "enabled": bool(enabled),
            }
        )
    return tasks, None


def read_cloud(config, now):
    max_days = float(config.get("cloud_max_age_days", 14))
    entries = config.get("cloud")
    if not isinstance(entries, list):
        return (
            {},
            {"checked_at": None, "age_days": None, "max_age_days": max_days, "ok": False},
            "cloud: missing cloud list in config",
        )

    if not entries:
        return {}, {"checked_at": None, "age_days": None, "max_age_days": max_days, "ok": True}, None

    items = {}
    oldest_dt = None
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("name"):
            return (
                {},
                {"checked_at": None, "age_days": None, "max_age_days": max_days, "ok": False},
                "cloud: malformed cloud entry in config",
            )
        try:
            checked_dt = parse_iso_utc(entry.get("checked_at"))
        except ValueError:
            return (
                {},
                {"checked_at": None, "age_days": None, "max_age_days": max_days, "ok": False},
                "cloud: invalid checked_at for %s" % entry["name"],
            )
        if oldest_dt is None or checked_dt < oldest_dt:
            oldest_dt = checked_dt
        items[str(entry["name"])] = {
            "enabled": bool(entry.get("enabled") is True),
            "routine_id": entry.get("routine_id"),
        }

    age_days = max(0.0, (now - oldest_dt).total_seconds() / 86400.0)
    checked_iso = oldest_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "checked_at": checked_iso,
        "age_days": round(age_days, 2),
        "max_age_days": max_days,
        "ok": age_days <= max_days,
    }
    if age_days > max_days:
        return (
            items,
            meta,
            "cloud: check is %.1f days old (max %.0f days; last checked %s)"
            % (age_days, max_days, checked_iso),
        )
    return items, meta, None


def evaluate(config, home: Path, now):
    routines = config["routines"]
    ignore_prefixes = tuple(config.get("launchd_ignore_prefixes") or ())
    owned_prefixes = tuple(config.get("launchd_owned_prefixes") or ())
    active_homes = tuple(config.get("homes") or ALL_HOMES)

    home_errors = {}
    launchd_items, codex_items, claude_items, t3_tasks, cloud_items = {}, {}, {}, [], {}
    cloud_meta = {"checked_at": None, "age_days": None, "max_age_days": float(config.get("cloud_max_age_days", 14)), "ok": True}

    if "launchd" in active_homes:
        launchd_items, err = read_launchd(home, ignore_prefixes, owned_prefixes)
        if err:
            home_errors["launchd"] = err
    if "codex-app" in active_homes:
        codex_items, err = read_codex_app(home)
        if err:
            home_errors["codex-app"] = err
    if "claude-app" in active_homes:
        claude_items, err = read_claude_app(home)
        if err:
            home_errors["claude-app"] = err
    if "t3" in active_homes:
        t3_tasks, err = read_t3(home)
        if err:
            home_errors["t3"] = err
    if "cloud" in active_homes:
        cloud_items, cloud_meta, err = read_cloud(config, now)
        if err:
            home_errors["cloud"] = err

    launchd_map, codex_map, claude_map, cloud_map = {}, {}, {}, {}
    t3_matchers = []

    for rid, spec in routines.items():
        for lbl in as_list(spec.get("launchd")):
            launchd_map[lbl] = rid
        for folder in as_list(spec.get("codex_app")):
            codex_map[folder] = rid
        for cname in as_list(spec.get("claude_app")):
            claude_map[cname] = rid
        for clname in as_list(spec.get("cloud")):
            cloud_map[clname] = rid
        for t3m in as_list(spec.get("t3")):
            t3_matchers.append((rid, t3m))

    owners_by_rid = {rid: [] for rid in routines}
    t3_enabled_rids = set()
    occupied = {}
    overlaps = set()
    unmapped = []

    launchd_enabled_by_rid = {rid: [] for rid in routines}
    for label, info in launchd_items.items():
        rid = launchd_map.get(label)
        if rid is None:
            unmapped.append({"home": "launchd", "id": label, "enabled": info["enabled"]})
        elif info["enabled"]:
            launchd_enabled_by_rid[rid].append(label)
    for rid, labels in launchd_enabled_by_rid.items():
        if len(labels) == 1:
            owners_by_rid[rid].append("launchd")
        elif len(labels) > 1:
            for lbl in labels:
                owners_by_rid[rid].append("launchd:%s" % lbl)

    for folder, info in codex_items.items():
        rid = codex_map.get(folder) or codex_map.get(info.get("id"))
        if rid is None:
            unmapped.append(
                {"home": "codex-app", "id": "%s (%s)" % (folder, info.get("name", "")), "enabled": info["enabled"]}
            )
        elif info["enabled"]:
            owners_by_rid[rid].append("codex-app")

    for tid, info in claude_items.items():
        rid = claude_map.get(tid)
        if rid is None:
            unmapped.append({"home": "claude-app", "id": tid, "enabled": info["enabled"]})
        elif info["enabled"]:
            owners_by_rid[rid].append("claude-app")

    for task in t3_tasks:
        rid = None
        prompt_match = T3_PROMPT_RE.search(task["prompt"])
        if prompt_match:
            candidate = prompt_match.group(1)
            if candidate in routines:
                rid = candidate
            else:
                unmapped.append(
                    {"home": "t3", "id": "%s (%s)" % (candidate, task["title"]), "enabled": task["enabled"]}
                )
                continue
        if rid is None:
            for cand_rid, matcher in t3_matchers:
                if (
                    task["title"] == matcher
                    or task["title"].startswith(matcher)
                    or task["task_id"].startswith(matcher)
                ):
                    rid = cand_rid
                    break
        if rid is None:
            unmapped.append({"home": "t3", "id": task["title"] or task["task_id"], "enabled": task["enabled"]})
        elif task["enabled"]:
            t3_enabled_rids.add(rid)
            prior = occupied.setdefault(rid, set())
            if prior.intersection(task["slots"]):
                overlaps.add(rid)
            prior.update(task["slots"])
    for rid in sorted(t3_enabled_rids):
        owners_by_rid[rid].append("t3")

    for cname, info in cloud_items.items():
        rid = info.get("routine_id") if info.get("routine_id") in routines else cloud_map.get(cname)
        if rid is None:
            unmapped.append({"home": "cloud", "id": cname, "enabled": info["enabled"]})
        elif info["enabled"]:
            owners_by_rid[rid].append("cloud")

    problems = []
    has_ownership_error = False
    has_read_or_unmapped_error = bool(home_errors) or bool(unmapped)

    for home_name, err_msg in sorted(home_errors.items()):
        problems.append("home unreadable (%s): %s" % (home_name, err_msg))

    def routine_homes(spec):
        homes = set()
        if as_list(spec.get("launchd")):
            homes.add("launchd")
        if as_list(spec.get("codex_app")):
            homes.add("codex-app")
        if as_list(spec.get("claude_app")):
            homes.add("claude-app")
        if as_list(spec.get("t3")):
            homes.add("t3")
        if as_list(spec.get("cloud")):
            homes.add("cloud")
        return homes

    results = []
    for rid, spec in routines.items():
        owners = owners_by_rid[rid]
        ai = bool(spec.get("ai") is True)
        expect = str(spec.get("expect") or "one owner")
        mapped_homes = routine_homes(spec)
        blocked_by_read = bool(mapped_homes & set(home_errors.keys()))

        if rid in overlaps:
            has_ownership_error = True
            problems.append("%s has overlapping enabled T3 start times" % rid)
        if len(owners) >= 2:
            verdict = "DUPLICATE"
            has_ownership_error = True
            problems.append("%s has %d enabled owners: %s" % (rid, len(owners), ", ".join(owners)))
        elif rid in overlaps:
            verdict = "OVERLAPPING_SLOTS"
        elif ai and expect == "one owner" and len(owners) == 0:
            if blocked_by_read:
                verdict = "UNREADABLE"
            else:
                verdict = "MISSING_OWNER"
                has_ownership_error = True
                problems.append("%s is an AI routine marked 'one owner' but has no enabled owner" % rid)
        elif len(owners) == 0:
            verdict = "ok (off)" if expect == "off" else "ok"
        else:
            verdict = "ok"

        results.append({"routine_id": rid, "owners": owners, "verdict": verdict, "ai": ai, "expect": expect})

    for item in unmapped:
        state = "enabled" if item["enabled"] else "disabled"
        problems.append("unmapped job in %s (%s): %s" % (item["home"], state, item["id"]))

    if has_ownership_error:
        exit_code = 1
    elif has_read_or_unmapped_error:
        exit_code = 2
    else:
        exit_code = 0

    homes_status = {
        h: ("error: %s" % home_errors[h] if h in home_errors else "ok") for h in active_homes
    }

    return {
        "exit_code": exit_code,
        "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cloud_check": cloud_meta,
        "homes": homes_status,
        "routines": results,
        "unmapped": unmapped,
        "problems": problems,
    }


def format_plain(report):
    lines = []
    cc = report["cloud_check"]
    if cc.get("checked_at") is not None:
        lines.append(
            "Cloud check age: %.1fd (checked %s, limit %.0fd)"
            % (cc["age_days"], cc["checked_at"], cc["max_age_days"])
        )
    else:
        lines.append("Cloud check age: unavailable")

    rows = []
    for item in report["routines"]:
        owners_str = ", ".join(item["owners"]) if item["owners"] else "none"
        rows.append((item["routine_id"], owners_str, item["verdict"]))
    for item in report["unmapped"]:
        owners_str = item["home"] if item["enabled"] else "%s (disabled)" % item["home"]
        rows.append(("%s:%s" % (item["home"], item["id"]), owners_str, "UNMAPPED"))

    headers = ("ROUTINE", "OWNERS ENABLED", "VERDICT")
    widths = [max(len(headers[i]), max((len(r[i]) for r in rows), default=0)) for i in range(3)]
    fmt = "%%-%ds  %%-%ds  %%s" % (widths[0], widths[1])
    lines.append(fmt % headers)
    lines.append(fmt % ("-" * widths[0], "-" * widths[1], "-" * widths[2]))
    for row in rows:
        lines.append(fmt % row)

    for problem in report["problems"]:
        lines.append("PROBLEM: %s" % problem)
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", dest="as_json", help="print JSON output")
    parser.add_argument("--config", type=Path, default=None, help="path to routine-owners.json")
    args = parser.parse_args(argv)

    home = get_home()
    config_path = args.config
    if config_path is None:
        env_cfg = os.environ.get("ROUTINE_OWNERS_CONFIG")
        config_path = Path(env_cfg).expanduser() if env_cfg else (config_dir() / "routine-owners.json")

    now = get_now()
    config, err = load_config(config_path)
    if err:
        report = {
            "exit_code": 2,
            "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cloud_check": {"checked_at": None, "age_days": None, "max_age_days": 14, "ok": False},
            "homes": {},
            "routines": [],
            "unmapped": [],
            "problems": [err],
        }
    else:
        report = evaluate(config, home, now)

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_plain(report))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
