"""Resolve subscription clients independently of the task's working directory."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil

SYSTEM_BINS = (Path("/opt/homebrew/bin"), Path("/usr/local/bin"))


def provider_cli(name, local_bin):
    if name not in {"codex", "claude", "devin", "grok", "agy"}:
        return None
    # Never pick a project-local command via an empty or relative PATH entry.
    # Preserve existing explicit installations, including intentionally disabled ones.
    local = Path(local_bin) / name
    if os.path.lexists(local):
        return shutil.which(str(local))
    for directory in SYSTEM_BINS:
        found = shutil.which(str(directory / name))
        if found:
            return found
    if name == "devin":
        paths = [p for p in os.get_exec_path() if os.path.isabs(p)]
        if paths:
            return shutil.which(name, path=os.pathsep.join(paths))
    return None


def quota_command():
    """Find quota-axi and put its matching Node first for non-login shells."""
    env = dict(os.environ)
    paths = [p for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]
    paths.extend(
        [
            str(Path.home() / ".local/bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
    )
    root = Path(env.get("NVM_DIR") or Path.home() / ".nvm")
    nvm = (root if root.is_absolute() else Path.home() / ".nvm") / "versions/node"
    versions = [
        p
        for p in nvm.glob("v*/bin")
        if re.fullmatch(r"v[0-9]+[.][0-9]+[.][0-9]+", p.parent.name)
        and os.access(p / "node", os.X_OK)
    ]
    versions.sort(key=lambda p: tuple(map(int, p.parent.name[1:].split("."))), reverse=True)
    paths.extend(str(p) for p in versions)
    env["PATH"] = os.pathsep.join(dict.fromkeys(paths))
    binary = shutil.which("quota-axi", path=env["PATH"])
    if binary:
        bindir = Path(binary).parent
        for directory in versions:
            try:
                if (directory / "quota-axi").samefile(binary):
                    bindir = directory
                    break
            except OSError:
                continue
        env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
    return binary, env
