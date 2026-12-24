"""Tests for handoff envelopes, intent ledger reservations, quote validation, and reviews."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from t3_orchestrator import handoffs, mate_message, mate_status

IDS = {
    "hub": "mcp:00000000-0000-4000-8000-000000000001",
    "backend": "mcp:launch:1111111111111111111111111111111111111111111111111111111111111111",
    "ops": "mcp:launch:3333333333333333333333333333333333333333333333333333333333333333",
}


class HandoffTests(unittest.TestCase):
    def base_state(self, tickets=None, disputed=None):
        return {
            "roles": {
                name: {"provider": "codex", "model": "gpt-6.2-sol", "pending": 0} for name in IDS
            },
            "tickets": tickets or {},
            "disputed": disputed or [],
        }

    def test_build_reserve_idempotent_and_conflict_rejected(self):
        env = mate_message.build(IDS, self.base_state(), "hub", "backend", "TASK", "task-1", "Check API.")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handoffs.reserve(root, "task-1", "hub", "backend", "TASK", None, env)
            handoffs.reserve(root, "task-1", "hub", "backend", "TASK", None, env)
            other = mate_message.build(IDS, self.base_state(), "hub", "backend", "TASK", "task-1", "Different brief.")
            with self.assertRaises(ValueError):
                handoffs.reserve(root, "task-1", "hub", "backend", "TASK", None, other)

    def test_one_approval_per_handoff_and_distinct_scope_required(self):
        quote = "Please deploy the staging build now."
        mate_message.validate_quote(f"{quote}\nScope: deploy staging only", quote)
        with self.assertRaises(ValueError):
            mate_message.validate_quote(f"{quote}", quote)
        with self.assertRaises(ValueError):
            mate_message.validate_quote("Scope: deploy staging\n" + quote + "\n" + quote, quote)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env1 = mate_message.build(IDS, self.base_state(), "hub", "backend", "TASK", "t1", "Run check.")
            env2 = mate_message.build(IDS, self.base_state(), "hub", "ops", "TASK", "t2", "Run other.")
            handoffs.reserve(root, "t1", "hub", "backend", "TASK", None, env1, source="msg-human-1")
            with self.assertRaises(ValueError):
                handoffs.reserve(root, "t2", "hub", "ops", "TASK", None, env2, source="msg-human-1")

    def test_done_requires_evidence_and_review_attestation_binds_chain(self):
        state = self.base_state(tickets={"t1": {"owner": "backend", "state": "assigned", "updated": 100}})
        with self.assertRaises(ValueError):
            mate_message.build(IDS, state, "backend", "hub", "DONE", "t1", "Finished with no proof.")
        env = mate_message.build(IDS, state, "backend", "hub", "DONE", "t1", "Finished.\nEvidence: commit abc123")
        self.assertIn("[backend] DONE: [id=t1]", env["message"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = {
                "tickets": {"t1": {"owner": "backend", "state": "reported", "updated": 200}},
                "disputed": [],
                "alerts": [],
            }
            chains = {"t1": [("2026-01-01T00:00:00Z", "m1", "fp1")]}
            handoffs.check_reviews(root, report, chains, now=300)
            self.assertEqual(report["tickets"]["t1"]["review"], "pending")
            handoffs.review(root, report, "t1", "verified commit abc123")
            handoffs.check_reviews(root, report, chains, now=2500)
            self.assertEqual(report["tickets"]["t1"]["review"], "checked")
            self.assertEqual(report["alerts"], [])

    def test_incident_escalation_is_debounced_deduplicated_and_respects_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, inbox = Path(tmp) / "audit", Path(tmp) / "inbox"
            report = {"alerts": ["check progress t1"], "roles_complete": True}
            handoffs.escalate(root, inbox, report, now=1000)
            self.assertFalse(inbox.exists())
            handoffs.escalate(root, inbox, report, now=1060)
            files = list(inbox.glob("mate-watch-*.json"))
            self.assertEqual(len(files), 1)
            payload = json.loads(files[0].read_text())
            self.assertNotIn("t1", json.dumps(payload))
            # Duplicate sample does not emit a second alert
            handoffs.escalate(root, inbox, report, now=1120)
            self.assertEqual(len(list(inbox.glob("mate-watch-*.json"))), 1)

            # Partial role read never clears an open incident
            handoffs.escalate(root, inbox, {"alerts": [], "roles_complete": False}, now=1180)
            state = json.loads((root / "incidents.json").read_text())
            self.assertEqual(len(state), 1)

    def test_reconcile_tracks_questions_answers_and_stalls(self):
        msgs = [
            (100, "hub", "backend", "[hub] TASK: [id=t1] Build endpoint"),
            (110, "backend", "hub", "[backend] ASK: [id=t1] Which port?"),
            (120, "backend", "hub", "[backend] UPDATE: [id=t1] Still checking tests"),
        ]
        res = mate_status.reconcile(msgs, now=2000)
        self.assertEqual(res["tickets"]["t1"]["state"], "question")
        self.assertIn("unanswered question t1", res["alerts"])

        msgs.append((130, "hub", "backend", "[hub] ANSWER: [id=t1] Use 8080"))
        msgs.append((140, "backend", "hub", "[backend] DONE: [id=t1] Built.\nEvidence: pytest green"))
        res2 = mate_status.reconcile(msgs, now=2000)
        self.assertEqual(res2["tickets"]["t1"]["state"], "reported")
        self.assertEqual(res2["alerts"], [])


if __name__ == "__main__":
    unittest.main()
