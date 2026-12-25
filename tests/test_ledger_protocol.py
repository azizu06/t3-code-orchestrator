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
                body="Finished with no proof",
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

            ledger.record_envelope(
                build_envelope(
                    sender="crew-feat-1",
                    target="backend",
                    sender_level=2,
                    target_level=1,
                    kind="DONE",
                    task_id="feat-1-worker",
                    body="Endpoint ready.\nEvidence: unittest passed",
                )
            )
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
            )
            self.assertEqual(failed_ver["state"], "failed")
            with self.assertRaises(LedgerError):
                ledger.deliver_task("feat-1-worker", summary="Shipped")

            # Re-report and pass verification -> delivery allowed
            ledger.record_envelope(
                build_envelope(
                    sender="crew-feat-1",
                    target="backend",
                    sender_level=2,
                    target_level=1,
                    kind="DONE",
                    task_id="feat-1-worker",
                    body="Fixed test.\nEvidence: commit abc999 unittest passed",
                    revision=2,
                )
            )
            verified = ledger.verify_task(
                "feat-1-worker",
                verifier_role="backend",
                checks_passed=True,
                detail="ran unittest, green",
                evidence_ref="abc999",
            )
            self.assertEqual(verified["state"], "verified")

            delivered = ledger.deliver_task("feat-1-worker", summary="Endpoint merged and verified.")
            self.assertEqual(delivered["state"], "delivered")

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


if __name__ == "__main__":
    unittest.main()
