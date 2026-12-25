"""CLI tests for hierarchy protection, task evidence, hook detection and incident history."""
from __future__ import annotations

import json
import os
import unittest

from t3_orchestrator import first_mate
from t3_orchestrator.ledger import TaskLedger
from t3_orchestrator.t3_client import FakeT3Client
from tests.first_mate_case import FirstMateCase, run_cli


class FirstMateRecordTests(FirstMateCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()

    def test_markdown_hierarchy_is_never_overwritten_with_json(self):
        t3 = FakeT3Client()
        md_path = self.tmp / "cfg" / "hierarchy.md"
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_text = (
            "- Group: `{\"id\": \"00000000-0000-4000-8000-000000000010\", \"name\": \"hub\"}`\n\n"
            "| Role | Name | Thread ID |\n"
            "| --- | --- | --- |\n"
            "| First Mate | `hub` | `mcp:00000000-0000-4000-8000-000000000001` |\n"
            "| Second Mate | `backend` | `mcp:launch:" + "a" * 64 + "` |\n"
        )
        md_path.write_text(md_text, encoding="utf-8")
        os.environ["T3_ORCHESTRATOR_HIERARCHY"] = str(md_path)
        code, out, err = run_cli(
            ["init", "--apply", "--create-threads", "--project", str(self.workspace), "--json"],
            client=t3,
        )
        self.assertEqual(code, 1)
        self.assertIn("non-JSON hierarchy", err)
        self.assertEqual(md_path.read_text(encoding="utf-8"), md_text)

    def test_done_records_the_evidence_flag_and_blocked_sets_state(self):
        code, out, err = run_cli(
            [
                "task",
                "create",
                "t-ev",
                "--owner",
                "crew-ev",
                "--parent",
                "backend",
                "--level",
                "crew-mate",
                "--goal",
                "Verify evidence flag",
                "--done-cmd",
                "true",
                "--scope",
                "src/",
            ]
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(
            ["task", "done", "t-ev", "--body", "Completed work", "--evidence", "pytest 10 passed"]
        )
        self.assertEqual(code, 0, err)
        done_task = json.loads(out)
        self.assertEqual(done_task["state"], "reported")
        self.assertIn("Evidence: pytest 10 passed", done_task["evidence"]["lines"])

        code, out, err = run_cli(
            [
                "task",
                "create",
                "t-blk",
                "--owner",
                "crew-blk",
                "--parent",
                "backend",
                "--level",
                "crew-mate",
                "--goal",
                "Verify blocked verb",
                "--done-cmd",
                "true",
                "--scope",
                "src/",
            ]
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["task", "blocked", "t-blk", "--body", "Upstream API down"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "blocked")

    def test_only_an_active_guard_command_counts_as_a_registered_hook(self):
        fake_settings = self.tmp / "settings.json"
        fake_settings.write_text(json.dumps({"notes": "t3-delegate-guard mentioned in text"}), encoding="utf-8")
        self.assertFalse(first_mate._file_registers_delegate_guard(fake_settings))
        fake_settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {"matcher": "*", "hooks": [{"type": "command", "command": "echo t3-delegate-guard"}]}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        self.assertFalse(first_mate._file_registers_delegate_guard(fake_settings))
        fake_settings.write_text(
            json.dumps(
                {
                    "disableAllHooks": True,
                    "hooks": {
                        "PreToolUse": [
                            {"matcher": "*", "hooks": [{"type": "command", "command": "/usr/local/bin/t3-delegate-guard"}]}
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        self.assertFalse(first_mate._file_registers_delegate_guard(fake_settings))
        fake_settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {"matcher": "*", "hooks": [{"type": "command", "command": "/usr/local/bin/t3-delegate-guard"}]}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        self.assertTrue(first_mate._file_registers_delegate_guard(fake_settings))

    def test_open_only_hides_cleared_incidents(self):
        ledger = TaskLedger(self.tmp / "state" / "mate-audit")
        ledger.record_incident("inc-cli-1", kind="overdue_ack", detail="late ack", task_id="t-ev", now=100.0)
        ledger.clear_incident("inc-cli-1", now=200.0)
        ledger.record_incident("inc-cli-open", kind="worker_failed", detail="still open", task_id="t-blk", now=250.0)
        code, out, err = run_cli(["incidents", "--json"])
        self.assertEqual(code, 0, err)
        all_incs = json.loads(out)
        cleared = [i for i in all_incs if i["incident_key"] == "inc-cli-1"]
        self.assertEqual(len(cleared), 1)
        self.assertEqual(cleared[0]["cleared_at"], 200.0)
        self.assertEqual(cleared[0]["detail"], "late ack")
        code, out, err = run_cli(["incidents", "--open-only", "--json"])
        self.assertEqual(code, 0, err)
        open_keys = [i["incident_key"] for i in json.loads(out)]
        self.assertEqual(open_keys, ["inc-cli-open"])


if __name__ == "__main__":
    unittest.main()
