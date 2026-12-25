"""Rotate T3 Hub and Second Mate models using included plan quota, without a model call."""
from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path
import subprocess
import time

from t3_orchestrator import ownership, route, routine_host
from t3_orchestrator.config import config_dir, is_paused, load_hierarchy, state_dir
from t3_orchestrator.plan_choice import choose, lane_selection, observe, quota_failure
from t3_orchestrator.plan_cycle import run_cycle
from t3_orchestrator.plan_delivery import T3, reserve_delivery, save_state, started_messages
from t3_orchestrator.plan_quota import COOLDOWN, PLANS, parse_result, Quota, quotas, read_quotas

__all__ = [
    "COOLDOWN",
    "PLANS",
    "Quota",
    "choose",
    "lane_selection",
    "observe",
    "parse_result",
    "quota_failure",
    "reserve_delivery",
    "started_messages",
]

WATCH_SECONDS = 20 * 60
WATCH_FAST_SECONDS = 105


def reused_recovery_mismatch(data, state, now):
    lanes = {
        lane
        for history in (state.get("threads") or {}).values()
        for lane in (history.get("recoverAfter") or {})
    }
    if not lanes:
        return False
    try:
        parsed = quotas(data, now, hub=False)
    except (KeyError, TypeError, ValueError):
        return False
    return any(
        parsed[lane].reused and parsed[lane].refreshed is not None and parsed[lane].reason(lane, False) is None
        for lane in lanes
        if lane in parsed
    )


def failover_config_dir() -> Path:
    return config_dir() / "plan-failover"


def failover_state_dir() -> Path:
    return state_dir() / "plan-failover"


def load_settings() -> dict:
    path = config_dir() / "failover.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid failover config at {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"invalid failover config at {path}: expected JSON object")
    return data


def thread_ids(path: Path | None = None, managed_names: tuple[str, ...] | None = None):
    """Return {role: thread_id} for explicitly managed failover roles only."""
    ids, _, managed = load_hierarchy(path)
    allowlist = managed_names if managed_names is not None else managed
    if not allowlist:
        raise ValueError("hierarchy config must explicitly list managed_failover_roles")
    selected = {name: ids[name] for name in allowlist if name in ids}
    if len(selected) != len(allowlist) or "hub" not in selected or len(set(selected.values())) != len(selected):
        raise ValueError("hierarchy config must identify all distinct managed threads including hub")
    return selected


def routines_active(pause_file: Path | str | None = None) -> bool:
    if pause_file is None:
        pause_file = load_settings().get("pause_file")
    return not is_paused(pause_file)


def unroutable_roles():
    """Return {role: reason} for each role that enabled plan failover cannot move right now."""
    flags = failover_config_dir()
    if (flags / "disabled").exists():
        return {}
    ledger = failover_state_dir() / "state.json"
    threads = json.loads(ledger.read_text(encoding="utf-8")).get("threads", {}) if ledger.is_file() else {}
    ids, _, managed = load_hierarchy()
    result = {}
    for name, thread in ids.items():
        if not (flags / ("enable-hub" if name == "hub" else "enable-mates")).is_file():
            continue
        if name not in managed:
            result[name] = "not in managed_failover_roles"
        elif ownership.thread_switch_owner(thread, role=name) != "first-mate":
            reason = threads.get(name, {}).get("unroutable")
            if reason:
                result[name] = reason
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch-active", action="store_true", help="check a turn near its limit every few seconds")
    parser.add_argument("--dry-run", action="store_true", help="read real quota and threads without changing them")
    parser.add_argument(
        "--check-adapter",
        action="store_true",
        help="validate installed CLI bindings without connecting to T3 or reading quota",
    )
    args = parser.parse_args(argv)
    if args.check_adapter:
        if args.dry_run or args.watch_active:
            parser.error("--check-adapter takes no other options")
        try:
            result = T3().call(None, "probe")
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            print("T3 adapter unavailable. Check the installed desktop build and CLI bindings.")
            return 1
        if result != {"outcome": "compatible", "contract": 1}:
            print("Unrecognized T3 adapter probe response.")
            return 1
        print("T3 CLI bindings verified offline. No thread or quota calls.")
        return 0
    cfg_dir = failover_config_dir()
    if not args.dry_run and (cfg_dir / "disabled").exists():
        print("plan-failover: disabled")
        return 0
    role_files = {"hub": cfg_dir / "enable-hub", "mates": cfg_dir / "enable-mates"}
    if not args.dry_run and not any(path.is_file() for path in role_files.values()):
        print("plan-failover: no roles enabled")
        return 0
    if not args.dry_run and not routine_host.active():
        print(routine_host.BLOCK)
        return 1
    ids = thread_ids()
    roles = {name for name in ids if args.dry_run or role_files["hub" if name == "hub" else "mates"].is_file()}
    if not roles:
        print("plan-failover: no roles enabled")
        return 0
    st_dir = failover_state_dir()
    st_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (st_dir / "owner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if not routines_active():
            print("plan-failover: held for pause")
            return 0
        ledger = st_dir / "state.json"
        state = json.loads(ledger.read_text()) if ledger.exists() else {}
        data = read_quotas()
        if not args.dry_run and reused_recovery_mismatch(data, state, time.time()):
            data = read_quotas("0s")

        def enabled(name):
            role_enabled = (
                any(path.is_file() for path in role_files.values())
                if name == "report"
                else role_files["hub" if name == "hub" else "mates"].is_file()
            )
            return role_enabled and not (cfg_dir / "disabled").exists() and routine_host.active() and routines_active()

        controller = T3()
        ended = route.ended_providers()
        started = time.monotonic()
        while True:
            now = time.time()
            urgent = set()

            def plans_for(name, selection):
                return quotas(data, now, hub=name == "hub", selection=selection, ended=ended)

            result = run_cycle(
                controller,
                ids,
                roles,
                plans_for,
                state,
                lambda: save_state(ledger, state),
                now,
                not args.dry_run,
                enabled,
                urgent,
            )
            watched = time.monotonic() - started
            if not (args.watch_active and not args.dry_run and urgent and watched < WATCH_SECONDS and enabled("report")):
                return 0 if result else 1
            time.sleep(3 if watched < WATCH_FAST_SECONDS else 15)
            data = read_quotas("30s")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"plan-failover: check failed ({type(error).__name__})")
        raise SystemExit(1)
