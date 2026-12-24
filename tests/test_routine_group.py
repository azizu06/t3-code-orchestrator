"""Tests for grouping newly bound T3 scheduled-task threads."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import routine_group as group


class GroupTests(unittest.TestCase):
    def test_failure_leaves_only_unconfirmed_threads_for_retry(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            """
            CREATE TABLE scheduled_tasks(thread_id,title,project_id,thread_mode);
            CREATE TABLE orchestration_v2_projection_threads(thread_id,title,project_id,payload_json,archived_at,deleted_at);
            INSERT INTO scheduled_tasks VALUES ('a','routine · a','p','fresh_session'),
              ('b','routine · b','p','fresh_session'),('c','routine · c','p','fresh_session');
            INSERT INTO orchestration_v2_projection_threads SELECT thread_id,title,project_id,'{}',NULL,NULL FROM scheduled_tasks;
        """
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(dict(project="p", group=dict(name="Routines", id="group"), seen=[])))
            calls = []

            def apply(thread, *args, **kwargs):
                calls.append(thread)
                if thread == "a":
                    raise RuntimeError("unavailable")
                return dict(outcome="grouped")

            with self.assertRaises(RuntimeError):
                group.organize(db, path, apply)
            self.assertIn("b", calls)
            self.assertNotIn("a", json.loads(path.read_text())["seen"])
            calls.clear()
            with self.assertRaises(RuntimeError):
                group.organize(db, path, apply)
            self.assertNotIn("b", calls)
            self.assertIn("c", json.loads(path.read_text())["seen"])

            path.write_text(json.dumps(dict(project="p", group=dict(name="Routines", id="group"), seen=[])))
            calls.clear()

            def timeout(thread, *args, **kwargs):
                calls.append(thread)
                raise TimeoutError()

            with patch("time.monotonic", side_effect=[0, 1, 15, 30, 40, 41, 56]):
                for _ in range(2):
                    with self.assertRaises(RuntimeError):
                        group.organize(db, path, timeout)
            self.assertEqual(calls, ["a", "b", "c"])
            self.assertEqual(json.loads(path.read_text())["seen"], [])

    def test_only_new_bound_loose_threads_once(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            """
            CREATE TABLE scheduled_tasks(thread_id,title,project_id,thread_mode);
            CREATE TABLE orchestration_v2_projection_threads(thread_id,title,project_id,payload_json,archived_at,deleted_at);
            INSERT INTO scheduled_tasks VALUES ('a','routine · a','p','fresh_session'),
              ('b','routine · b','p','fresh_session'),('c','manual','p','fresh_session'),
              ('d','routine · d','other','fresh_session'),('e','routine · e','p','fresh_session');
            INSERT INTO orchestration_v2_projection_threads SELECT thread_id,title,project_id,'{}',NULL,NULL FROM scheduled_tasks;
            UPDATE orchestration_v2_projection_threads SET payload_json='{"group":{"id":"elsewhere"}}' WHERE thread_id='b';
            UPDATE orchestration_v2_projection_threads SET archived_at=1 WHERE thread_id='e';
        """
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(dict(project="p", group=dict(name="Routines", id="group"), seen=[])))
            calls = []

            def apply(thread, *args, **kwargs):
                calls.append(thread)
                return dict(outcome="grouped")

            group.organize(db, path, apply)
            db.execute("UPDATE orchestration_v2_projection_threads SET payload_json='{}'")
            group.organize(db, path, apply)
            self.assertEqual(calls, ["a"])

    def test_unbound_host_blocks_routine_group_cli(self):
        import os
        import subprocess
        import sys

        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "routine-group.json"
            cfg.write_text(json.dumps(dict(project="p", group=dict(name="Routines", id="g"), seen=[])))
            env = {
                "HOME": tmp,
                "PYTHONPATH": str(repo / "src"),
                "ROUTINE_GROUP_CONFIG": str(cfg),
            }
            res = subprocess.run(
                [sys.executable, "-m", "t3_orchestrator.routine_group"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("scheduling inactive", res.stderr)


if __name__ == "__main__":
    unittest.main()
