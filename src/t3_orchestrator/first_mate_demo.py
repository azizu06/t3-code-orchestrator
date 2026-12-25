"""`first-mate demo`: offline walkthrough on the fake T3 client."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
from typing import Any

from t3_orchestrator.contracts import ContractError, validate_contract
from t3_orchestrator.ledger import TaskLedger
from t3_orchestrator.protocol import build_envelope
from t3_orchestrator.t3_client import FakeT3Client
from t3_orchestrator.watcher import WatchOptions, watch_cycle


def cmd_demo(args: argparse.Namespace) -> int:
    """Zero-config offline demo on FakeT3Client showing hierarchy, recovery, and verification."""
    with tempfile.TemporaryDirectory(prefix="first-mate-demo-") as tmp:
        ledger = TaskLedger(Path(tmp))
        t3 = FakeT3Client()
        proj = t3.ensure_project("/tmp/demo-app", title="demo-app")
        hub = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})
        sm = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})
        roles = {"hub": hub["threadId"], "backend": sm["threadId"]}

        steps: list[dict[str, Any]] = []
        try:
            validate_contract({"goal": "Deploy", "effects": "local", "delivery": "pr"})
        except ContractError as exc:
            steps.append({"step": "contract_gate", "result": f"refused: {exc}"})

        c = {
            "goal": "Fix API pagination",
            "done_when": [{"kind": "command", "value": "pytest tests/test_api.py"}],
            "allowed_scope": ["src/api.py", "tests/test_api.py"],
            "effects": "local",
            "delivery": "pr",
            "retry_limit": 2,
        }
        ledger.create_task(
            task_id="demo-1",
            owner_role="crew-demo-1",
            parent_role="backend",
            level="crew-mate",
            contract=c,
        )
        worker = t3.launch_thread(
            {
                "projectId": proj["projectId"],
                "title": "crew-demo-1",
                "modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol"},
                "workspaceStrategy": {"type": "worktree", "branch": "fm/demo-1"},
                "message": "Fix API pagination",
            }
        )
        ledger.bind_thread(
            "demo-1",
            thread_id=worker["threadId"],
            run_id=worker["runId"],
            worktree_path=worker["worktreePath"],
            branch=worker["branch"],
            provider_instance="codex",
            model="gpt-6.2-sol",
        )
        ledger.record_envelope(
            build_envelope(
                sender="backend", target="crew-demo-1", sender_level=1, target_level=2,
                kind="TASK", task_id="demo-1", body="Fix API pagination",
            )
        )
        ledger.record_envelope(
            build_envelope(
                sender="crew-demo-1", target="backend", sender_level=2, target_level=1,
                kind="ACK", task_id="demo-1", body="On it",
            )
        )
        t3.simulate_run_result(worker["threadId"], "failed", error="429 quota exceeded")
        w = watch_cycle(
            ledger, t3, roles,
            opts=WatchOptions(report_only=False, auto_continue=True, auto_plan_switch=True),
        )
        steps.append(
            {
                "step": "quota_failover",
                "action": w["actions"][0]["action"],
                "new_model": w["actions"][0]["model_selection"],
                "worktree_preserved": ledger.get_task("demo-1")["worktree_path"],
            }
        )

        t3.simulate_run_result(worker["threadId"], "completed")
        done_demo = build_envelope(
            sender="crew-demo-1", target="backend", sender_level=2, target_level=1,
            kind="DONE", task_id="demo-1", body="Fixed pagination.\nEvidence: pytest 14 passed",
        )
        ledger.record_envelope(done_demo)
        ledger.verify_task(
            "demo-1",
            verifier_role="backend",
            checks_passed=True,
            detail="pytest green",
            report_revision=done_demo.client_request_id,
        )
        delivered = ledger.deliver_task("demo-1", summary="Pagination fixed and verified.")
        steps.append({"step": "verify_and_deliver", "final_state": delivered["state"]})

        if args.json:
            print(json.dumps({"ok": True, "mode": "fake-t3-demo", "steps": steps}, indent=2))
        else:
            print("First Mate offline demo (FakeT3Client, zero tokens spent):")
            print(f"  1. Contract gate:  {steps[0]['result']}")
            print(
                f"  2. Quota recovery: {steps[1]['action']} -> "
                f"{steps[1]['new_model']['instanceId']}/{steps[1]['new_model']['model']} "
                f"(worktree preserved: {steps[1]['worktree_preserved']})"
            )
            print(f"  3. Verification:   reported -> verified -> {steps[2]['final_state']}")
        return 0
