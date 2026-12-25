"""Opt-in repeating schedule installer for `first-mate watch` (macOS launchd, Linux systemd or cron)."""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import pwd
import re
import shutil
import subprocess
import sys
from typing import Any

from t3_orchestrator.config import state_dir

LAUNCHD_LABEL = "local.t3o.first-mate-watch"
SYSTEMD_UNIT = "t3o-first-mate-watch"
CRON_BEGIN = "# BEGIN t3o-first-mate-watch"
CRON_END = "# END t3o-first-mate-watch"
VALID_BACKENDS = ("auto", "launchd", "systemd", "cron")


def launchd_label() -> str:
    return os.environ.get("T3_ORCHESTRATOR_LAUNCHD_LABEL", "").strip() or LAUNCHD_LABEL


def _outside_login_home() -> bool:
    login_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return Path.home().resolve() != login_home.resolve()


def _launchd_service_state(label: str) -> tuple[bool, bool]:
    """Return (loaded, foreign). A foreign service belongs to another HOME and must not be changed."""
    if label == LAUNCHD_LABEL and _outside_login_home():
        return False, True
    if not shutil.which("launchctl"):
        return False, False
    proc = subprocess.run(
        ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if proc.returncode != 0:
        return False, False
    path = re.search(r"(?m)^\s*path = (.+)$", proc.stdout)
    ours = bool(path) and Path(path[1].strip()).resolve().is_relative_to(Path.home().resolve())
    return ours, not ours


def detect_backend() -> str:
    if sys.platform == "darwin":
        return "launchd"
    if shutil.which("systemctl"):
        return "systemd"
    return "cron"


def _resolve_backend(backend: str) -> str:
    if backend not in VALID_BACKENDS:
        raise ValueError(f"invalid schedule backend {backend!r}; expected one of {', '.join(VALID_BACKENDS)}")
    return detect_backend() if backend == "auto" else backend


def _first_mate_bin() -> str:
    override = os.environ.get("T3_ORCHESTRATOR_BIN_DIR")
    if override:
        cand = Path(override).expanduser() / "first-mate"
        if cand.exists():
            return str(cand)
    found = shutil.which("first-mate")
    if found:
        return found
    return str(Path.home() / ".local/bin/first-mate")


def _schedule_path_env() -> str:
    parts = [
        str(Path.home() / ".local/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    for tool in ("node", "python3", "t3", "quota-axi"):
        loc = shutil.which(tool)
        if loc:
            parent = str(Path(loc).parent)
            if parent not in parts:
                parts.insert(0, parent)
    return ":".join(parts)


def _launchd_plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{launchd_label()}.plist"


def _systemd_dir() -> Path:
    return Path.home() / ".config/systemd/user"


def _build_launchd_plist(interval_secs: int, watch_bin: str, log_path: Path) -> bytes:
    payload = {
        "Label": launchd_label(),
        "ProgramArguments": [watch_bin, "watch", "--apply"],
        "StartInterval": int(interval_secs),
        "RunAtLoad": True,
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "PATH": _schedule_path_env(),
        },
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML)


def _build_systemd_units(interval_secs: int, watch_bin: str) -> tuple[str, str]:
    service = (
        "[Unit]\n"
        "Description=T3 Code First Mate deterministic watcher\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"Environment=PATH={_schedule_path_env()}\n"
        f"ExecStart={watch_bin} watch --apply\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Run T3 Code First Mate watcher periodically\n\n"
        "[Timer]\n"
        "OnBootSec=30s\n"
        f"OnUnitActiveSec={int(interval_secs)}s\n"
        "AccuracySec=5s\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def _build_cron_block(interval_secs: int, watch_bin: str, log_path: Path) -> str:
    mins = max(1, (int(interval_secs) + 59) // 60)
    expr = "* * * * *" if mins == 1 else f"*/{mins} * * * *"
    line = f'{expr} PATH="{_schedule_path_env()}" "{watch_bin}" watch --apply >> "{log_path}" 2>&1'
    return f"{CRON_BEGIN}\n{line}\n{CRON_END}\n"


def _candidate_backends() -> tuple[str, ...]:
    primary = detect_backend()
    if primary == "launchd":
        return ("launchd", "cron")
    if primary == "systemd":
        return ("systemd", "cron")
    return ("cron", "systemd")


def _read_crontab() -> str:
    proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
    if proc.returncode == 0:
        return proc.stdout
    stderr = (proc.stderr or "").strip()
    if "no crontab for" in stderr.lower():
        return ""
    raise RuntimeError(f"crontab -l failed (exit {proc.returncode}): {stderr or 'unknown error'}")


def _strip_cron_block(text: str) -> str:
    out: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        if line.strip() == CRON_BEGIN:
            inside = True
            continue
        if line.strip() == CRON_END:
            inside = False
            continue
        if not inside:
            out.append(line)
    return "".join(out)


def _write_crontab(text: str) -> None:
    proc = subprocess.run(["crontab", "-"], input=text, capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"crontab exited {proc.returncode}")


def _single_backend_status(resolved: str) -> dict[str, Any]:
    if resolved == "launchd":
        plist = _launchd_plist_path()
        installed = plist.is_file()
        interval = None
        if installed:
            try:
                data = plistlib.loads(plist.read_bytes())
                interval = data.get("StartInterval")
            except (OSError, ValueError):
                pass
        loaded, _ = _launchd_service_state(launchd_label())
        return {
            "backend": "launchd",
            "installed": installed,
            "loaded": loaded,
            "path": str(plist),
            "interval_secs": interval,
        }

    if resolved == "systemd":
        sdir = _systemd_dir()
        service_p = sdir / f"{SYSTEMD_UNIT}.service"
        timer_p = sdir / f"{SYSTEMD_UNIT}.timer"
        installed = service_p.is_file() and timer_p.is_file()
        loaded = False
        if shutil.which("systemctl"):
            proc = subprocess.run(
                ["systemctl", "--user", "is-active", f"{SYSTEMD_UNIT}.timer"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            loaded = proc.returncode == 0
        return {
            "backend": "systemd",
            "installed": installed,
            "loaded": loaded,
            "path": str(timer_p),
            "interval_secs": None,
        }

    installed = False
    error = None
    if shutil.which("crontab"):
        try:
            installed = CRON_BEGIN in _read_crontab()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            installed = False
            error = str(exc)
    out: dict[str, Any] = {
        "backend": "cron",
        "installed": installed,
        "loaded": installed,
        "path": "crontab",
        "interval_secs": None,
    }
    if error:
        out["error"] = error
    return out


def schedule_status(backend: str = "auto") -> dict[str, Any]:
    if backend != "auto":
        return _single_backend_status(_resolve_backend(backend))
    candidates = _candidate_backends()
    statuses = [_single_backend_status(b) for b in candidates]
    installed_list = [s for s in statuses if s.get("installed") or s.get("loaded")]
    primary = installed_list[0] if installed_list else statuses[0]
    result = dict(primary)
    result["installed_backends"] = [s["backend"] for s in installed_list]
    return result


def install_schedule(
    *,
    interval_secs: int = 60,
    backend: str = "auto",
    apply: bool = False,
    load: bool = True,
) -> dict[str, Any]:
    if interval_secs < 10:
        raise ValueError("interval_secs must be at least 10 seconds")
    resolved = _resolve_backend(backend)
    watch_bin = _first_mate_bin()
    log_dir = state_dir() / "first-mate"
    log_path = log_dir / "watch.log"

    if resolved == "launchd":
        label = launchd_label()
        plist = _launchd_plist_path()
        content = _build_launchd_plist(interval_secs, watch_bin, log_path)
        result: dict[str, Any] = {
            "mode": "apply" if apply else "dry-run",
            "backend": "launchd",
            "label": label,
            "path": str(plist),
            "interval_secs": int(interval_secs),
            "command": f"{watch_bin} watch --apply",
            "loaded": False,
        }
        if not apply:
            return result
        can_load = load and bool(shutil.which("launchctl"))
        loaded, foreign = _launchd_service_state(label) if can_load else (False, False)
        if foreign:
            raise RuntimeError(
                f"launchd service {label} belongs to another HOME; "
                "set T3_ORCHESTRATOR_LAUNCHD_LABEL to use a separate label"
            )
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(content)
        os.chmod(plist, 0o600)
        if can_load:
            uid = os.getuid()
            if loaded:
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{uid}/{label}"],
                    capture_output=True,
                    timeout=10,
                )
            boot = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(plist)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if boot.returncode != 0:
                raise RuntimeError(boot.stderr.strip() or f"launchctl bootstrap exited {boot.returncode}")
            result["loaded"] = True
        return result

    if resolved == "systemd":
        sdir = _systemd_dir()
        service_p = sdir / f"{SYSTEMD_UNIT}.service"
        timer_p = sdir / f"{SYSTEMD_UNIT}.timer"
        service_txt, timer_txt = _build_systemd_units(interval_secs, watch_bin)
        result = {
            "mode": "apply" if apply else "dry-run",
            "backend": "systemd",
            "unit": f"{SYSTEMD_UNIT}.timer",
            "path": str(timer_p),
            "service_path": str(service_p),
            "interval_secs": int(interval_secs),
            "command": f"{watch_bin} watch --apply",
            "loaded": False,
        }
        if not apply:
            return result
        sdir.mkdir(parents=True, exist_ok=True)
        service_p.write_text(service_txt, encoding="utf-8")
        timer_p.write_text(timer_txt, encoding="utf-8")
        os.chmod(service_p, 0o600)
        os.chmod(timer_p, 0o600)
        if load and shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=10)
            en = subprocess.run(
                ["systemctl", "--user", "enable", "--now", f"{SYSTEMD_UNIT}.timer"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if en.returncode != 0:
                raise RuntimeError(en.stderr.strip() or f"systemctl enable exited {en.returncode}")
            result["loaded"] = True
        return result

    block = _build_cron_block(interval_secs, watch_bin, log_path)
    result = {
        "mode": "apply" if apply else "dry-run",
        "backend": "cron",
        "path": "crontab",
        "interval_secs": int(interval_secs),
        "command": f"{watch_bin} watch --apply",
        "cron_entry": block.strip(),
        "loaded": False,
    }
    if not apply:
        return result
    if not shutil.which("crontab"):
        raise RuntimeError("crontab command not found")
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = _strip_cron_block(_read_crontab())
    if existing and not existing.endswith("\n"):
        existing += "\n"
    _write_crontab(existing + block)
    result["loaded"] = True
    return result


def _remove_single_backend(resolved: str, *, unload: bool = True) -> dict[str, Any]:
    removed = False
    if resolved == "launchd":
        label = launchd_label()
        plist = _launchd_plist_path()
        loaded, _ = _launchd_service_state(label)
        if unload and loaded:
            subprocess.run(
                ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
                capture_output=True,
                timeout=10,
            )
        if plist.exists():
            plist.unlink()
            removed = True
        after = _single_backend_status("launchd")
        if after["installed"] or after["loaded"]:
            raise RuntimeError(f"launchd schedule {label} is still active after removal")
        return {"backend": "launchd", "removed": removed, "path": str(plist)}

    if resolved == "systemd":
        sdir = _systemd_dir()
        service_p = sdir / f"{SYSTEMD_UNIT}.service"
        timer_p = sdir / f"{SYSTEMD_UNIT}.timer"
        if unload and shutil.which("systemctl"):
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", f"{SYSTEMD_UNIT}.timer"],
                capture_output=True,
                timeout=10,
            )
        for p in (timer_p, service_p):
            if p.exists():
                p.unlink()
                removed = True
        if removed and unload and shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=10)
        after = _single_backend_status("systemd")
        if after["installed"] or after["loaded"]:
            raise RuntimeError(f"systemd timer {SYSTEMD_UNIT}.timer is still active after removal")
        return {"backend": "systemd", "removed": removed, "path": str(timer_p)}

    if shutil.which("crontab"):
        current = _read_crontab()
        if CRON_BEGIN in current:
            _write_crontab(_strip_cron_block(current))
            removed = True
            verify_text = _read_crontab()
            if CRON_BEGIN in verify_text:
                raise RuntimeError("cron watcher block still present after removal")
    return {"backend": "cron", "removed": removed, "path": "crontab"}


def remove_schedule(backend: str = "auto", *, unload: bool = True) -> dict[str, Any]:
    if backend != "auto":
        return _remove_single_backend(_resolve_backend(backend), unload=unload)
    results = [_remove_single_backend(b, unload=unload) for b in _candidate_backends()]
    removed_list = [r for r in results if r["removed"]]
    primary = removed_list[0] if removed_list else results[0]
    return {
        "backend": primary["backend"],
        "removed": bool(removed_list),
        "path": primary["path"],
        "removed_backends": [r["backend"] for r in removed_list],
    }
