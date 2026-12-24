"""Tests for failed/interrupted T3 worker recovery linking and proof validation."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from t3_orchestrator import crew_recovery as cr

IDS = {"backend": "mcp:launch:1111111111111111111111111111111111111111111111111111111111111111"}


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_db():
    db = sqlite3.connect(":memory:")
    db.execute(
        f"""CREATE TABLE {cr.TABLE}(
            thread_id TEXT, subagent_id TEXT, status TEXT, started_at TEXT,
            completed_at TEXT, updated_at TEXT, completion_delivery_state TEXT, payload_json TEXT)"""
    )
    return db


class RecoveryTests(unittest.TestCase):
    def test_valid_replacement_clears_alert_and_tampering_or_duplicate_reopens(self):
        db = make_db()
        self.addCleanup(db.close)
        owner = IDS["backend"]
        now = 1_700_001_000
        db.execute(
            f"INSERT INTO {cr.TABLE} VALUES (?,?,?,?,?,?,?,?)",
            (owner, "sub-fail-1", "failed", iso(now - 900), iso(now - 600), iso(now - 600), "delivered", json.dumps({"prompt": "Run task 1"})),
        )
        db.execute(
            f"INSERT INTO {cr.TABLE} VALUES (?,?,?,?,?,?,?,?)",
            (owner, "sub-ok-1", "completed", iso(now - 400), iso(now - 200), iso(now - 200), "delivered", json.dumps({"prompt": "Retry task 1", "result": "Fixed and verified"})),
        )
        fail_key = cr.token(owner, "sub-fail-1")
        ok_key = cr.token(owner, "sub-ok-1")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = cr.inspect(db, IDS, root, now)
            self.assertEqual(len(before["pending"]), 1)
            self.assertIn(f"inspect unfinished crew work backend {fail_key}", before["alerts"])

            cr.record(db, IDS, root, "backend", fail_key, ok_key)
            after = cr.inspect(db, IDS, root, now)
            self.assertEqual(after["alerts"], [])
            self.assertEqual(after["matched"], 1)

            # Second failure cannot reuse the same replacement
            db.execute(
                f"INSERT INTO {cr.TABLE} VALUES (?,?,?,?,?,?,?,?)",
                (owner, "sub-fail-2", "failed", iso(now - 850), iso(now - 550), iso(now - 550), "delivered", json.dumps({"prompt": "Run task 2"})),
            )
            fail_key_2 = cr.token(owner, "sub-fail-2")
            with self.assertRaises(ValueError):
                cr.record(db, IDS, root, "backend", fail_key_2, ok_key)

            # Tampering with answer reopens the linked failure
            db.execute(
                f"UPDATE {cr.TABLE} SET payload_json=? WHERE subagent_id='sub-ok-1'",
                (json.dumps({"prompt": "Retry task 1", "result": "Changed text"}),),
            )
            tampered = cr.inspect(db, IDS, root, now)
            self.assertIn(f"check changed recovery backend {fail_key}", tampered["alerts"])

    def test_future_or_parallel_completion_refused(self):
        db = make_db()
        self.addCleanup(db.close)
        owner = IDS["backend"]
        now = 1_700_001_000
        db.execute(
            f"INSERT INTO {cr.TABLE} VALUES (?,?,?,?,?,?,?,?)",
            (owner, "sub-fail", "failed", iso(now - 500), iso(now - 300), iso(now - 300), "delivered", json.dumps({"prompt": "A"})),
        )
        # Started BEFORE the failure completed -> parallel task, not a retry
        db.execute(
            f"INSERT INTO {cr.TABLE} VALUES (?,?,?,?,?,?,?,?)",
            (owner, "sub-par", "completed", iso(now - 400), iso(now - 100), iso(now - 100), "delivered", json.dumps({"prompt": "B", "result": "done"})),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                cr.record(db, IDS, Path(tmp), "backend", cr.token(owner, "sub-fail"), cr.token(owner, "sub-par"))


if __name__ == "__main__":
    unittest.main()
