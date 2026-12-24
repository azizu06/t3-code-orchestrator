"""Tests for cross-scheduler routine ownership checks."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import routine_owners as ro


class RoutineOwnersTests(unittest.TestCase):
    def make_home(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / "Library/LaunchAgents").mkdir(parents=True)
        (home / ".codex/automations").mkdir(parents=True)
        claude_dir = home / "Library/Application Support/Claude/scheduled-task-grants/a/b"
        claude_dir.mkdir(parents=True)
        (claude_dir / "scheduled-tasks.json").write_text(json.dumps({"scheduledTasks": []}))
        t3_db = home / ".t3/userdata/statev2.sqlite"
        t3_db.parent.mkdir(parents=True)
        con = sqlite3.connect(t3_db)
        con.execute("CREATE TABLE scheduled_tasks(task_id TEXT, title TEXT, prompt TEXT, enabled INTEGER, schedule_json TEXT)")
        con.commit()
        con.close()
        stub = home / "launchctl"
        stub.write_text('#!/bin/sh\nif [ "$1" = "list" ]; then echo "PID\tStatus\tLabel"; echo "-\t0\tcom.example.watch"; else echo ""; fi\n')
        stub.chmod(0o700)
        return home, stub, t3_db

    def test_clean_single_owners_pass_and_duplicates_or_overlaps_fail(self):
        home, stub, t3_db = self.make_home()
        plist = home / "Library/LaunchAgents/com.example.watch.plist"
        plist.write_bytes(plistlib.dumps({"Label": "com.example.watch"}))
        con = sqlite3.connect(t3_db)
        con.execute(
            "INSERT INTO scheduled_tasks VALUES (?,?,?,?,?)",
            ("t1", "routine · digest", "run digest", 1, json.dumps({"type": "fixed_time", "timeOfDay": "09:00", "weekdays": [1]})),
        )
        con.commit()
        con.close()
        cfg = {
            "launchd_ignore_prefixes": [],
            "launchd_owned_prefixes": ["com.example."],
            "cloud": [{"name": "cloud-job", "routine_id": "cloud-job", "enabled": False, "checked_at": "2026-06-01T00:00:00Z"}],
            "routines": {
                "watch": {"ai": False, "expect": "one owner", "launchd": ["com.example.watch"]},
                "digest": {"ai": True, "expect": "one owner", "t3": ["routine · digest"]},
                "cloud-job": {"ai": True, "expect": "off", "cloud": ["cloud-job"]},
            },
        }
        now = datetime(2026, 6, 5, tzinfo=timezone.utc)
        with patch.dict(os.environ, {"LAUNCHCTL_BIN": str(stub), "T3CODE_HOME": str(home / ".t3")}):
            report = ro.evaluate(cfg, home, now)
        self.assertEqual(report["exit_code"], 0, report)

        # Overlapping T3 fixed_time slot fails with exit 1
        con = sqlite3.connect(t3_db)
        con.execute(
            "INSERT INTO scheduled_tasks VALUES (?,?,?,?,?)",
            ("t2", "routine · digest", "run digest", 1, json.dumps({"type": "fixed_time", "timeOfDay": "09:00", "weekdays": [1]})),
        )
        con.commit()
        con.close()
        with patch.dict(os.environ, {"LAUNCHCTL_BIN": str(stub), "T3CODE_HOME": str(home / ".t3")}):
            overlap = ro.evaluate(cfg, home, now)
        self.assertEqual(overlap["exit_code"], 1)
        self.assertTrue(any("overlapping" in p for p in overlap["problems"]))

    def test_stale_cloud_check_and_unmapped_job_exit_2(self):
        home, stub, _ = self.make_home()
        plist = home / "Library/LaunchAgents/com.example.unmapped.plist"
        plist.write_bytes(plistlib.dumps({"Label": "com.example.unmapped"}))
        cfg = {
            "cloud_max_age_days": 14,
            "cloud": [{"name": "old", "routine_id": "old", "enabled": False, "checked_at": "2026-01-01T00:00:00Z"}],
            "routines": {"old": {"ai": True, "expect": "off", "cloud": ["old"]}},
        }
        now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        with patch.dict(os.environ, {"LAUNCHCTL_BIN": str(stub), "T3CODE_HOME": str(home / ".t3")}):
            report = ro.evaluate(cfg, home, now)
        self.assertEqual(report["exit_code"], 2)
        self.assertTrue(any("unmapped" in p for p in report["problems"]))
        self.assertTrue(any("cloud" in p for p in report["problems"]))


if __name__ == "__main__":
    unittest.main()
