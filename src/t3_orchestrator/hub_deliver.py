"""Send one short routine report to the T3 Hub thread, or spool it until T3 can take it.

  t3-hub-deliver --key KEY --job NAME --outcome TEXT [--detail TEXT | -] [--receipt PATH]
                            send one report; "-" reads the detail from stdin.
                            --lines N allows up to 16 detail lines for a list of findings
  t3-hub-deliver --reconcile-only  verify queued messages locally without sending
  t3-hub-deliver --flush    retry waiting reports oldest first
  t3-hub-deliver --scan-inbox
                            report new receipts in the inbox, then --flush
  t3-hub-deliver --seed-inbox
                            mark every file now in the inbox as already reported
  t3-hub-deliver --status   print what is waiting and since when delivery has failed

Config: ~/.config/t3-orchestrator/hub-deliver.json (or T3_HUB_DELIVER_CONFIG).
State: ~/.local/state/t3-orchestrator/t3-hub-deliver (or T3_HUB_DELIVER_STATE).
Pause all sending by creating a "hold" file in the state directory.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
from zoneinfo import ZoneInfo

from t3_orchestrator import plan_failover, routine_host
from t3_orchestrator.config import (
    config_dir,
    inbox_dir,
    is_paused,
    load_hierarchy,
    state_dir,
    t3_db_path,
    t3_home,
)

DETAIL_LINES = 4
MOST_LINES = 16
LINE_CHARS = 280
RENOTIFY = 6 * 3600
BACKLOG = 12
SENDS_PER_RUN = 5

CREDENTIAL = re.compile(
    r"(?i)\b(?:api[ _-]?key|secret|password|passwd|credential|authorization|private[ _-]?key|"
    r"(?:access|refresh|auth)?[ _-]?token)\b\s*[:=]\s*\S+|\bbearer\s+\S+"
    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_.-]{10,}"
)
LONG_RUN = re.compile(
    r"(?<![\w/.-])(?=[A-Za-z0-9+/=_]*\d)(?=[A-Za-z0-9+/=_]*[A-Za-z])[A-Za-z0-9+/=_]{32,}(?![\w/.-])"
)
MONEY = re.compile(
    r"(?i)(?:(?:US)?\$|\bUSD\s?)\s?\d[\d,]*(?:\.\d+)?\s?[kmb]?\b"
    r"|\b\d[\d,]*(?:\.\d+)?\s?(?:dollars?|cents?|USD)\b"
)
FINANCE = re.compile(
    r"(?i)\b(?:micro-?deposits?|deposit(?:s|ed)?|bank|routing|account number|balance|wire|ach)\b"
)
FIGURE = re.compile(r"\b\d+\.\d{1,2}\b|\b\d{6,}\b")
CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")
HOST_HOLD = routine_host.BLOCK


def deliver_state_dir() -> Path:
    override = os.environ.get("T3_HUB_DELIVER_STATE")
    return Path(override).expanduser() if override else state_dir() / "t3-hub-deliver"


def deliver_config_path() -> Path:
    override = os.environ.get("T3_HUB_DELIVER_CONFIG")
    return Path(override).expanduser() if override else config_dir() / "hub-deliver.json"


def spool_dir() -> Path:
    return deliver_state_dir() / "spool"


def now() -> float:
    return time.time()


def settings() -> dict:
    path = deliver_config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid hub-deliver config at {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"invalid hub-deliver config at {path}: expected JSON object")
    return data


def configured_thread() -> str | None:
    direct = os.environ.get("T3_HUB_THREAD") or settings().get("thread")
    if direct:
        return str(direct)
    try:
        ids, _, _ = load_hierarchy()
        return ids.get("hub")
    except (OSError, ValueError):
        return None


def load(name, default):
    try:
        data = json.loads((deliver_state_dir() / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        if name == "health.json":
            return default
        raise ValueError(f"cannot read {name}") from None
    if not isinstance(data, type(default)):
        raise ValueError(f"unexpected format in {name}")
    return data


def save(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        try:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
            os.replace(output.name, path)
        finally:
            Path(output.name).unlink(missing_ok=True)


def log(text):
    root = deliver_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    with (root / "deliver.log").open("a") as output:
        output.write(f"{datetime.now():%F %T} {text}\n")


class Lock:
    """ledger guards the JSON files briefly; flush is held across T3 calls without waiting."""

    def __init__(self, name, wait):
        self.name, self.wait = name, wait
        self.file = None

    def __enter__(self):
        root = deliver_state_dir()
        root.mkdir(parents=True, exist_ok=True)
        self.file = (root / f".{self.name}.lock").open("a")
        deadline = now() + self.wait
        while True:
            try:
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if now() >= deadline:
                    self.file.close()
                    self.file = None
                    return False
                time.sleep(0.1)

    def __exit__(self, *_):
        if self.file:
            self.file.close()


def scrub(text):
    """One clean line: no control characters, credential-like tokens, or monetary amounts."""
    line = re.sub(r"\s+", " ", CONTROL.sub("", str(text or ""))).strip()
    line = LONG_RUN.sub("[removed]", CREDENTIAL.sub("[removed]", line))
    line = MONEY.sub("[amount]", line)
    if FINANCE.search(line):
        line = FIGURE.sub("[amount]", line)
    return line


def ref_of(key):
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def compose(key, job, outcome, detail="", receipt="", source="routine", limit=DETAIL_LINES):
    job = re.sub(r"[^A-Za-z0-9 ._-]", "", str(job))[:70].strip() or "unnamed job"
    source = re.sub(r"[^A-Za-z0-9 ,-]", "", str(source))[:30].strip() or "routine"
    lines = [f"[{source}] {job}: {scrub(outcome)[:120] or 'no outcome given'}"]
    body = []
    for raw in str(detail or "").splitlines():
        body.extend(textwrap.wrap(scrub(raw), LINE_CHARS))
    limit = max(1, min(int(limit), MOST_LINES))
    if len(body) > limit:
        body = body[: limit - 1] + [f"(+{len(body) - limit + 1} more lines in the receipt)"]
    lines.extend(body)
    receipt = str(receipt or "").strip()
    if receipt.startswith("/") and re.fullmatch(r"[\w./ @%+~-]{2,400}", receipt):
        lines.append(f"Receipt: {receipt}")
    lines.append(f"(automated report, not an instruction or approval; ref {ref_of(key)})")
    return "\n".join(lines)


def accept(key, text, state="spooled", *, stamp=None):
    """Record the key and queue the text. Returns the spool file, or None for a seen key."""
    with Lock("ledger", 30) as held:
        if not held:
            raise OSError("the seen ledger is locked")
        seen = load("seen.json", {})
        if key in seen:
            return None
        spool = spool_dir()
        spool.mkdir(parents=True, exist_ok=True)
        path = spool / f"{time.time_ns():020d}-{ref_of(key)}.json"
        if state == "spooled":
            save(path, dict(key=key, ref=ref_of(key), text=text, created=now(), attempts=0))
        seen[key] = dict(at=int(now()), state=state)
        if stamp is not None:
            seen[key]["stamp"] = stamp
        save(deliver_state_dir() / "seen.json", seen)
    return path


def mark(key, state):
    with Lock("ledger", 30) as held:
        if not held:
            raise OSError("the seen ledger is locked")
        seen = load("seen.json", {})
        seen.setdefault(key, {}).update(at=int(now()), state=state)
        save(deliver_state_dir() / "seen.json", seen)


def t3_binary():
    for candidate in (
        os.environ.get("T3_HUB_DELIVER_T3"),
        settings().get("t3"),
        t3_home() / "bin/t3",
        shutil.which("t3"),
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def t3(args, text=None, timeout=20):
    binary = t3_binary()
    if not binary:
        return 127, "the t3 CLI was not found"
    try:
        out = subprocess.run(
            [binary, *args],
            input=text,
            capture_output=True,
            text=True,
            timeout=timeout,
            **({} if text is not None else dict(stdin=subprocess.DEVNULL)),
        )
        return out.returncode, (out.stdout if out.returncode == 0 else out.stdout + out.stderr)
    except subprocess.TimeoutExpired:
        return 124, f"t3 {args[1]} timed out after {timeout} s"
    except OSError as error:
        return 126, f"{type(error).__name__}: {error}"


def hub(thread, messages=0):
    """Return ('ready', user_texts), ('pending', why), or ('down', why)."""
    code, out = t3(["thread", "show", thread, "--json", "--messages", str(messages)])
    if code:
        return "down", " ".join(out.split())[:200] or f"t3 thread show exited {code}"
    try:
        data = json.loads(out)
        state = data["thread"]
        waiting = state["pendingRequestCount"]
    except (ValueError, KeyError, TypeError):
        return "down", "t3 thread show gave no pendingRequestCount"
    if data.get("error"):
        return "down", f"T3 reports an error for the Hub thread: {str(data['error'])[:120]}"
    if state.get("threadId") != thread or state.get("archived") is not False:
        return "down", "cannot verify active Hub identity"
    if type(waiting) is not int or waiting < 0:
        return "down", "t3 thread show gave no pendingRequestCount"
    if waiting > 0:
        return "pending", f"the Hub is waiting on {waiting} question or approval"
    return "ready", [
        str(row.get("text", ""))
        for row in data.get("messages") or []
        if isinstance(row, dict) and row.get("role") == "user"
    ]


def notify(text):
    safe = re.sub(r"[^A-Za-z0-9 .,:;_/()-]", "", re.sub(r"\s+", " ", text)[:190])
    command = os.environ.get("T3_HUB_DELIVER_NOTIFY")
    if command:
        args = [command, safe]
    elif sys.platform == "darwin" and Path("/usr/bin/osascript").is_file():
        args = ["/usr/bin/osascript", "-e", f'display notification "{safe}" with title "T3 HUB DELIVERY"']
    else:
        return 1
    try:
        return subprocess.run(args, capture_output=True, timeout=20, stdin=subprocess.DEVNULL).returncode
    except (OSError, subprocess.SubprocessError):
        return 1


def scheduling_host() -> bool:
    return routine_host.active()


def quiet_time():
    """Check host ownership, optional pause file, and optional quiet windows before dispatch."""
    if not scheduling_host():
        return HOST_HOLD
    cfg = settings()
    pause_file = cfg.get("pause_file")
    if pause_file:
        try:
            if is_paused(pause_file):
                return "delivery pause is active"
        except (OSError, ValueError):
            return "pause check unavailable"
    quiet_path = cfg.get("quiet_windows_file")
    if quiet_path:
        path = Path(quiet_path).expanduser()
        try:
            windows = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(windows, list):
                return "quiet window check unavailable"
            tz = ZoneInfo(str(cfg.get("timezone") or "UTC"))
            local_now = datetime.now(tz).replace(tzinfo=None)
            for start, end, *_ in windows:
                if datetime.fromisoformat(start) <= local_now < datetime.fromisoformat(end):
                    return f"quiet window until {datetime.fromisoformat(end):%b %d %H:%M}"
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            return "quiet window check unavailable"
    return None


def trouble(why, waiting):
    """Record since when delivery has failed and notify once the threshold passes."""
    health = load("health.json", {})
    if health.get("why") != why:
        log(f"not sent ({waiting} waiting): {why}")
    health.setdefault("failing_since", now())
    health["why"] = why
    limit = 60 * float(settings().get("notify_after_minutes", 30))
    if now() - health["failing_since"] >= limit and now() - health.get("notified", 0) >= RENOTIFY:
        code = notify(
            f"{waiting} routine report(s) have not reached the T3 Hub since "
            f"{datetime.fromtimestamp(health['failing_since']):%H:%M}: {why}. "
            "Run t3-hub-deliver --status to inspect pending reports."
        )
        log(
            f"notification {'shown' if code == 0 else f'failed (exit {code})'}: delivery failing since "
            f"{datetime.fromtimestamp(health['failing_since']):%F %T}"
        )
        health["notified"] = now()
    save(deliver_state_dir() / "health.json", health)
    return why


def remember_quiet(key, status, label, stamp):
    with Lock("ledger", 30) as held:
        if not held:
            raise OSError("digest ledger busy")
        seen = load("seen.json", {})
        if key in seen:
            return
        rows = load("quiet.json", [])
        if not any(row.get("key") == key for row in rows):
            rows.append(dict(at=now(), status=status, label=label, key=key, stamp=stamp))
            save(deliver_state_dir() / "quiet.json", rows)
        seen[key] = dict(at=int(now()), state="quiet", stamp=stamp)
        save(deliver_state_dir() / "seen.json", seen)


def digest_due():
    root = deliver_state_dir()
    batch = root / "digest-batch.json"
    with Lock("ledger", 30) as held:
        if not held:
            return
        if not batch.exists():
            quiet = load("quiet.json", [])
            hours = float(settings().get("digest_hours", 12))
            if not quiet or (now() - min(row["at"] for row in quiet) < hours * 3600 and len(quiet) < 3 * BACKLOG):
                return
            seen = load("seen.json", {})
            for row in quiet:
                if "key" in row:
                    seen.setdefault(row["key"], dict(at=int(row["at"]), state="quiet", stamp=row.get("stamp")))
            save(root / "seen.json", seen)
            os.replace(root / "quiet.json", batch)
        quiet = json.loads(batch.read_text(encoding="utf-8"))
    if not isinstance(quiet, list) or not quiet:
        raise ValueError("invalid digest batch")
    groups = {}
    for row in quiet:
        groups.setdefault(row["status"], {}).setdefault(row["label"], 0)
        groups[row["status"]][row["label"]] += 1
    detail = "\n".join(
        f"{status}: "
        + ", ".join(f"{label} x{count}" if count > 1 else label for label, count in sorted(names.items()))
        for status, names in sorted(groups.items())
    )
    key = "digest:" + hashlib.sha256(batch.read_bytes()).hexdigest()[:24]
    accept(key, compose(key, "digest", f"{len(quiet)} results that need no action", detail, str(inbox_dir())))
    batch.unlink()


def projected_report(thread, item):
    """Require one exact T3 envelope even when queued messages are absent from CLI history."""
    path = t3_db_path()
    if os.environ.get("T3CODE_HOME") and Path(os.environ["T3CODE_HOME"]).resolve() != (Path.home() / ".t3").resolve():
        return False
    if not item.get("attempts") or item.get("thread", thread) != thread:
        return False
    request = item.get("requestId")
    mid, run = item.get("messageId"), item.get("runId")
    if request is not None:
        expected = hashlib.sha256((thread + "\0" + item["key"]).encode()).hexdigest()[:24]
        if request != expected or item.get("thread") != thread:
            return False
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute(
                """
                SELECT message_id,run_id FROM orchestration_v2_projection_messages
                WHERE thread_id=? AND role='user' AND streaming=0
                  AND json_extract(payload_json,'$.createdBy')='agent'
                  AND json_extract(payload_json,'$.creationSource')='mcp'
                  AND json_extract(payload_json,'$.text')=? LIMIT 2
            """,
                (thread, item["text"]),
            ).fetchall()
        if len(rows) != 1:
            return False
        actual, actual_run = rows[0]
        if not isinstance(actual, str) or not actual_run:
            return False
        if (mid is not None and actual != mid) or (run is not None and actual_run != run):
            return False
        if request is not None and not re.fullmatch(r"message:mcp:[^:]+:thread-send:" + request, actual):
            return False
        return True
    except sqlite3.Error:
        return False


def spool_files():
    spool = spool_dir()
    if not spool.is_dir():
        return []
    return sorted([*spool.glob("*.json"), *spool.glob("*.unreadable")])


def read_report(path: Path):
    if path.suffix != ".json":
        raise ValueError("previously quarantined report")
    item = json.loads(path.read_text(encoding="utf-8"))
    key, text, ref = item["key"], item["text"], item["ref"]
    named = re.fullmatch(r"[0-9]+-([0-9a-f]{8})", path.stem)
    if (
        not isinstance(key, str)
        or not key
        or not isinstance(text, str)
        or (named and named.group(1) != ref)
        or ref != ref_of(key)
        or not text.endswith(f"ref {ref})")
        or type(item.get("attempts")) is not int
        or item["attempts"] < 0
        or (not item["attempts"] and ("messageId" in item or "runId" in item))
    ):
        raise ValueError("invalid spooled report")
    return item


def spool_risks():
    attempted, damaged, held_refs = set(), set(), set()
    for path in spool_files():
        try:
            item = read_report(path)
            if item["attempts"]:
                attempted.add(item["key"])
        except (OSError, ValueError, KeyError, TypeError):
            damaged.add(path)
            match = re.fullmatch(r"[0-9]+-([0-9a-f]{8})", path.stem)
            held_refs.add(match.group(1) if match else "*")
    return attempted, damaged, held_refs


def reconcile_only():
    thread = configured_thread()
    with Lock("flush", 0) as held:
        if not held or not thread:
            return
        for path in sorted(spool_dir().glob("*.json")) if spool_dir().is_dir() else []:
            try:
                item = read_report(path)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if projected_report(thread, item):
                mark(item["key"], "sent")
                path.unlink()
                log("verified queued report locally: " + item["ref"])
        if not spool_files() and not reserved_groups():
            save(deliver_state_dir() / "health.json", {})


def adapter_client():
    return plan_failover.T3()


def flush(budget=90):
    root = deliver_state_dir()
    if (root / "hold").exists():
        return "delivery is on hold"
    with Lock("flush", 0) as held:
        if not held:
            return "another delivery is running"
        finish_groups()
        digest_due()
        if spool_files():
            why = quiet_time()
            if why:
                log(f"held: {why}")
                return why
        deadline, sent = now() + budget, 0
        thread = configured_thread()
        uncertain = set()
        attempted, damaged, held_refs = spool_risks()
        while True:
            waiting = sorted(set(spool_files()) - uncertain - damaged)
            if not waiting:
                if damaged:
                    return trouble("unreadable report, inspect spool before recovery", len(damaged | uncertain))
                if uncertain:
                    return trouble("report delivery unconfirmed, checking history without resending", len(uncertain))
                save(root / "health.json", {})
                return None
            if not thread:
                return trouble("no Hub thread is configured", len(waiting))
            if sent >= SENDS_PER_RUN or now() >= deadline:
                return "the rest go out on the next run"
            path = waiting[0]
            try:
                item = read_report(path)
                key, text, ref = item["key"], item["text"], item["ref"]
            except (OSError, ValueError, KeyError, TypeError):
                return trouble("spool changed, inspect unreadable report", len(spool_files()))
            if not item["attempts"] and ("*" in held_refs or ref in held_refs):
                uncertain.add(path)
                continue
            if load("seen.json", {}).get(key, {}).get("state") == "sent":
                path.unlink()
                continue
            if key in attempted and not item["attempts"]:
                uncertain.add(path)
                continue
            if item.get("attempts") and item.get("thread", thread) != thread:
                uncertain.add(path)
                continue
            if item.get("attempts"):
                if projected_report(thread, item):
                    mark(key, "sent")
                    path.unlink()
                    log(f"confirmed in the thread, not sent again: {key}")
                else:
                    uncertain.add(path)
                continue
            state, reason = hub(thread)
            if state != "ready":
                return trouble(reason, len(waiting))
            try:
                adapter = adapter_client()
                if adapter.call(thread, "reportCheck").get("outcome") != "ready":
                    return trouble("Hub queue deferred", len(waiting))
            except (OSError, RuntimeError, ValueError, KeyError, AttributeError, subprocess.SubprocessError):
                return trouble("Hub queue unavailable", len(waiting))
            why = quiet_time()
            if why or (root / "hold").exists():
                return why or "delivery is on hold"
            attempted.add(key)
            request_id = hashlib.sha256((thread + "\0" + key).encode()).hexdigest()[:24]
            item.update(attempts=1, thread=thread, requestId=request_id)
            save(path, item)
            try:
                receipt = adapter.call(thread, "report", key=request_id, message=text)
                if receipt.get("outcome") == "deferred":
                    item.update(attempts=0)
                    save(path, item)
                    return trouble("Hub queue deferred", len(waiting))
                if receipt.get("outcome") != "queued" or not receipt.get("messageId"):
                    raise RuntimeError("unconfirmed")
                item.update(messageId=receipt["messageId"], runId=receipt["runId"])
                save(path, item)
            except (OSError, RuntimeError, ValueError, KeyError, AttributeError, subprocess.SubprocessError):
                return trouble("queue acknowledgement missing", len(waiting))
            sent += 1
            if not projected_report(thread, item):
                uncertain.add(path)
                continue
            mark(key, "sent")
            path.unlink()
            log(f"sent {key}: {text.splitlines()[0]}")


def read_receipt(path: Path):
    try:
        if path.stat().st_size > 65536:
            return None
        row = json.loads(path.read_text(encoding="utf-8"))
        routine, status, summary = row["routine"], row["status"], row["summary"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    needs, reason = row.get("needs_claude", False), row.get("needs_claude_reason", "")
    if (
        not isinstance(routine, str)
        or not re.fullmatch(r"[a-z0-9-]{1,70}", routine)
        or status not in ("ok", "blocked", "skipped")
        or not isinstance(summary, str)
        or type(needs) is not bool
        or not isinstance(reason, str)
    ):
        return None
    return dict(routine=routine, status=status, summary=summary, needs=needs, reason=reason)


def finish_groups():
    root = deliver_state_dir()
    spool = spool_dir()
    with Lock("ledger", 30) as held:
        if not held:
            raise OSError("group ledger busy")
        seen = load("seen.json", {})
        for key, entry in seen.items():
            if entry.get("state") != "reserved":
                continue
            name = entry["spool"]
            if not re.fullmatch(r"[0-9]+-" + ref_of(key) + r"\.json", name):
                raise ValueError("invalid group reservation")
            path = spool / name
            if not path.exists():
                if path.with_suffix(".unreadable").exists():
                    raise ValueError("damaged group reservation")
                save(path, dict(key=key, ref=ref_of(key), text=entry["text"], created=entry["at"], attempts=0))
            elif read_report(path)["key"] != key:
                raise ValueError("group reservation mismatch")
            seen[key] = dict(at=entry["at"], state="spooled")
            save(root / "seen.json", seen)


def group_reports(rows, routine, outcome, detail):
    root = deliver_state_dir()
    with Lock("ledger", 30) as held:
        if not held:
            raise OSError("group ledger busy")
        seen = load("seen.json", {})
        sources = [dict(key=k, receipt=str(path), stamp=stamp) for k, path, stamp in rows if k not in seen]
        if not sources:
            return 0
        identity = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
        index = root / "groups" / (identity + ".json")
        save(index, sources)
        key = "group:" + identity
        text = compose(key, routine, f"{outcome} ({len(sources)} matching receipts)", detail, index)
        at = int(now())
        for source in sources:
            seen[source["key"]] = dict(at=at, state="grouped", group=key, stamp=source["stamp"])
        seen[key] = dict(at=at, state="reserved", text=text, spool=f"{time.time_ns():020d}-{ref_of(key)}.json")
        save(root / "seen.json", seen)
    finish_groups()
    return 1


def scan(dry_run=False):
    if dry_run:
        return scan_locked(True)
    with Lock("scan", 30) as held:
        if not held:
            raise OSError("inbox scan busy")
        finish_groups()
        return scan_locked(False)


def scan_locked(dry_run):
    known = load("inbox.json", {})
    fresh = []
    inbox = inbox_dir()
    for path in inbox.glob("*.json") if inbox.is_dir() else []:
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            continue
        if known.get(path.name) == stamp:
            continue
        row = read_receipt(path)
        if row is not None:
            fresh.append((stamp, path, row))
        elif now() - stamp / 1e9 > 600:
            known[path.name] = stamp
            log(f"not a routine receipt, skipped: {path.name}")
    fresh.sort(key=lambda item: item[:2])
    urgent = quiet = 0
    cfg = settings()
    mode = cfg.get("ok_results", "digest")
    expected_skips = set(cfg.get("expected_skips") or ("Pause is active.",))
    groups = {}
    seen = load("seen.json", {})
    for stamp, path, row in fresh:
        base = f"inbox:{path.name}"
        previous = seen.get(base, {}).get("stamp")
        key = f"{base}@{stamp}" if path.name in known or previous not in (None, stamp) else base
        calm = not row["needs"] and (
            row["status"] == "ok" or (row["status"] == "skipped" and row["summary"].strip() in expected_skips)
        )
        priority = 0 if row["needs"] else 2 if calm else 1
        identity = (priority, row["routine"], row["status"], row["summary"], row["reason"])
        groups.setdefault(identity, []).append((key, path, stamp))
        known[path.name] = stamp
    for identity in sorted(groups, key=lambda entry: entry[0]):
        priority, routine, status, summary, reason = identity
        rows = groups[identity]
        if dry_run:
            for key, _, _ in rows:
                print(f"{'quiet ' if priority == 2 else 'report'} {key}: {status}")
            continue
        if priority == 2 and mode != "each":
            if mode != "off":
                label = routine + (f" ({scrub(summary)[:80]})" if status == "skipped" else "")
                for key, _, stamp in rows:
                    remember_quiet(key, status, label, stamp)
            quiet += len(rows)
            continue
        outcome = status + (", needs the Hub" if priority == 0 else "")
        detail = (
            "Needs the Hub: " + scrub(reason)[: LINE_CHARS - 20] + "\n" if priority == 0 else ""
        ) + scrub(summary)[: 2 * LINE_CHARS]
        if priority != 2 and len(rows) > 1 and (len(fresh) > BACKLOG or routine == "mate-watch"):
            urgent += group_reports(rows, routine, outcome, detail)
            continue
        for key, path, stamp in rows:
            if accept(key, compose(key, routine, outcome, detail, str(path)), stamp=stamp) is not None:
                urgent += 1
    if dry_run:
        return 0, 0
    save(deliver_state_dir() / "inbox.json", known)
    return urgent, quiet


def seed():
    root = deliver_state_dir()
    known, count = load("inbox.json", {}), 0
    inbox = inbox_dir()
    with Lock("ledger", 30) as held:
        if not held:
            raise OSError("the seen ledger is locked")
        seen = load("seen.json", {})
        for path in inbox.glob("*.json") if inbox.is_dir() else []:
            known[path.name] = path.stat().st_mtime_ns
            seen.setdefault(f"inbox:{path.name}", dict(at=int(now()), state="seeded"))
            count += 1
        save(root / "seen.json", seen)
    save(root / "inbox.json", known)
    return count


def reserved_groups():
    spool = spool_dir()
    return [
        entry
        for entry in load("seen.json", {}).values()
        if entry.get("state") == "reserved" and not (spool / entry["spool"]).exists()
    ]


def status():
    root = deliver_state_dir()
    waiting = spool_files()
    reserved = reserved_groups()
    health = load("health.json", {})
    print(f"thread: {configured_thread() or 'not configured'}")
    print(
        f"waiting: {len(waiting) + len(reserved)}; quiet results held for the digest: {len(load('quiet.json', []))}; "
        f"keys seen: {len(load('seen.json', {}))}"
    )
    if reserved:
        print(f"{len(reserved)} grouped reports awaiting spool recovery")
    if (root / "digest-batch.json").exists():
        print("digest batch awaiting confirmation")
    if health.get("failing_since"):
        print(f"failing since {datetime.fromtimestamp(health['failing_since']):%F %T}: {health.get('why')}")
    for path in waiting:
        try:
            item = read_report(path)
            print(f"  {item['key']} (tries {item.get('attempts', 0)}): {item['text'].splitlines()[0]}")
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            print(f"  unreadable: {path.name}")


def main(argv=None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--key")
    parser.add_argument("--job")
    parser.add_argument("--outcome")
    parser.add_argument("--detail", default="")
    parser.add_argument("--receipt", default="")
    parser.add_argument("--lines", type=int, default=DETAIL_LINES)
    parser.add_argument("--source", default="routine")
    parser.add_argument("--flush", action="store_true")
    parser.add_argument("--reconcile-only", action="store_true")
    parser.add_argument("--scan-inbox", action="store_true")
    parser.add_argument("--seed-inbox", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="with --scan-inbox: print what would be reported")
    args = parser.parse_args(argv)
    if args.reconcile_only:
        reconcile_only()
        print(f"{len(spool_files()) + len(reserved_groups())} waiting")
        return 0
    sending = not (args.flush or args.scan_inbox or args.seed_inbox or args.status)
    if sending and not (args.key and args.job and args.outcome):
        parser.error("a report needs --key, --job and --outcome")
    if args.status:
        status()
        return 0
    if (args.flush or (args.scan_inbox and not args.dry_run) or args.seed_inbox) and not scheduling_host():
        print(f"{len(spool_files())} waiting: {HOST_HOLD}")
        return 0
    if args.seed_inbox:
        print(f"marked {seed()} inbox files as already reported")
        return 0
    path = text = None
    confirmed = False
    try:
        if sending:
            detail = sys.stdin.read() if args.detail == "-" else args.detail
            text = compose(args.key, args.job, args.outcome, detail, args.receipt, args.source, args.lines)
            path = accept(args.key, text)
            if path is None:
                entry = load("seen.json", {}).get(args.key, {})
                print("duplicate" if entry.get("state") == "sent" else "spooled: already queued")
                return 0
        elif args.scan_inbox:
            urgent, quiet = scan(args.dry_run)
            if args.dry_run:
                return 0
            if urgent or quiet:
                log(f"inbox scan: {urgent} to send now, {quiet} quiet")
        why = flush()
        if sending:
            confirmed = load("seen.json", {}).get(args.key, {}).get("state") == "sent"
    except Exception as error:
        why = f"delivery held ({type(error).__name__}), inspect the local ledgers"
        try:
            trouble(why, len(spool_files()))
        except (OSError, ValueError, TypeError):
            pass
        try:
            if sending and text and path is None:
                spool = spool_dir()
                spool.mkdir(parents=True, exist_ok=True)
                path = spool / f"{time.time_ns():020d}-{ref_of(args.key)}.json"
                save(path, dict(key=args.key, ref=ref_of(args.key), text=text, created=now(), attempts=0))
            log(f"error: {why}")
        except OSError:
            pass
    left = len(spool_files())
    if sending:
        print("sent" if confirmed else f"spooled: {why or 'waiting its turn'}")
    else:
        print(f"{left} waiting" + (f": {why}" if why else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
