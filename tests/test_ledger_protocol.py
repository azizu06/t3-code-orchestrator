"""Tests for task contracts, unified SQLite task ledger, and multi-leg protocol."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest

from t3_orchestrator import handoffs
from t3_orchestrator.contracts import ContractError, validate_contract
from t3_orchestrator.ledger import LedgerError, TaskLedger
from t3_orchestrator.protocol import ProtocolError, build_envelope, parse_envelope


def sample_contract(**overrides):
    base = {
        "goal": "Implement health endpoint",
        "done_when": [{"kind": "command", "value": "python3 -m unittest"}],
        "allowed_scope": ["src/", "tests/"],
        "effects": "local",
        "delivery": "pr",
        "retry_limit": 2,
    }
    base.update(overrides)
    return base


class ContractTests(unittest.TestCase):
    def test_valid_contract_and_external_no_auto_restart(self):
        c = validate_contract(sample_contract(), depth=2)
        self.assertTrue(c.allows_auto_restart())
        ext = validate_contract(sample_contract(effects="external", retry_limit=2), depth=2)
        self.assertFalse(ext.allows_auto_restart())

    def test_missing_required_fields_refused(self):
        with self.assertRaises(ContractError):
            validate_contract(sample_contract(goal="   "))
        with self.assertRaises(ContractError):
            validate_contract(sample_contract(done_when=[]))
        with self.assertRaises(ContractError):
            validate_contract(sample_contract(effects="unknown"))
        with self.assertRaises(ContractError):
            validate_contract(sample_contract(delivery="email"))
        with self.assertRaises(ContractError):
            validate_contract(sample_contract(allowed_scope=[]))

    def test_depth_cap_forbids_crew_spawning_workers(self):
        validate_contract(sample_contract(), depth=0)
        validate_contract(sample_contract(), depth=1)
        validate_contract(sample_contract(), depth=2)
        with self.assertRaises(ContractError):
            validate_contract(sample_contract(), depth=3)

    def test_approval_quote_validation(self):
        c = validate_contract(
            sample_contract(
                effects="external",
                approval_quote={"quote": "Deploy v2", "scope": "deploy v2 only", "source_message_id": "m1"},
            )
        )
        self.assertEqual(c.approval_quote.scope, "deploy v2 only")
        with self.assertRaises(ContractError):
            validate_contract(sample_contract(approval_quote={"quote": "", "scope": "x"}))


class ProtocolTests(unittest.TestCase):
    def test_one_level_only_and_crew_never_addresses_person(self):
        env = build_envelope(
            sender="backend",
            target="crew-1",
            sender_level=1,
            target_level=2,
            kind="TASK",
            task_id="task-1",
            body="Build API",
        )
        parsed = parse_envelope(env.message)
        self.assertEqual(parsed["kind"], "TASK")
        self.assertEqual(parsed["task_id"], "task-1")

        with self.assertRaises(ProtocolError):
            build_envelope(
                sender="crew-1",
                target="person",
                sender_level=2,
                target_level=0,
                kind="UPDATE",
                task_id="task-1",
                body="Hi human",
                strict_adjacent=False,
            )
        with self.assertRaises(ProtocolError):
            build_envelope(
                sender="crew-1",
                target="hub",
                sender_level=2,
                target_level=0,
                kind="DONE",
                task_id="task-1",
                body="Done.\nEvidence: tests pass",
                strict_adjacent=True,
            )
        with self.assertRaises(ProtocolError):
            build_envelope(
                sender="crew-1",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="TASK",
                task_id="task-1",
                body="Wrong direction",
            )

    def test_done_requires_evidence_and_all_eight_verbs_supported(self):
        with self.assertRaises(ProtocolError):
            build_envelope(
                sender="crew-1",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="DONE",
                task_id="task-1",
                body="Finished.\nEvidence:\nordinary next line",
            )
        for kind in ("ACK", "UPDATE", "ASK", "BLOCKED", "FAILED"):
            env = build_envelope(
                sender="crew-1",
                target="backend",
                sender_level=2,
                target_level=1,
                kind=kind,
                task_id="task-1",
                body=f"body for {kind}",
            )
            self.assertEqual(parse_envelope(env.message)["kind"], kind)


class LedgerTests(unittest.TestCase):
    def test_migrates_existing_handoffs_sqlite_and_enforces_mode_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_env = {
                "threadId": "mcp:launch:1111",
                "clientRequestId": "mate-legacy-1",
                "message": "[hub] TASK: [id=old-1] Legacy work",
            }
            handoffs.reserve(root, "old-1", "hub", "backend", "TASK", None, legacy_env)

            ledger = TaskLedger(root)
            mode = stat.S_IMODE(os.stat(ledger.db_path).st_mode)
            self.assertEqual(mode, 0o600)

            conn = sqlite3.connect(ledger.db_path)
            try:
                count = conn.execute("SELECT COUNT(*) FROM intents WHERE task='old-1'").fetchone()[0]
                self.assertEqual(count, 1)
            finally:
                conn.close()

    def test_hierarchy_depth_cap_and_full_lifecycle_verification_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = TaskLedger(Path(tmp))
            parent = ledger.create_task(
                task_id="feat-1",
                owner_role="backend",
                parent_role="hub",
                level="second-mate",
                contract=sample_contract(),
            )
            self.assertEqual(parent["depth"], 1)

            child = ledger.create_task(
                task_id="feat-1-worker",
                parent_task_id="feat-1",
                owner_role="crew-feat-1",
                parent_role="backend",
                level="crew-mate",
                contract=sample_contract(),
            )
            self.assertEqual(child["depth"], 2)

            with self.assertRaises(LedgerError):
                ledger.create_task(
                    task_id="feat-1-grandchild",
                    parent_task_id="feat-1-worker",
                    owner_role="crew-sub",
                    parent_role="crew-feat-1",
                    level="crew-mate",
                    contract=sample_contract(),
                )

            # Envelopes advance state cleanly
            ledger.record_envelope(
                build_envelope(
                    sender="backend",
                    target="crew-feat-1",
                    sender_level=1,
                    target_level=2,
                    kind="TASK",
                    task_id="feat-1-worker",
                    body="Build endpoint",
                )
            )
            self.assertEqual(ledger.get_task("feat-1-worker")["state"], "assigned")

            ledger.record_envelope(
                build_envelope(
                    sender="crew-feat-1",
                    target="backend",
                    sender_level=2,
                    target_level=1,
                    kind="ACK",
                    task_id="feat-1-worker",
                    body="Started",
                )
            )
            self.assertEqual(ledger.get_task("feat-1-worker")["state"], "active")

            done1 = build_envelope(
                sender="crew-feat-1",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="DONE",
                task_id="feat-1-worker",
                body="Endpoint ready.\nEvidence: unittest passed",
            )
            ledger.record_envelope(done1)
            self.assertEqual(ledger.get_task("feat-1-worker")["state"], "reported")

            # Cannot deliver while only reported
            with self.assertRaises(LedgerError):
                ledger.deliver_task("feat-1-worker", summary="Shipped")

            # Failing verification blocks delivery
            failed_ver = ledger.verify_task(
                "feat-1-worker",
                verifier_role="backend",
                checks_passed=False,
                detail="integration test failed",
                report_revision=done1.client_request_id,
            )
            self.assertEqual(failed_ver["state"], "failed")
            with self.assertRaises(LedgerError):
                ledger.deliver_task("feat-1-worker", summary="Shipped")

            # Re-report and pass verification -> stale revision refused, exact revision passes
            done2 = build_envelope(
                sender="crew-feat-1",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="DONE",
                task_id="feat-1-worker",
                body="Fixed test.\nEvidence: commit abc999 unittest passed",
                revision=2,
            )
            ledger.record_envelope(done2)
            with self.assertRaises(LedgerError):
                ledger.verify_task(
                    "feat-1-worker",
                    verifier_role="backend",
                    checks_passed=True,
                    detail="checked old report",
                    report_revision=done1.client_request_id,
                )
            verified = ledger.verify_task(
                "feat-1-worker",
                verifier_role="backend",
                checks_passed=True,
                detail="ran unittest, green",
                report_revision=done2.client_request_id,
                evidence_ref="abc999",
            )
            self.assertEqual(verified["state"], "verified")

            delivered = ledger.deliver_task("feat-1-worker", summary="Endpoint merged and verified.")
            self.assertEqual(delivered["state"], "delivered")
            with self.assertRaises(LedgerError):
                ledger.set_state("feat-1-worker", "active")

    def test_attempts_wakes_and_incidents_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = TaskLedger(Path(tmp))
            ledger.create_task(
                task_id="t-1",
                owner_role="crew-1",
                parent_role="backend",
                level="crew-mate",
                contract=sample_contract(),
            )
            a1 = ledger.reserve_attempt("t-1", "continue", provider_instance="codex", model="gpt-6.2-sol")
            a1_again = ledger.reserve_attempt("t-1", "continue")
            self.assertEqual(a1["request_id"], a1_again["request_id"])
            self.assertEqual(a1["attempt_no"], 1)
            with self.assertRaises(LedgerError):
                ledger.reserve_attempt("t-1", "replace")
            ledger.finish_attempt("t-1", 1, "completed", run_id="run-1")
            a2 = ledger.reserve_attempt("t-1", "switch_plan", provider_instance="claudeAgent")
            self.assertEqual(a2["attempt_no"], 2)
            self.assertNotEqual(a1["request_id"], a2["request_id"])

            w1, created1 = ledger.enqueue_wake(
                target_role="backend",
                incident_key="fail:t-1:run-1",
                kind="worker_failed",
                payload={"task_id": "t-1"},
                task_id="t-1",
            )
            w2, created2 = ledger.enqueue_wake(
                target_role="backend",
                incident_key="fail:t-1:run-1",
                kind="worker_failed",
                payload={"task_id": "t-1"},
                task_id="t-1",
            )
            self.assertTrue(created1)
            self.assertFalse(created2)
            self.assertEqual(w1["client_request_id"], w2["client_request_id"])
            ledger.mark_wake_sent(w1["wake_id"])
            self.assertEqual(len(ledger.pending_wakes(target_role="backend")), 1)
            ledger.ack_wake(w1["wake_id"])
            self.assertEqual(len(ledger.pending_wakes(target_role="backend")), 0)

    def test_review_regressions_participants_self_verify_ask_hops_retries_and_concurrency(self):
        import concurrent.futures

        with tempfile.TemporaryDirectory() as tmp:
            ledger = TaskLedger(Path(tmp))
            ledger.create_task(
                task_id="rev-1",
                owner_role="crew-1",
                parent_role="backend",
                level="crew-mate",
                contract=sample_contract(retry_limit=0),
            )
            # 1. Unrelated sender DONE refused; self-verification refused
            unrelated = build_envelope(
                sender="crew-other",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="DONE",
                task_id="rev-1",
                body="Done.\nEvidence: fake",
            )
            with self.assertRaises(LedgerError):
                ledger.record_envelope(unrelated)

            valid_done = build_envelope(
                sender="crew-1",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="DONE",
                task_id="rev-1",
                body="Done.\nEvidence: tests pass",
            )
            ledger.record_envelope(valid_done)
            with self.assertRaises(LedgerError):
                ledger.verify_task(
                    "rev-1",
                    verifier_role="crew-1",
                    checks_passed=True,
                    detail="self",
                    report_revision=valid_done.client_request_id,
                )
            with self.assertRaises(LedgerError):
                ledger.verify_task(
                    "rev-1",
                    verifier_role="other-mate",
                    checks_passed=True,
                    detail="nope",
                    report_revision=valid_done.client_request_id,
                )

            # Retry limit 0 forbids recovery attempts even before delivery
            with self.assertRaises(LedgerError):
                ledger.reserve_attempt("rev-1", "continue")

            # Verify + deliver; terminal task forbids attempts and set_state reopen
            ledger.verify_task(
                "rev-1",
                verifier_role="backend",
                checks_passed=True,
                detail="verified",
                report_revision=valid_done.client_request_id,
            )
            ledger.deliver_task("rev-1", summary="shipped")
            with self.assertRaises(LedgerError):
                ledger.reserve_attempt("rev-1", "continue")
            with self.assertRaises(LedgerError):
                ledger.set_state("rev-1", "active")

            # 2. Multi-hop ASK climb keeps state 'question' even across late ACK until ANSWER reaches original asker
            ledger.create_task(
                task_id="rev-ask",
                owner_role="crew-2",
                parent_role="backend",
                level="crew-mate",
                contract=sample_contract(retry_limit=2),
            )
            ledger.record_envelope(
                build_envelope(
                    sender="crew-2", target="backend", sender_level=2, target_level=1,
                    kind="ASK", task_id="rev-ask", body="Need port",
                )
            )
            after_late_ack = ledger.record_envelope(
                build_envelope(
                    sender="crew-2", target="backend", sender_level=2, target_level=1,
                    kind="ACK", task_id="rev-ask", body="late ack",
                )
            )
            self.assertEqual(after_late_ack["state"], "question")
            ledger.record_envelope(
                build_envelope(
                    sender="backend", target="hub", sender_level=1, target_level=0,
                    kind="ASK", task_id="rev-ask", body="Escalated: Need port",
                )
            )
            self.assertEqual(ledger.get_task("rev-ask")["ask_path"], [["crew-2", "backend"], ["backend", "hub"]])
            # First hop ANSWER returns hub -> backend and stays in 'question'
            after_hop1 = ledger.record_envelope(
                build_envelope(
                    sender="hub", target="backend", sender_level=0, target_level=1,
                    kind="ANSWER", task_id="rev-ask", body="Use 8080",
                )
            )
            self.assertEqual(after_hop1["state"], "question")
            self.assertEqual(after_hop1["ask_path"], [["crew-2", "backend"]])
            # Second hop ANSWER returns backend -> crew-2 and resolves to 'active'
            after_hop2 = ledger.record_envelope(
                build_envelope(
                    sender="backend", target="crew-2", sender_level=1, target_level=2,
                    kind="ANSWER", task_id="rev-ask", body="Use 8080",
                )
            )
            self.assertEqual(after_hop2["state"], "active")
            self.assertEqual(after_hop2["ask_path"], [])

            # 3. Concurrent reserve_attempt calls converge cleanly without IntegrityError
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(ledger.reserve_attempt, "rev-ask", "continue") for _ in range(6)]
                results = [f.result() for f in futs]
            self.assertEqual({r["request_id"] for r in results}, {"fm-rev-ask-a1-continue"})

            # 4. prepare_worker_launch produces contracted launch payload with clientRequestId
            ledger.create_task(
                task_id="rev-launch",
                owner_role="crew-3",
                parent_role="backend",
                level="crew-mate",
                contract=sample_contract(),
            )
            att, payload = ledger.prepare_worker_launch(
                "rev-launch",
                project_id="mcp:proj-1",
                model_selection={"instanceId": "codex", "model": "gpt-6.2-sol"},
                message="Start work",
            )
            self.assertEqual(att["attempt_no"], 0)
            self.assertEqual(payload["clientRequestId"], "fm-rev-launch-a0-launch")
            self.assertEqual(payload["_meta"]["depth"], 2)


if __name__ == "__main__":
    unittest.main()
