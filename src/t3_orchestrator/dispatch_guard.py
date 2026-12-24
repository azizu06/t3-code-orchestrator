"""Local worker identities, in-flight exclusion, and replay protection."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import re
import uuid


def parent(value):
    if not value:
        return value
    if re.fullmatch(r"mcp:launch:[a-f0-9]{64}", value):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "t3-thread:" + value))
    return value.removeprefix("mcp:") if value.startswith("mcp:") else value


def digest(parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


@contextmanager
def claim(root, key):
    root = Path(root)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (root / (key + ".lock")).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        path = root / (key + ".json")
        yield None if path.is_symlink() else path


def signature_for(
    thread, directory, kind, difficulty, provider, expect, files, resource, task, read_only=False
):
    parts = [
        parent(thread),
        str(Path(directory).resolve()),
        kind,
        difficulty,
        provider,
        expect,
        files,
        resource,
        task.strip(),
    ]
    if read_only:
        parts.append("read_only")
    return digest(parts)


def replay(path, signature, runs, *, name=None, thread=None, expect=None):
    path = Path(path)
    runs = Path(runs)
    if path.is_symlink() or not path.is_file():
        return None
    record = json.loads(path.read_text())
    if record.get("signature") != signature or record.get("state") not in (
        "completed",
        "reserved",
    ):
        return None
    ident = record["id"]
    if not re.fullmatch("external-[a-f0-9]{32}", ident):
        return None
    folder = runs / ident
    metadata = folder / "meta.json"
    if folder.is_symlink() or metadata.is_symlink() or not metadata.is_file():
        return None
    meta = json.loads(metadata.read_text())
    result = folder / "result.md"
    if result.is_symlink() or not result.is_file():
        return None
    content = result.read_bytes()
    checksum = hashlib.sha256(content).hexdigest()
    if (
        content.strip()
        and (name is None or meta["name"] == name)
        and (thread is None or meta["parent_thread_id"] == parent(thread))
        and (
            expect is None
            or (meta.get("verified") is True and content.decode().strip() == expect)
        )
        and (
            record.get("result_sha256") == checksum
            or (record["state"] == "reserved" and "result_sha256" not in record)
        )
        and type(meta.get("exit_code")) is int
        and meta.get("exit_code") == 0
        and meta["status"] == "completed"
        and meta["id"] == ident
        and meta["signature"] == signature
        and meta["result_sha256"] == checksum
    ):
        return dict(
            provider=meta["provider"],
            status="completed",
            result=str(result),
            reused=True,
        )
    return None


def completed_owner(resource, runs):
    """Caller holds the resource lock. Never free a claim just because it is old."""
    try:
        resource = Path(resource)
        runs = Path(runs)
        owner = json.loads(resource.read_text())
        if not isinstance(owner, str) or not re.fullmatch("[0-9a-f]{64}", owner):
            return False
        path = runs / ".claims" / (owner + ".json")
        if path.is_symlink() or not path.is_file():
            return False
        record = json.loads(path.read_text())
        return (
            record.get("state") == "completed"
            and record.get("resource_key") == resource.stem
            and bool(record.get("result_sha256"))
            and bool(replay(path, record["signature"], runs))
        )
    except (ValueError, TypeError, OSError, KeyError, AttributeError):
        return False
