"""Tests for durable Hub report spooling, scrubbing, dedupe, digests, and SQLite reconciliation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from t3_orchestrator import hub_deliver as hd

THREAD = "mcp:00000000-0000-4000-8000-000000000001"


class FakeAdapter:
    def __init__(self, db_path: Path, defer=False):
        self.db_path = db_path
        self.defer = defer
        self.sent = []

    def call(self, thread_id, operation, **kwargs):
        if operation == "reportCheck":
            return {"outcome": "deferred" if self.defer else "ready"}
        if operation == "report":
            if self.defer:
                return {"outcome": "deferred"}
            mid = f"message:mcp:client1:thread-send:{kwargs['key']}"
            self.sent.append((thread_id, mid, kwargs["message"]))
            con = sqlite3.connect(self.db_path)
            con.execute(
                "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)",
                (
                    thread_id,
                    mid,
                    "run-1",
                    "user",
                    0,
                    json.dumps({"createdBy": "agent", "creationSource": "mcp", "text": kwargs["message"]}),
                ),
            )
            con.commit()
            con.close()
            return {"outcome": "queued", "messageId": mid, "runId": "run-1"}
        raise AssertionError(operation)


class HubDeliverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / "state"
        self.cfg = self.home / "config.json"
        self.inbox = self.home / "inbox"
        self.inbox.mkdir()
        self.db_path = self.home / ".t3/userdata/statev2.sqlite"
        self.db_path.parent.mkdir(parents=True)
        con = sqlite3.connect(self.db_path)
        con.execute(
            "CREATE TABLE orchestration_v2_projection_messages(thread_id,message_id,run_id,role,streaming,payload_json)"
        )
        con.commit()
        con.close()
        self.cfg.write_text(json.dumps({"thread": THREAD, "ok_results": "digest", "digest_hours": 0}))
        env = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "T3CODE_HOME": str(self.home / ".t3"),
                "T3_HUB_DELIVER_STATE": str(self.state),
                "T3_HUB_DELIVER_CONFIG": str(self.cfg),
                "T3_HUB_DELIVER_INBOX": str(self.inbox),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def test_scrub_removes_credentials_and_monetary_amounts(self):
        fake_key = "sk-" + "a" * 20
        raw = f"token={fake_key} paid $450.00 to bank account number 123456789"
        clean = hd.scrub(raw)
        self.assertNotIn(fake_key, clean)
        self.assertNotIn("450.00", clean)
        self.assertNotIn("123456789", clean)
        self.assertIn("[removed]", clean)
        self.assertIn("[amount]", clean)

    def test_accept_flush_dedupe_and_hold(self):
        adapter = FakeAdapter(self.db_path)
        text = hd.compose("job:1", "nightly", "ok", "all checks passed")
        self.assertIsNotNone(hd.accept("job:1", text))
        self.assertIsNone(hd.accept("job:1", text))
        with patch.object(hd, "scheduling_host", return_value=True), patch.object(
            hd, "hub", return_value=("ready", [])
        ), patch.object(hd, "adapter_client", return_value=adapter):
            self.assertIsNone(hd.flush())
        self.assertEqual(len(adapter.sent), 1)
        self.assertEqual(hd.spool_files(), [])

        # Hold blocks delivery
        (self.state / "hold").touch()
        hd.accept("job:2", hd.compose("job:2", "nightly", "blocked", "needs attention"))
        self.assertEqual(hd.flush(), "delivery is on hold")
        self.assertEqual(len(hd.spool_files()), 1)

    def test_scan_inbox_groups_quiet_digest_and_urgent_alerts(self):
        (self.inbox / "r1.json").write_text(json.dumps({"routine": "check-a", "status": "ok", "summary": "all good"}))
        (self.inbox / "r2.json").write_text(
            json.dumps({"routine": "check-b", "status": "blocked", "summary": "failed", "needs_claude": True, "needs_claude_reason": "inspect"})
        )
        urgent, quiet = hd.scan(dry_run=False)
        self.assertEqual((urgent, quiet), (1, 1))
        hd.digest_due()
        self.assertEqual(len(hd.spool_files()), 2)

    def test_pause_file_and_quiet_window_hold_delivery(self):
        pause = self.home / "PAUSE.md"
        pause.write_text("## Paused\n")
        self.cfg.write_text(json.dumps({"thread": THREAD, "pause_file": str(pause)}))
        with patch.object(hd, "scheduling_host", return_value=True):
            self.assertEqual(hd.quiet_time(), "delivery pause is active")
        pause.write_text("## Paused\n## Resumed\n")
        with patch.object(hd, "scheduling_host", return_value=True):
            self.assertIsNone(hd.quiet_time())

    def test_malformed_config_fails_closed(self):
        self.cfg.write_text("{corrupt")
        with self.assertRaises(ValueError):
            hd.settings()


if __name__ == "__main__":
    unittest.main()
