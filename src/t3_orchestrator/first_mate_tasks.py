"""`first-mate task`: contract creation, launch, reporting and verification."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from typing import Any

from t3_orchestrator.config import hierarchy_path
from t3_orchestrator.contracts import validate_contract
from t3_orchestrator.first_mate_config import (
    DEFAULT_RUNTIME_MODE,
    _is_thread_live,
    _load_hierarchy_strict,
    _resolve_role_file,
    _safe_load_hierarchy,
    load_first_mate_config,
    off_switch_path,
)
from t3_orchestrator.first_mate_init import _pick_default_selection
from t3_orchestrator.ledger import LedgerError, TaskLedger, default_ledger_root
from t3_orchestrator.protocol import build_envelope
from t3_orchestrator.t3_client import McpT3Client, T3Client
from t3_orchestrator.watcher import climb_question, route_answer


def _run_done_when_checks(contract: dict[str, Any], cwd: Path | None) -> tuple[bool, bool, int, str]:
    results: list[str] = []
    all_ok = True
    has_manual = False
    exec_count = 0
    for check in contract.get("done_when") or []:
        kind = check.get("kind")
        val = check.get("value", "")
        if kind == "command":
            exec_count += 1
            try:
                proc = subprocess.run(val, shell=True, cwd=cwd, capture_output=True, text=True, timeout=120)
                ok = proc.returncode == 0
                results.append(f"cmd `{val}` -> exit {proc.returncode}")
            except subprocess.TimeoutExpired:
                ok = False
                results.append(f"cmd `{val}` -> timed out after 120s")
            all_ok = all_ok and ok
        elif kind == "file":
            exec_count += 1
            target = (cwd / val) if (cwd and not Path(val).is_absolute()) else Path(val)
            ok = target.exists()
            all_ok = all_ok and ok
            results.append(f"file `{val}` -> {'exists' if ok else 'missing'}")
        else:
            has_manual = True
            results.append(f"{kind} `{val}` -> manual")
    return all_ok, has_manual, exec_count, "; ".join(results) or "no executable checks"


def _format_task_message(task: dict[str, Any], contract: Any, *, attempt_request_id: str) -> str:
    task_id = task["task_id"]
    role_file = _resolve_role_file(str(task["level"]))
    lines = [
        f"[{task['parent_role']}] TASK: [id={task_id}] {contract.goal}",
        f"Attempt-ID: {attempt_request_id}",
        f"Role contract: {role_file} (read and follow first)",
        f"Allowed scope: {', '.join(contract.allowed_scope)}",
        f"Effects: {contract.effects} | Delivery: {contract.delivery} | Retry limit: {contract.retry_limit}",
        f"Done when: {', '.join(f'{x.kind}: {x.value}' for x in contract.done_when)}",
    ]
    if contract.approval_quote is not None:
        lines.append(f"Approval quote: {contract.approval_quote.quote}")
        lines.append(f"Approval scope: {contract.approval_quote.scope}")
        if contract.approval_quote.source_message_id:
            lines.append(f"Approval source: {contract.approval_quote.source_message_id}")
    lines.extend(
        [
            "Report commands:",
            f'  ACK:     first-mate task ack {task_id} --body "<starting note>"',
            f'  UPDATE:  first-mate task update {task_id} --body "<progress>"',
            f'  ASK:     first-mate task ask {task_id} --body "<question and recommendation>"',
            f'  BLOCKED: first-mate task blocked {task_id} --body "<error and recommendation>"',
            f'  DONE:    first-mate task done {task_id} --body "<summary>" --evidence "<proof>"',
        ]
    )
    return "\n".join(lines)


def cmd_task(args: argparse.Namespace, client: T3Client | None = None) -> int:
    ledger = TaskLedger(default_ledger_root())
    sub = args.task_cmd

    if sub == "create":
        if args.contract_file:
            raw_contract = json.loads(Path(args.contract_file).read_text(encoding="utf-8"))
        else:
            done_when = [{"kind": "command", "value": c} for c in (args.done_cmd or [])] + [
                {"kind": "assertion", "value": a} for a in (args.done_when or [])
            ]
            raw_contract = {
                "goal": args.goal or "",
                "done_when": done_when,
                "allowed_scope": args.scope or [],
                "effects": args.effects,
                "delivery": args.delivery,
                "retry_limit": args.retry_limit,
            }
            if args.approval_quote:
                raw_contract["approval_quote"] = {
                    "quote": args.approval_quote,
                    "scope": args.approval_scope or "",
                    "source_message_id": args.approval_source,
                }
        task = ledger.create_task(
            task_id=args.task_id,
            owner_role=args.owner,
            parent_role=args.parent,
            level=args.level,
            contract=raw_contract,
            parent_task_id=args.parent_task,
            worktree_path=args.worktree,
            branch=args.branch,
        )
        print(json.dumps(task, indent=2))
        return 0

    if sub == "launch":
        if off_switch_path().exists():
            raise ValueError(
                f"off switch is active ({off_switch_path()}); remove it before launching or assigning tasks"
            )
        cfg = load_first_mate_config(strict=True)
        opt_ins = cfg.get("opt_ins") or {}
        t3 = client or McpT3Client()
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        c = validate_contract(task["contract"], depth=int(task["depth"]))

        if task["level"] == "second-mate":
            ids, _, _ = _load_hierarchy_strict(allow_missing=False)
            bound_tid = ids.get(task["owner_role"])
            if not bound_tid:
                raise ValueError(
                    f"Second Mate role {task['owner_role']!r} is not bound in {hierarchy_path()}; "
                    "run `first-mate init --apply --create-threads`"
                )
            if not _is_thread_live(t3, bound_tid):
                raise ValueError(
                    f"bound thread {bound_tid!r} for role {task['owner_role']!r} is not live in T3; "
                    "run `first-mate init --apply --create-threads`"
                )
            attempt = ledger.reserve_attempt(
                args.task_id,
                "launch",
                allow_initial_launch=True,
            )
            msg = _format_task_message(task, c, attempt_request_id=attempt["request_id"])
            sent = t3.send_message(
                bound_tid,
                msg,
                mode="auto",
                client_request_id=attempt["request_id"],
            )
            ledger.bind_thread(
                args.task_id,
                thread_id=bound_tid,
                run_id=sent.get("runId"),
                worktree_path=task.get("worktree_path"),
                branch=task.get("branch"),
            )
            ledger.finish_attempt(
                args.task_id,
                attempt["attempt_no"],
                "started",
                run_id=sent.get("runId"),
                thread_id=bound_tid,
            )
            env = build_envelope(
                sender=task["parent_role"],
                target=task["owner_role"],
                sender_level=max(0, int(task["depth"]) - 1),
                target_level=int(task["depth"]),
                kind="TASK",
                task_id=args.task_id,
                body=c.goal,
                strict_adjacent=(int(task["depth"]) - max(0, int(task["depth"]) - 1) == 1),
            )
            updated = ledger.record_envelope(env)
            print(json.dumps({"task": updated, "assigned": {"threadId": bound_tid, **sent}}, indent=2))
            return 0

        if not opt_ins.get("create_threads"):
            raise ValueError(
                "creating worker threads is disabled in first-mate.json (opt_ins.create_threads=false); "
                "enable it with `first-mate init --apply --create-threads`"
            )
        project_id = args.project_id or cfg.get("project_id")
        if not project_id:
            if cfg.get("project_root"):
                proj = t3.ensure_project(str(cfg["project_root"]), title=Path(str(cfg["project_root"])).name)
                project_id = proj.get("projectId")
        if not project_id:
            raise ValueError(
                "--project-id is required when launching a new Crew Mate thread (or set project_root via `first-mate init --apply`)"
            )
        selection = _pick_default_selection(t3, args.model or cfg.get("default_model"), brief=c.goal)
        runtime_mode = args.runtime_mode or cfg.get("runtime_mode") or DEFAULT_RUNTIME_MODE
        branch = args.branch or task.get("branch")
        ws: dict[str, Any]
        if task.get("worktree_path"):
            ws = {"type": "existing_worktree", "worktreePath": task["worktree_path"]}
        elif branch:
            ws = {"type": "worktree", "branch": branch, "baseRef": args.base_ref, "startFromOrigin": False}
        else:
            ws = {"type": "root"}
        placeholder = _format_task_message(task, c, attempt_request_id="pending")
        attempt, payload = ledger.prepare_worker_launch(
            args.task_id,
            project_id=project_id,
            model_selection=selection,
            message=placeholder,
            workspace_strategy=ws,
            runtime_mode=runtime_mode,
        )
        payload["message"] = _format_task_message(task, c, attempt_request_id=attempt["request_id"])
        launched = t3.launch_thread(payload)
        ledger.bind_thread(
            args.task_id,
            thread_id=launched["threadId"],
            run_id=launched.get("runId"),
            worktree_path=task.get("worktree_path") or launched.get("worktreePath"),
            branch=branch or launched.get("branch"),
            provider_instance=selection["instanceId"],
            model=selection["model"],
        )
        ledger.finish_attempt(
            args.task_id,
            attempt["attempt_no"],
            "started",
            run_id=launched.get("runId"),
            thread_id=launched["threadId"],
        )
        env = build_envelope(
            sender=task["parent_role"],
            target=task["owner_role"],
            sender_level=max(0, int(task["depth"]) - 1),
            target_level=int(task["depth"]),
            kind="TASK",
            task_id=args.task_id,
            body=c.goal,
            strict_adjacent=(int(task["depth"]) - max(0, int(task["depth"]) - 1) == 1),
        )
        updated = ledger.record_envelope(env)
        print(json.dumps({"task": updated, "launch": launched}, indent=2))
        return 0

    if sub in ("ack", "update", "ask", "blocked", "done", "fail"):
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        kind = "FAILED" if sub == "fail" else sub.upper()
        if sub == "ask":
            res = climb_question(
                ledger,
                task_id=args.task_id,
                question=args.body,
                request_id=args.request_id,
                escalate_to_hub=bool(args.escalate_to_hub),
            )
            print(json.dumps(res, indent=2))
            return 0
        body_text = args.body
        if sub == "done" and getattr(args, "evidence", None):
            ev_lines = [f"Evidence: {e.strip()}" for e in args.evidence if str(e).strip()]
            if ev_lines:
                body_text = f"{body_text.rstrip()}\n" + "\n".join(ev_lines)
        env = build_envelope(
            sender=args.sender or task["owner_role"],
            target=args.target or task["parent_role"],
            sender_level=int(task["depth"]),
            target_level=max(0, int(task["depth"]) - 1),
            kind=kind,
            task_id=args.task_id,
            body=body_text,
            revision=args.revision,
            strict_adjacent=(int(task["depth"]) - max(0, int(task["depth"]) - 1) == 1),
        )
        updated = ledger.record_envelope(env)
        if sub == "done":
            report_rev = (updated.get("evidence") or {}).get("report_revision") or env.client_request_id
            parent_role = task["parent_role"]
            wake_msg = (
                f"[{task['owner_role']}] DONE: [id={args.task_id}] {body_text}\n"
                f"Verify: first-mate task verify {args.task_id} --verifier {parent_role} "
                f'--revision {report_rev} --passed --detail "<what you checked>"'
            )
            ledger.enqueue_wake(
                target_role=parent_role,
                incident_key=f"report-ready:{args.task_id}:{report_rev}",
                kind="report_ready",
                payload={
                    "task_id": args.task_id,
                    "owner": task["owner_role"],
                    "report_revision": report_rev,
                    "message": wake_msg,
                },
                task_id=args.task_id,
            )
        elif sub in ("blocked", "fail"):
            parent_role = task["parent_role"]
            ledger.enqueue_wake(
                target_role=parent_role,
                incident_key=f"blocked-report:{args.task_id}:{env.client_request_id}",
                kind="task_blocked",
                payload={
                    "task_id": args.task_id,
                    "owner": task["owner_role"],
                    "message": env.message,
                },
                task_id=args.task_id,
            )
        print(json.dumps(updated, indent=2))
        return 0

    if sub == "answer":
        if off_switch_path().exists():
            raise ValueError(
                f"off switch is active ({off_switch_path()}); remove it before routing answers"
            )
        t3 = client or McpT3Client()
        ids, _, _ = _safe_load_hierarchy()
        res = route_answer(
            ledger,
            t3,
            task_id=args.task_id,
            answer=args.body,
            request_id=args.request_id,
            role_threads=ids,
        )
        print(json.dumps(res, indent=2))
        return 0

    if sub == "verify":
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        if not (args.passed or args.failed or args.run_checks):
            raise ValueError("pass --passed, --failed, or --run-checks")
        detail = args.detail or ""
        if args.run_checks:
            cwd = Path(task["worktree_path"]) if task.get("worktree_path") else None
            exec_ok, has_manual, exec_count, check_summary = _run_done_when_checks(task["contract"], cwd)
            detail = f"{detail}; {check_summary}".strip("; ") if detail else check_summary
            if args.failed:
                passed = False
            elif has_manual or exec_count == 0:
                if not args.passed:
                    raise ValueError(
                        "contract includes manual done_when checks; pass --passed or --failed explicitly"
                    )
                passed = bool(exec_ok)
            else:
                passed = bool(exec_ok)
        else:
            passed = bool(args.passed) and not bool(args.failed)
        updated = ledger.verify_task(
            args.task_id,
            verifier_role=args.verifier,
            checks_passed=bool(passed),
            detail=detail,
            report_revision=args.revision,
            evidence_ref=args.ref,
        )
        print(json.dumps(updated, indent=2))
        return 0 if updated["state"] == "verified" else 1

    if sub == "deliver":
        updated = ledger.deliver_task(args.task_id, summary=args.summary)
        print(json.dumps(updated, indent=2))
        return 0

    if sub == "list":
        tasks = ledger.list_tasks(
            owner_role=args.owner,
            state=args.state,
            include_terminal=not args.open_only,
        )
        print(json.dumps(tasks, indent=2))
        return 0

    if sub == "show":
        task = ledger.get_task(args.task_id)
        if task is None:
            raise LedgerError(f"unknown task {args.task_id!r}")
        out = {
            "task": task,
            "attempts": ledger.list_attempts(args.task_id),
            "envelopes": ledger.list_envelopes(args.task_id),
        }
        print(json.dumps(out, indent=2))
        return 0

    raise ValueError(f"unknown task subcommand {sub!r}")
