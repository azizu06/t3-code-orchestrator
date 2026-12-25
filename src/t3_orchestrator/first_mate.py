"""Unified `first-mate` CLI for T3 Code hierarchy setup, supervision, recovery, and status."""
from __future__ import annotations

import argparse
import json
import os
import sys

from t3_orchestrator import scheduler
from t3_orchestrator.contracts import ContractError
from t3_orchestrator.first_mate_config import (
    RUNTIME_MODES,
    _safe_load_hierarchy,
    load_first_mate_config,
    off_switch_path,
)
from t3_orchestrator.first_mate_demo import cmd_demo
from t3_orchestrator.first_mate_doctor import _file_registers_delegate_guard, cmd_doctor
from t3_orchestrator.first_mate_init import cmd_init
from t3_orchestrator.first_mate_status import cmd_start, cmd_status
from t3_orchestrator.first_mate_tasks import cmd_task
from t3_orchestrator.ledger import LedgerError, TaskLedger, default_ledger_root
from t3_orchestrator.protocol import ProtocolError
from t3_orchestrator.recovery import RecoveryOptions, recover_task
from t3_orchestrator.t3_client import McpT3Client, T3Client, T3Error
from t3_orchestrator.watcher import WatchOptions, watch_cycle

__all__ = [
    "_file_registers_delegate_guard",
]


def cmd_watch(args: argparse.Namespace, client: T3Client | None = None) -> int:
    if off_switch_path().exists():
        out = {"status": "disabled", "off_switch": str(off_switch_path())}
        print(json.dumps(out, indent=2))
        return 0
    cfg = load_first_mate_config()
    opt_ins = cfg.get("opt_ins") or {}
    wcfg = cfg.get("watcher") or {}
    ids, _, _ = _safe_load_hierarchy()
    report_only = True if args.report_only else not (args.apply or opt_ins.get("watcher_enabled"))
    opts = WatchOptions(
        report_only=report_only,
        auto_continue=bool(opt_ins.get("auto_continue", False)) or bool(args.auto_continue),
        auto_plan_switch=bool(opt_ins.get("auto_plan_switch", False)) or bool(args.auto_plan_switch),
        auto_replace=bool(opt_ins.get("auto_replace", False)) or bool(args.auto_replace),
        ack_timeout_secs=float(wcfg.get("ack_timeout_secs", 300)),
        stuck_after_secs=float(wcfg.get("stuck_after_secs", 1800)),
        review_reminder_secs=float(wcfg.get("review_reminder_secs", 1800)),
        pause_file=wcfg.get("pause_file"),
        deliver_wakes=(not report_only) and (not args.no_deliver),
    )
    ledger = TaskLedger(default_ledger_root())
    t3 = client or McpT3Client()
    res = watch_cycle(ledger, t3, ids, opts=opts)
    print(json.dumps(res, indent=2))
    return 0


def cmd_recover(args: argparse.Namespace, client: T3Client | None = None) -> int:
    if args.apply and off_switch_path().exists():
        print(json.dumps({"status": "disabled", "off_switch": str(off_switch_path())}, indent=2))
        return 0
    cfg = load_first_mate_config(strict=True)
    opt_ins = cfg.get("opt_ins") or {}
    opts = RecoveryOptions(
        auto_continue=bool(opt_ins.get("auto_continue", False)) or bool(args.auto_continue),
        auto_plan_switch=bool(opt_ins.get("auto_plan_switch", False)) or bool(args.auto_plan_switch),
        auto_replace=bool(opt_ins.get("auto_replace", False)) or bool(args.auto_replace),
    )
    ledger = TaskLedger(default_ledger_root())
    t3 = client or McpT3Client()
    res = recover_task(ledger, t3, args.task_id, opts=opts, apply=bool(args.apply))
    print(json.dumps(res, indent=2))
    return 0


def cmd_wake(args: argparse.Namespace) -> int:
    ledger = TaskLedger(default_ledger_root())
    if args.wake_cmd == "list":
        print(json.dumps(ledger.pending_wakes(target_role=args.role), indent=2))
        return 0
    if args.wake_cmd == "ack":
        print(json.dumps(ledger.ack_wake(args.wake_id), indent=2))
        return 0
    raise ValueError(f"unknown wake subcommand {args.wake_cmd!r}")


def cmd_schedule(args: argparse.Namespace) -> int:
    sub = args.schedule_cmd
    if sub == "status":
        st = scheduler.schedule_status(backend=args.backend)
        if args.json:
            print(json.dumps(st, indent=2))
        else:
            state = "loaded" if st["loaded"] else ("installed" if st["installed"] else "not installed")
            print(f"Watcher schedule ({st['backend']}): {state} [{st['path']}]")
        return 0
    if sub == "remove":
        res = scheduler.remove_schedule(backend=args.backend)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            msg = "Removed" if res["removed"] else "No managed schedule found"
            print(f"{msg} ({res['backend']}: {res['path']}).")
        return 0
    if sub == "install":
        if args.apply and off_switch_path().exists():
            raise ValueError(
                f"off switch is active ({off_switch_path()}); remove it before installing a repeating schedule"
            )
        res = scheduler.install_schedule(
            interval_secs=args.interval,
            backend=args.backend,
            apply=bool(args.apply),
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res["mode"] == "dry-run":
                print(f"Watcher schedule preview ({res['backend']}, pass --apply to install):")
                print(f"  Path:     {res['path']}")
                print(f"  Command:  {res['command']}")
                print(f"  Interval: every {res['interval_secs']}s")
                print("  Remove:   first-mate schedule remove")
            else:
                print(f"Installed {res['backend']} watcher schedule at {res['path']} (every {res['interval_secs']}s, loaded={res['loaded']}).")
        return 0
    raise ValueError(f"unknown schedule subcommand {sub!r}")


def cmd_incidents(args: argparse.Namespace) -> int:
    ledger = TaskLedger(default_ledger_root())
    rows = ledger.list_incidents(include_cleared=not args.open_only, limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No incidents recorded.")
        return 0
    for inc in rows:
        status = "CLEARED" if inc.get("cleared_at") is not None else "OPEN"
        print(f"[{status}] {inc['incident_key']}: {inc['detail']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="first-mate",
        description="First Mate hierarchy, contract ledger, watcher, and recovery for T3 Code.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Check requirements, opt-ins, config, threads, and role files (dry-run by default).")
    p_init.add_argument("--apply", action="store_true", help="Write files and apply opted-in actions.")
    p_init.add_argument("--undo", action="store_true", help="Remove config and installed role files.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing role files.")
    p_init.add_argument("--interactive", action="store_true", help="Prompt interactively for opt-ins.")
    p_init.add_argument("--project", help="Workspace root directory for T3 project adoption/creation.")
    p_init.add_argument("--second-mates", help="Comma-separated Second Mate role names (e.g. backend,ops).")
    p_init.add_argument("--group-name", default="hub", help="T3 thread group name.")
    p_init.add_argument("--model", help="Explicit provider:model for new threads (e.g. codex:gpt-6.2-sol).")
    p_init.add_argument(
        "--runtime-mode",
        choices=RUNTIME_MODES,
        default=None,
        help="T3 runtimeMode for created threads (default: approval-required; full-access is opt-in).",
    )
    p_init.add_argument("--login", action="store_true", help="Run t3-mcp login before creating threads.")
    p_init.add_argument("--create-threads", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-watcher", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-auto-continue", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-auto-plan-switch", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-auto-replace", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--enable-hooks", action=argparse.BooleanOptionalAction, default=None)
    p_init.add_argument("--install-schedule", action="store_true", help="Install repeating watcher schedule (launchd/systemd/cron).")
    p_init.add_argument("--schedule-interval", type=int, default=60)
    p_init.add_argument("--schedule-backend", choices=scheduler.VALID_BACKENDS, default="auto")
    p_init.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check requirements, T3 MCP gate, ledger, and fixes.")
    p_doc.add_argument("--offline", action="store_true", help="Skip live T3 server probes.")
    p_doc.add_argument("--json", action="store_true")

    p_start = sub.add_parser("start", help="Session-start digest for a fresh or restarted Mate thread.")
    p_start.add_argument("--role", default="hub", help="Role name (hub or a Second Mate).")
    p_start.add_argument("--offline", action="store_true")
    p_start.add_argument("--json", action="store_true")

    p_stat = sub.add_parser("status", help="One-screen fleet summary.")
    p_stat.add_argument("--offline", action="store_true")
    p_stat.add_argument("--json", action="store_true")

    p_task = sub.add_parser("task", help="Manage contracted tasks, envelopes, verification, and delivery.")
    tsub = p_task.add_subparsers(dest="task_cmd", required=True)

    tc = tsub.add_parser("create")
    tc.add_argument("task_id")
    tc.add_argument("--owner", required=True)
    tc.add_argument("--parent", default="hub")
    tc.add_argument("--level", choices=("first-mate", "second-mate", "crew-mate"), default="crew-mate")
    tc.add_argument("--parent-task")
    tc.add_argument("--contract-file")
    tc.add_argument("--goal")
    tc.add_argument("--done-when", action="append")
    tc.add_argument("--done-cmd", action="append")
    tc.add_argument("--scope", action="append")
    tc.add_argument("--effects", choices=("none", "local", "external"), default="local")
    tc.add_argument("--delivery", choices=("report", "branch", "pr"), default="pr")
    tc.add_argument("--retry-limit", type=int, default=2)
    tc.add_argument("--approval-quote")
    tc.add_argument("--approval-scope")
    tc.add_argument("--approval-source")
    tc.add_argument("--worktree")
    tc.add_argument("--branch")

    tl = tsub.add_parser("launch")
    tl.add_argument("task_id")
    tl.add_argument("--project-id", help="Required when launching a new Crew Mate thread.")
    tl.add_argument("--model")
    tl.add_argument("--runtime-mode", choices=RUNTIME_MODES, default=None)
    tl.add_argument("--branch")
    tl.add_argument("--base-ref", default="HEAD")

    for verb in ("ack", "update", "ask", "blocked", "done", "fail"):
        tv = tsub.add_parser(verb)
        tv.add_argument("task_id")
        tv.add_argument("--body", required=True)
        tv.add_argument("--sender")
        tv.add_argument("--target")
        tv.add_argument("--revision")
        if verb == "ask":
            tv.add_argument("--request-id")
            tv.add_argument("--escalate-to-hub", action="store_true")
        if verb == "done":
            tv.add_argument(
                "--evidence",
                action="append",
                help="Appends an 'Evidence: <proof>' line to the DONE body.",
            )

    ta = tsub.add_parser("answer")
    ta.add_argument("task_id")
    ta.add_argument("--body", required=True)
    ta.add_argument("--request-id")

    tvf = tsub.add_parser("verify")
    tvf.add_argument("task_id")
    tvf.add_argument("--verifier", required=True)
    grp = tvf.add_mutually_exclusive_group()
    grp.add_argument("--passed", action="store_true")
    grp.add_argument("--failed", action="store_true")
    tvf.add_argument("--run-checks", action="store_true")
    tvf.add_argument("--detail", default="")
    tvf.add_argument("--revision", required=True)
    tvf.add_argument("--ref")

    td = tsub.add_parser("deliver")
    td.add_argument("task_id")
    td.add_argument("--summary", required=True)

    tls = tsub.add_parser("list")
    tls.add_argument("--owner")
    tls.add_argument("--state")
    tls.add_argument("--open-only", action="store_true")

    tsh = tsub.add_parser("show")
    tsh.add_argument("task_id")

    p_watch = sub.add_parser("watch", help="Run one deterministic zero-token supervision cycle.")
    p_watch.add_argument("--report-only", action="store_true")
    p_watch.add_argument("--apply", action="store_true")
    p_watch.add_argument("--auto-continue", action="store_true")
    p_watch.add_argument("--auto-plan-switch", action="store_true")
    p_watch.add_argument("--auto-replace", action="store_true")
    p_watch.add_argument("--no-deliver", action="store_true")

    p_rec = sub.add_parser("recover", help="Inspect or run the recovery ladder for one task.")
    p_rec.add_argument("task_id")
    p_rec.add_argument("--apply", action="store_true")
    p_rec.add_argument("--auto-continue", action="store_true")
    p_rec.add_argument("--auto-plan-switch", action="store_true")
    p_rec.add_argument("--auto-replace", action="store_true")

    p_wake = sub.add_parser("wake", help="List or acknowledge queued wakes.")
    wsub = p_wake.add_subparsers(dest="wake_cmd", required=True)
    wl = wsub.add_parser("list")
    wl.add_argument("--role")
    wa = wsub.add_parser("ack")
    wa.add_argument("wake_id")

    p_sched = sub.add_parser("schedule", help="Install, inspect, or remove the repeating watcher schedule (launchd/systemd/cron).")
    ssub = p_sched.add_subparsers(dest="schedule_cmd", required=True)
    si = ssub.add_parser("install")
    si.add_argument("--interval", type=int, default=60)
    si.add_argument("--backend", choices=scheduler.VALID_BACKENDS, default="auto")
    si.add_argument("--apply", action="store_true")
    si.add_argument("--json", action="store_true")
    sst = ssub.add_parser("status")
    sst.add_argument("--backend", choices=scheduler.VALID_BACKENDS, default="auto")
    sst.add_argument("--json", action="store_true")
    srm = ssub.add_parser("remove")
    srm.add_argument("--backend", choices=scheduler.VALID_BACKENDS, default="auto")
    srm.add_argument("--json", action="store_true")

    p_inc = sub.add_parser("incidents", help="Inspect open and cleared watcher incidents.")
    p_inc.add_argument("--open-only", action="store_true")
    p_inc.add_argument("--limit", type=int, default=50)
    p_inc.add_argument("--json", action="store_true")

    p_demo = sub.add_parser("demo", help="Run an offline demo against FakeT3Client (zero tokens).")
    p_demo.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None, *, client: T3Client | None = None) -> int:
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            return cmd_init(args, client=client)
        if args.cmd == "doctor":
            return cmd_doctor(args, client=client)
        if args.cmd == "start":
            return cmd_start(args, client=client)
        if args.cmd == "status":
            return cmd_status(args, client=client)
        if args.cmd == "task":
            return cmd_task(args, client=client)
        if args.cmd == "watch":
            return cmd_watch(args, client=client)
        if args.cmd == "recover":
            return cmd_recover(args, client=client)
        if args.cmd == "wake":
            return cmd_wake(args)
        if args.cmd == "schedule":
            return cmd_schedule(args)
        if args.cmd == "incidents":
            return cmd_incidents(args)
        if args.cmd == "demo":
            return cmd_demo(args)
        return 2
    except (ContractError, LedgerError, ProtocolError, T3Error, ValueError, OSError) as exc:
        print(f"first-mate: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
