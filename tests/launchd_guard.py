"""Test-only launchctl stand-in. It logs every call and never runs the real launchctl."""
from __future__ import annotations

from pathlib import Path
import shlex

READ_ONLY = {"print", "print-disabled", "list"}


def write_launchctl_stub(directory: Path, *, print_stdout: str = "") -> None:
    """Write `directory/launchctl`. `print` succeeds only when `print_stdout` is set; the rest fail."""
    directory.mkdir()
    stub = directory / "launchctl"
    stub.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(directory / 'launchctl.log'))}\n"
        f"[ \"$1\" = print ] && [ -n {shlex.quote(print_stdout)} ] || exit 1\n"
        f"printf '%s\\n' {shlex.quote(print_stdout)}\n"
    )
    stub.chmod(0o700)


def launchctl_mutations(directory: Path) -> list[str]:
    log = directory / "launchctl.log"
    calls = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    return [call for call in calls if call.split(" ", 1)[0] not in READ_ONLY]
