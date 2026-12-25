"""`first-mate start` and `first-mate status`: ledger and live thread summaries."""
from __future__ import annotations

import argparse
import json
import sqlite3
from typing import Any

from t3_orchestrator import live_work, scheduler
from t3_orchestrator.first_mate_config import (
    ROLES_SOURCE_DIR,
    _safe_load_hierarchy,
    installed_roles_dir,
    load_first_mate_config,
    off_switch_path,
)
from t3_orchestrator.first_mate_doctor import _describe_roles, _unroutable_roles
from t3_orchestrator.first_mate_quota import plan_quota_rows
from t3_orchestrator.plan_quota import display_reset
from t3_orchestrator.ledger import TaskLedger, default_ledger_root
from t3_orchestrator.t3_client import McpT3Client, T3Client, T3Error


def _live_work() -> tuple[dict[str, Any] | None, str]:
    try:
        live = live_work.read()
        return live, "" if live else "no local T3 database"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as exc:
        return None, f"local T3 database unreadable ({type(exc).__name__})"


def _print_live(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        kind = f"crew of {row['role']}" if row["crew"] else row["role"]
        error = f" error={row['error']}" if row["error"] else ""
        print(f"  - {row['title']} [{row['run_status']}] {kind} model={row['model'] or '-'}{error}")


def _reconcile_live_threads(
    tasks: list[dict[str, Any]], client: T3Client | None, offline: bool
) -> tuple[str, dict[str, dict[str, Any]]]:
    if offline:
        return "offline", {}
    t3 = client or McpT3Client()
    live: dict[str, dict[str, Any]] = {}
    try:
        t3.status()
    except T3Error as exc:
        return f"unknown ({exc})", {}
    for task in tasks:
        tid = task.get("thread_id")
        if not tid:
            continue
        try:
            snap = t3.read_thread(tid, limit=8, run_limit=2)
            pending = t3.pending_requests(tid)
            thread = snap.get("thread") or {}
            live[task["task_id"]] = {
                "status": thread.get("status"),
                "active_run_id": thread.get("activeRunId"),
                "provider": thread.get("providerInstanceId"),
                "model": thread.get("model"),
                "questions": pending.get("questions") or [],
                "approval_count": int(pending.get("approvalCount") or 0),
            }
        except T3Error:
            live[task["task_id"]] = {"status": "unknown"}
    return "reachable", live


def cmd_start(args: argparse.Namespace, client: T3Client | None = None) -> int:
    role = args.role or "hub"
    ledger = TaskLedger(default_ledger_root())
    cfg = load_first_mate_config()
    ids, _, _ = _safe_load_hierarchy()
    all_open = ledger.list_tasks(include_terminal=False)
    if role == "hub":
        scoped = all_open
    else:
        scoped = [t for t in all_open if t["owner_role"] == role or t["parent_role"] == role]

    t3_state, live_map = _reconcile_live_threads(scoped, client, args.offline)
    wakes = ledger.pending_wakes(target_role=role)
    incidents = [
        inc for inc in ledger.open_incidents()
        if role == "hub" or any(t["task_id"] == inc.get("task_id") for t in scoped)
    ]
    role_file = installed_roles_dir() / (
        "first-mate.md" if role == "hub" else "second-mate.md"
    )
    if not role_file.is_file():
        role_file = ROLES_SOURCE_DIR / role_file.name

    open_questions: list[dict[str, Any]] = []
    for t in scoped:
        if t["state"] != "question":
            continue
        q_text = ""
        q_req = t.get("pending_request_id")
        live_qs = (live_map.get(t["task_id"]) or {}).get("questions") or []
        if live_qs:
            q_text = str(live_qs[0].get("question") or live_qs[0].get("prompt") or live_qs[0].get("text") or "")
            q_req = q_req or live_qs[0].get("requestId")
        if not q_text:
            for env in reversed(ledger.list_envelopes(t["task_id"])):
                if env.get("kind") == "ASK":
                    q_text = str(env.get("body") or "")
                    break
        enriched = dict(t)
        enriched["question_text"] = q_text
        enriched["question_request_id"] = q_req
        open_questions.append(enriched)
    unread_reports = [t for t in scoped if t["state"] == "reported"]
    blocked_or_failed = [t for t in scoped if t["state"] in ("blocked", "failed")]
    active_tasks = [t for t in scoped if t["state"] in ("pending", "assigned", "active", "verified")]

    bound_second_mates = sorted(r for r in ids if r != "hub")
    digest = {
        "role": role,
        "role_file": str(role_file),
        "project_root": cfg.get("project_root"),
        "project_id": cfg.get("project_id"),
        "bound_roles": sorted(ids.keys()),
        "second_mates": bound_second_mates,
        "t3_state": t3_state,
        "open_tasks": scoped,
        "open_questions": open_questions,
        "unread_reports": unread_reports,
        "blocked_or_failed": blocked_or_failed,
        "unresolved_incidents": incidents,
        "queued_wakes": wakes,
        "live": live_map,
    }
    if args.json:
        print(json.dumps(digest, indent=2))
        return 0

    print(f"# First Mate Session Start ({role})")
    print(f"Role contract: {role_file}")
    if cfg.get("project_root"):
        print(f"Project root:  {cfg['project_root']}")
    if ids:
        print(f"Bound roles:   {', '.join(sorted(ids.keys()))}")
    print(f"T3 server:     {t3_state}")
    print("")
    print(f"## Open tasks ({len(scoped)})")
    if not scoped:
        print("  (none)")
    for t in active_tasks + open_questions + unread_reports + blocked_or_failed:
        live_info = live_map.get(t["task_id"], {})
        live_s = f" live={live_info.get('status')}" if live_info else ""
        print(
            f"  - {t['task_id']} [{t['state']}] owner={t['owner_role']} parent={t['parent_role']}"
            f" attempts={t['attempts']}/{t['max_retries']}{live_s}"
        )
    if unread_reports:
        print(f"\n## Unread reports awaiting verification ({len(unread_reports)})")
        for t in unread_reports:
            ev = t.get("evidence") or {}
            rev = ev.get("report_revision") or "<rev>"
            summary = ev.get("report_summary") or ""
            if summary:
                print(f"  - {t['task_id']} (owner={t['owner_role']}): {summary}")
            print(
                f"    verify: first-mate task verify {t['task_id']}"
                f" --verifier {role} --revision {rev} --passed|--failed --detail \"<what you checked>\""
            )
    if open_questions:
        print(f"\n## Open questions ({len(open_questions)})")
        for t in open_questions:
            req_s = f" request={t['question_request_id']}" if t.get("question_request_id") else ""
            q_s = f" — {t['question_text']}" if t.get("question_text") else ""
            print(f"  - {t['task_id']}: ask_path={t.get('ask_path')}{req_s}{q_s}")
    if incidents:
        print(f"\n## Unresolved incidents ({len(incidents)})")
        for inc in incidents:
            print(f"  - {inc['incident_key']}: {inc['detail']}")
    print(f"\n## Queued wakes ({len(wakes)})")
    if not wakes:
        print("  (none)")
    for w in wakes:
        print(f"  - {w['wake_id']} [{w['kind']}] task={w.get('task_id') or '-'}")
        print(f"    ack after handling: first-mate wake ack {w['wake_id']}")
    return 0


def cmd_status(args: argparse.Namespace, client: T3Client | None = None) -> int:
    ledger = TaskLedger(default_ledger_root())
    cfg = load_first_mate_config()
    tasks = ledger.list_tasks(include_terminal=False)
    t3_state, live_map = _reconcile_live_threads(tasks, client, args.offline)
    wakes = ledger.pending_wakes()
    incidents = ledger.open_incidents()
    plan_rows = plan_quota_rows()

    waiting_person = [
        t for t in tasks
        if t["state"] in ("question", "verified")
        or (live_map.get(t["task_id"], {}).get("approval_count", 0) > 0)
    ]
    failed = [t for t in tasks if t["state"] in ("failed", "blocked")]
    running = [t for t in tasks if t["state"] in ("pending", "assigned", "active", "reported")]
    live, live_gap = _live_work()
    bound = {t["thread_id"] for t in tasks if t.get("thread_id")}
    threads: dict[str, list[dict[str, Any]]] = {"waiting": [], "running": [], "failed": []}
    for row in live["threads"] if live else []:
        if row["thread_id"] not in bound:
            threads[row["state"]].append(row)
    parallel = live_work.parallelism(tasks, live)
    unroutable = _unroutable_roles()

    opt_ins = cfg.get("opt_ins") or {}
    enabled_opt_ins = [k for k, v in opt_ins.items() if v is True]
    off_active = off_switch_path().exists()
    if off_active:
        automation_mode = "paused"
        status_flag = "PAUSED (off switch active)"
    elif not enabled_opt_ins:
        automation_mode = "off"
        status_flag = "OFF (all opt-ins disabled)"
    else:
        automation_mode = "on"
        status_flag = f"ON ({', '.join(enabled_opt_ins)})"
    sched = scheduler.schedule_status()

    payload = {
        "t3_state": t3_state,
        "off_switch_active": off_active,
        "automation_mode": automation_mode,
        "enabled_opt_ins": enabled_opt_ins,
        "schedule": sched,
        "opt_ins": opt_ins,
        "waiting_on_person": waiting_person,
        "running": running,
        "failed_or_blocked": failed,
        "threads": threads,
        "threads_unread": live_gap,
        "parallelism": parallel,
        "failover_unroutable": unroutable,
        "pending_wakes": len(wakes),
        "open_incidents": len(incidents),
        "live": live_map,
        "plans": plan_rows,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    sched_label = f"{sched['backend']} ({'loaded' if sched['loaded'] else 'installed'})" if sched["installed"] else "not installed"
    print(f"First Mate Status | T3: {t3_state} | Automation: {status_flag} | Schedule: {sched_label} | Wakes: {len(wakes)} | Incidents: {len(incidents)}")
    print("Plans:")
    for row in plan_rows:
        percent = "unknown" if row["percent"] is None else f"{row['percent']:g}%"
        reset = display_reset(row["reset"])
        if row["stale"]:
            state_note = " (stale)"
        elif row["reused"]:
            state_note = " (reused cache)"
        elif row["state"] != "fresh":
            state_note = f" ({row['state']})"
        else:
            state_note = ""
        print(f"  - {row['plan']}: {percent} reset {reset}{state_note}")
    detail = f" ({parallel['detail']})" if parallel["detail"] else ""
    print(
        f"Parallelism: {parallel['running_crew']} Crew Mates running | {len(parallel['ready'])} ready, not dispatched"
        f" | limited by: {parallel['limiting_factor']}{detail}"
    )
    if unroutable:
        print(f"Failover cannot route: {_describe_roles(unroutable)}")
    if live_gap:
        print(f"T3 threads outside the ledger: not shown, {live_gap}")
    print("")
    print(f"Waiting on person ({len(waiting_person) + len(threads['waiting'])}):")
    if not waiting_person and not threads["waiting"]:
        print("  none")
    for t in waiting_person:
        print(f"  - {t['task_id']} [{t['state']}] owner={t['owner_role']}: {t['contract']['goal']}")
    _print_live(threads["waiting"])
    print(f"\nIn flight ({len(running) + len(threads['running'])}):")
    if not running and not threads["running"]:
        print("  none")
    for t in running:
        live = live_map.get(t["task_id"], {})
        model = live.get("model") or t.get("model") or "-"
        print(f"  - {t['task_id']} [{t['state']}] owner={t['owner_role']} model={model}")
    _print_live(threads["running"])
    print(f"\nFailed / Blocked ({len(failed) + len(threads['failed'])}):")
    if not failed and not threads["failed"]:
        print("  none")
    for t in failed:
        print(
            f"  - {t['task_id']} [{t['state']}] attempts={t['attempts']}/{t['max_retries']}"
            f" error={t.get('last_error_class') or '-'}"
        )
    _print_live(threads["failed"])
    return 0
