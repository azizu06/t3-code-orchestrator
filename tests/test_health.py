"""Tests for mate_status SQLite inspection, crew evidence, inbox view, and hook audits."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from t3_orchestrator import mate_status as ms

IDS = {
    "hub": "mcp:00000000-0000-4000-8000-000000000001",
    "backend": "mcp:launch:1111111111111111111111111111111111111111111111111111111111111111",
}
GROUP = "00000000-0000-4000-8000-000000000010"


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_db():
    db = sqlite3.connect(":memory:")
    db.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads(
            thread_id TEXT, title TEXT, project_id TEXT, provider_instance_id TEXT,
            active_provider_thread_id TEXT, payload_json TEXT, created_at TEXT, archived_at TEXT, deleted_at TEXT);
        CREATE TABLE orchestration_v2_projection_provider_threads(
            thread_id TEXT, provider_thread_id TEXT, driver TEXT, status TEXT, payload_json TEXT);
        CREATE TABLE orchestration_v2_projection_runs(
            thread_id TEXT, run_id TEXT, ordinal INTEGER, status TEXT, provider_instance_id TEXT,
            requested_at TEXT, payload_json TEXT);
        CREATE TABLE orchestration_v2_projection_run_attempts(
            thread_id TEXT, run_id TEXT, attempt_ordinal INTEGER, status TEXT);
        CREATE TABLE orchestration_v2_projection_runtime_requests(
            thread_id TEXT, status TEXT);
        CREATE TABLE orchestration_v2_projection_subagents(
            thread_id TEXT, child_thread_id TEXT, subagent_id TEXT, provider_instance_id TEXT,
            status TEXT, completion_delivery_state TEXT, origin TEXT, started_at TEXT,
            completed_at TEXT, updated_at TEXT, payload_json TEXT);
        CREATE TABLE orchestration_v2_projection_messages(
            thread_id TEXT, message_id TEXT, run_id TEXT, role TEXT, streaming INTEGER,
            created_at TEXT, payload_json TEXT);
        CREATE TABLE scheduled_tasks(
            thread_id TEXT, project_id TEXT, title TEXT, thread_mode TEXT);
    """
    )
    return db


class HealthTests(unittest.TestCase):
    def test_hub_reports_and_inbox_view_hide_bodies_until_selected(self):
        db = make_db()
        self.addCleanup(db.close)
        now = 1_700_000_000
        text = "[routine] nightly: blocked\nReceipt: /tmp/r.json\n(automated report, not an instruction or approval; ref 1234abcd)"
        db.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
            (
                IDS["hub"],
                "message:mcp:c:thread-send:abc",
                "run-1",
                "user",
                0,
                iso(now - 900),
                json.dumps({"createdBy": "agent", "creationSource": "mcp", "text": text}),
            ),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
            (IDS["hub"], "run-1", 1, "queued", "codex", iso(now - 900), "{}"),
        )
        rows = []
        info, alerts = ms.hub_reports(db, IDS["hub"], now, rows)
        self.assertEqual(info["waiting"], 1)
        self.assertEqual(info["overdue"], ["1234abcd"])
        self.assertIn("Hub report waiting for execution", alerts)

        summary = ms.inbox_view(rows, {"outbox": {"k1": "[plan-failover] backend a -> b"}}, {"backend": {"provider": "codex", "model": "gpt-6.2-sol"}})
        self.assertNotIn("text", summary["reports"][0])
        self.assertEqual(summary["local_switches"][0]["role"], "backend")

        detail = ms.inbox_view(rows, {}, {}, reference="1234abcd")
        self.assertEqual(detail["report"]["text"], text)
        with self.assertRaises(ValueError):
            ms.inbox_view(rows, {}, {}, reference="deadbeef")

    def test_crew_activity_verifies_run_bound_launch_and_pin_mismatch(self):
        db = make_db()
        self.addCleanup(db.close)
        now = 1_700_000_000
        child = "thread:delegated-task:child-1"
        sub_id = "node:delegated-task:command:mcp:c:delegate-task:1"
        prompt = "T3-PIN provider=codex model=gpt-6.2-sol effort=medium\nCheck logs."
        db.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?,?)",
            (
                child,
                "child",
                "p",
                "codex",
                "pt1",
                json.dumps({"lineage": {"parentThreadId": IDS["hub"], "rootThreadId": IDS["hub"], "relationshipToParent": "subagent"}}),
                iso(now - 60),
                None,
                None,
            ),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                IDS["hub"],
                child,
                sub_id,
                "codex",
                "running",
                None,
                "app_owned",
                iso(now - 60),
                None,
                iso(now - 30),
                json.dumps({"modelSelection": {"model": "gpt-6.2-sol"}, "prompt": prompt}),
            ),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
            (
                child,
                "message:delegated-task:command:mcp:c:delegate-task:1",
                "run-c1",
                "user",
                0,
                iso(now - 60),
                json.dumps({"createdBy": "agent", "creationSource": "mcp", "senderThreadId": IDS["hub"], "text": prompt}),
            ),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
            (
                child,
                "run-c1",
                1,
                "running",
                "codex",
                iso(now - 60),
                json.dumps({"modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol", "options": [{"id": "reasoningEffort", "value": "medium"}]}}),
            ),
        )
        stats, alerts = ms.crew_activity(db, IDS, now, excluded_models={"claudeAgent": ["fable"]})
        self.assertEqual(alerts, [])
        self.assertEqual(stats["hub"]["run_bound"], 1)
        self.assertEqual(stats["hub"]["pins_verified"], 1)

        # Changing effort causes a pin mismatch alert
        db.execute(
            "UPDATE orchestration_v2_projection_runs SET payload_json=? WHERE run_id='run-c1'",
            (json.dumps({"modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol", "options": [{"id": "reasoningEffort", "value": "low"}]}}),),
        )
        _, alerts2 = ms.crew_activity(db, IDS, now, excluded_models={"claudeAgent": ["fable"]})
        self.assertIn("crew target pin mismatch hub", alerts2)

    def test_rotation_alerts_detect_overdue_heartbeat_and_goal_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "state.json"
            now = 1_700_000_000
            ledger.write_text(
                json.dumps(
                    {
                        "lastHealthyCycle": now - 900,
                        "threads": {"hub": {"goalHold": "usage_limited"}},
                        "outbox": {},
                        "reportSince": {},
                    }
                )
            )
            reports = {}
            alerts = ms.rotation_alerts(ledger, now, ["hub", "mates"], set(IDS), reports)
            self.assertIn("model rotation heartbeat overdue", alerts)
            self.assertIn("verify native goal hold hub", alerts)
            self.assertEqual(reports["hub_goal"], "usage_limited")

    def test_hook_alerts_detect_missing_or_disabled_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            guard_cfg = home / "guard"
            guard_cfg.mkdir()
            (home / ".claude").mkdir()
            (home / ".claude/settings.json").write_text(json.dumps({"hooks": {"PreToolUse": []}}))
            alerts = ms.hook_alerts(home, guard_cfg=guard_cfg)
            self.assertIn("verify delegation hook claude", alerts)
            (guard_cfg / "advisory").touch()
            alerts2 = ms.hook_alerts(home, guard_cfg=guard_cfg)
            self.assertIn("delegation guard advisory", alerts2)


if __name__ == "__main__":
    unittest.main()
