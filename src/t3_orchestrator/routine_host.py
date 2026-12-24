"""Bind local scheduled work to this machine. Never copy the binding to another host."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import uuid

from t3_orchestrator.config import state_dir

BLOCK = "Routine scheduling inactive on this host. Check routine-host status before migrating."


def binding_path() -> Path:
    return state_dir() / "routine-host/owner"


def fingerprint() -> str:
    if sys.platform == "darwin":
        raw = subprocess.check_output(
            ["/usr/sbin/ioreg", "-ard1", "-c", "IOPlatformExpertDevice"],
            stderr=subprocess.DEVNULL,
            timeout=4,
        )
        identity = plistlib.loads(raw)[0]["IOPlatformUUID"]
    elif sys.platform.startswith("linux"):
        identity = Path("/etc/machine-id").read_text().strip()
    else:
        raise ValueError("unsupported host")
    key = uuid.UUID(identity)
    if key.int in (0, (1 << 128) - 1):
        raise ValueError("missing host identifier")
    return hashlib.sha256(b"routine-host-v1:" + key.bytes).hexdigest()


def active(path: Path | None = None) -> bool:
    target = path or binding_path()
    try:
        if target.parent.is_symlink() or target.is_symlink() or not target.is_file():
            return False
        data = target.read_bytes()
        return bool(re.fullmatch(rb"[0-9a-f]{64}\n", data)) and data == (fingerprint() + "\n").encode()
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
        plistlib.InvalidFileException,
    ):
        return False


def bind(path: Path | None = None) -> bool:
    target = path or binding_path()
    if target.parent.is_symlink() or os.path.lexists(target):
        return active(target)
    value = fingerprint()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with target.open("x") as out:
        out.write(value + "\n")
        out.flush()
        os.fsync(out.fileno())
    return active(target)


def main(argv=None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "bind"))
    args = parser.parse_args(argv)
    try:
        ok = bind() if args.action == "bind" else active()
    except Exception as error:
        print("Unable to confirm scheduling host (" + type(error).__name__ + ")", file=sys.stderr)
        return 1
    print("Local scheduling host verified." if ok else BLOCK)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
