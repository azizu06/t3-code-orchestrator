"""CLI tests for first-mate init, doctor, start, status, task, watch, recover, wake, demo."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from t3_orchestrator import first_mate
from t3_orchestrator.t3_client import FakeT3Client


def run_cli(argv: list[str], *, client=None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = first_mate.main(argv, client=client)
    return code, out.getvalue(), err.getvalue()


class FirstMateCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_env = dict(os.environ)
        os.environ["T3_ORCHESTRATOR_CONFIG_DIR"] = str(self.tmp / "cfg")
        os.environ["T3_ORCHESTRATOR_STATE_DIR"] = str(self.tmp / "state")
        os.environ["T3_ORCHESTRATOR_HIERARCHY"] = str(self.tmp / "cfg" / "hierarchy.json")
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_init_dry_run_apply_idempotent_and_undo(self):
        t3 = FakeT3Client()
        # Dry run writes nothing
        code, out, err = run_cli(
            ["init", "--project", str(self.workspace), "--second-mates", "backend,ops", "--json"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["mode"], "dry-run")
        self.assertFalse((self.tmp / "cfg" / "first-mate.json").exists())

        # Apply with --create-threads creates hub + backend + ops
        code, out, err = run_cli(
            [
                "init",
                "--apply",
                "--create-threads",
                "--project",
                str(self.workspace),
                "--second-mates",
                "backend,ops",
                "--json",
            ],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        applied = json.loads(out)
        self.assertEqual(applied["threads"]["hub"]["action"], "created")
        self.assertEqual(applied["threads"]["backend"]["action"], "created")
        self.assertEqual(len(applied["roles_installed"]), 3)
        self.assertTrue((self.tmp / "cfg" / "hierarchy.json").is_file())

        # Safe to run twice (adopts existing threads, creates no duplicates)
        threads_before = len(t3.threads)
        code, out, err = run_cli(
            [
                "init",
                "--apply",
                "--create-threads",
                "--project",
                str(self.workspace),
                "--second-mates",
                "backend,ops",
                "--json",
            ],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        second = json.loads(out)
        self.assertEqual(second["threads"]["hub"]["action"], "adopted")
        self.assertEqual(len(t3.threads), threads_before)

        # Doctor passes with live fake client
        code, out, err = run_cli(["doctor", "--json"], client=t3)
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["ok"])

        # Undo removes config & roles while preserving ledger
        code, out, err = run_cli(["init", "--undo", "--json"])
        self.assertEqual(code, 0, err)
        self.assertFalse((self.tmp / "cfg" / "first-mate.json").exists())
        self.assertTrue((self.tmp / "state" / "mate-audit" / "handoffs.sqlite").exists())

    def test_start_rebuilds_full_picture_after_hub_restart_and_wake_ack(self):
        t3 = FakeT3Client()
        run_cli(
            [
                "init",
                "--apply",
                "--create-threads",
                "--project",
                str(self.workspace),
                "--second-mates",
                "backend",
                "--json",
            ],
            client=t3,
        )
        proj_id = list(t3.projects.keys())[0]
        code, out, err = run_cli(
            [
                "task",
                "create",
                "t-restart",
                "--owner",
                "crew-restart",
                "--parent",
                "backend",
                "--level",
                "crew-mate",
                "--goal",
                "Fix cache",
                "--done-cmd",
                "true",
                "--scope",
                "src/",
                "--effects",
                "local",
                "--delivery",
                "pr",
            ]
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["task", "launch", "t-restart", "--project-id", proj_id], client=t3)
        self.assertEqual(code, 0, err)
        wtid = json.loads(out)["launch"]["threadId"]

        # Worker raises a question -> watch escalates wake to hub
        t3.simulate_question(wtid, "req-q1", "TTL in seconds?")
        code, out, err = run_cli(["watch", "--apply"], client=t3)
        self.assertEqual(code, 0, err)

        # Fresh hub session calls `first-mate start --role hub`
        code, out, err = run_cli(["start", "--role", "hub", "--json"], client=t3)
        self.assertEqual(code, 0, err)
        digest = json.loads(out)
        self.assertEqual(len(digest["open_tasks"]), 1)
        self.assertEqual(len(digest["open_questions"]), 1)
        self.assertGreaterEqual(len(digest["queued_wakes"]), 1)

        # Wake stays queued until explicitly acknowledged
        wake_id = digest["queued_wakes"][0]["wake_id"]
        code, out, err = run_cli(["wake", "list", "--role", "hub"])
        self.assertEqual(len(json.loads(out)), 1)
        code, out, err = run_cli(["wake", "ack", wake_id])
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["wake", "list", "--role", "hub"])
        self.assertEqual(len(json.loads(out)), 0)

        # Status renders cleanly
        code, out, err = run_cli(["status", "--json"], client=t3)
        self.assertEqual(code, 0, err)
        st = json.loads(out)
        self.assertEqual(len(st["waiting_on_person"]), 1)

        # Answer climbs back down, worker finishes, parent verifies with --run-checks + --revision, then delivers
        code, out, err = run_cli(
            ["task", "answer", "t-restart", "--body", "Use 300s", "--request-id", "req-q1"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(
            ["task", "done", "t-restart", "--body", "Cache fixed.\nEvidence: true exited 0"]
        )
        self.assertEqual(code, 0, err)
        done_rev = json.loads(out)["evidence"]["report_revision"]
        code, out, err = run_cli(
            [
                "task",
                "verify",
                "t-restart",
                "--verifier",
                "backend",
                "--revision",
                done_rev,
                "--run-checks",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "verified")
        code, out, err = run_cli(
            ["task", "deliver", "t-restart", "--summary", "Cache TTL set to 300s and verified."]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "delivered")

    def test_demo_command_and_off_switch(self):
        code, out, err = run_cli(["demo", "--json"])
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"][-1]["final_state"], "delivered")

        # Off switch disables watch, init --apply, launch, answer, and recover --apply
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg" / "disabled").touch()
        code, out, err = run_cli(["watch", "--apply"], client=FakeT3Client())
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "disabled")
        code, out, err = run_cli(["init", "--apply"], client=FakeT3Client())
        self.assertEqual(code, 1)
        self.assertIn("off switch is active", err)

    def test_review_regressions_safety_gates_and_second_mate_assignment(self):
        t3 = FakeT3Client()
        # Refuse to overwrite invalid/Markdown hierarchy without --force
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg" / "hierarchy.json").write_text("# Notes\nnot json\n", encoding="utf-8")
        code, out, err = run_cli(["init", "--apply", "--create-threads", "--project", str(self.workspace)], client=t3)
        self.assertEqual(code, 1)
        self.assertIn("invalid", err)
        # Doctor also fails on invalid hierarchy
        code, out, err = run_cli(["doctor", "--offline", "--json"], client=t3)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        (self.tmp / "cfg" / "hierarchy.json").unlink()

        # Init defaults to approval-required (not hardcoded full-access) and checks hooks when enabled
        code, out, err = run_cli(
            [
                "init",
                "--apply",
                "--create-threads",
                "--enable-auto-plan-switch",
                "--enable-hooks",
                "--project",
                str(self.workspace),
                "--second-mates",
                "backend",
                "--json",
            ],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        init_res = json.loads(out)
        self.assertEqual(init_res["runtime_mode"], "approval-required")
        self.assertIn("hooks", init_res)
        hub_tid = init_res["threads"]["hub"]["thread_id"]
        backend_tid = init_res["threads"]["backend"]["thread_id"]
        self.assertEqual(t3.threads[hub_tid].runtime_mode, "approval-required")
        hdata = json.loads((self.tmp / "cfg" / "hierarchy.json").read_text())
        self.assertIn("backend", hdata["managed_failover_roles"])

        # Dead thread ID in hierarchy is NOT adopted; init recreates it
        t3.threads[backend_tid].archived = True
        code, out, err = run_cli(
            [
                "init",
                "--apply",
                "--create-threads",
                "--project",
                str(self.workspace),
                "--second-mates",
                "backend",
                "--json",
            ],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        reinit = json.loads(out)
        self.assertEqual(reinit["threads"]["backend"]["action"], "recreated")
        new_backend_tid = reinit["threads"]["backend"]["thread_id"]
        self.assertNotEqual(new_backend_tid, backend_tid)

        # Disabling auto_plan_switch clears managed_failover_roles
        code, out, err = run_cli(
            ["init", "--apply", "--no-enable-auto-plan-switch", "--json"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        hdata = json.loads((self.tmp / "cfg" / "hierarchy.json").read_text())
        self.assertEqual(hdata["managed_failover_roles"], [])

        # Second Mate task assigns to bound thread instead of launching a new one, with full metadata
        threads_before = len(t3.threads)
        code, out, err = run_cli(
            [
                "task",
                "create",
                "sm-1",
                "--owner",
                "backend",
                "--parent",
                "hub",
                "--level",
                "second-mate",
                "--goal",
                "Audit API retries",
                "--done-when",
                "All retries bounded",
                "--scope",
                "src/api/",
                "--effects",
                "local",
                "--delivery",
                "report",
                "--approval-quote",
                "ship the audit",
                "--approval-scope",
                "read-only audit",
            ]
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["task", "launch", "sm-1"], client=t3)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(t3.threads), threads_before)
        sent_msg = t3.threads[new_backend_tid].messages[-1]["text"]
        self.assertIn("Role contract:", sent_msg)
        self.assertIn("Approval quote: ship the audit", sent_msg)
        self.assertIn("first-mate task done sm-1", sent_msg)

        # Verify refuses auto-passing manual assertion checks and refuses overriding --failed
        code, out, err = run_cli(
            ["task", "done", "sm-1", "--body", "Audited.\nEvidence: checked 4 endpoints"]
        )
        self.assertEqual(code, 0, err)
        rev = json.loads(out)["evidence"]["report_revision"]
        code, out, err = run_cli(
            ["task", "verify", "sm-1", "--verifier", "hub", "--revision", rev, "--run-checks"]
        )
        self.assertEqual(code, 1)
        self.assertIn("manual done_when checks", err)
        code, out, err = run_cli(
            ["task", "verify", "sm-1", "--verifier", "hub", "--revision", rev, "--failed", "--run-checks"]
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["state"], "failed")

        # Crew Mate launch honors stored --branch and respects opt_ins.create_threads + recover opt_ins
        proj_id = list(t3.projects.keys())[0]
        code, out, err = run_cli(
            [
                "task",
                "create",
                "cm-branch",
                "--owner",
                "crew-branch",
                "--parent",
                "backend",
                "--level",
                "crew-mate",
                "--goal",
                "Add test",
                "--done-cmd",
                "true",
                "--scope",
                "tests/",
                "--branch",
                "fm/cm-branch",
            ]
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["task", "launch", "cm-branch", "--project-id", proj_id], client=t3)
        self.assertEqual(code, 0, err)
        cm_tid = json.loads(out)["launch"]["threadId"]
        self.assertEqual(t3.threads[cm_tid].branch, "fm/cm-branch")

        # recover --apply honors opt_ins (auto_continue/switch/replace all false -> does not mutate)
        t3.simulate_run_result(cm_tid, "failed", error="429 quota exceeded")
        code, out, err = run_cli(["recover", "cm-branch", "--apply"], client=t3)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["action"], "would_switch_plan")
        self.assertEqual(len(t3.configure_log), 0)

        # start includes question text, and off switch gates task answer
        t3.simulate_question(cm_tid, "req-q9", "Which timeout?")
        run_cli(["watch", "--apply"], client=t3)
        code, out, err = run_cli(["start", "--role", "hub", "--json"], client=t3)
        self.assertEqual(code, 0, err)
        qs = json.loads(out)["open_questions"]
        self.assertEqual(qs[0]["question_text"], "Which timeout?")

        (self.tmp / "cfg" / "disabled").touch()
        code, out, err = run_cli(
            ["task", "answer", "cm-branch", "--body", "30s", "--request-id", "req-q9"],
            client=t3,
        )
        self.assertEqual(code, 1)
        self.assertIn("off switch is active", err)
        (self.tmp / "cfg" / "disabled").unlink()

        # Disabling create_threads blocks new Crew Mate launch
        run_cli(["init", "--apply", "--no-create-threads", "--json"], client=t3)
        run_cli(
            [
                "task",
                "create",
                "cm-blocked",
                "--owner",
                "crew-b",
                "--parent",
                "backend",
                "--level",
                "crew-mate",
                "--goal",
                "Blocked launch",
                "--done-cmd",
                "true",
                "--scope",
                "tests/",
            ]
        )
        code, out, err = run_cli(["task", "launch", "cm-blocked", "--project-id", proj_id], client=t3)
        self.assertEqual(code, 1)
        self.assertIn("create_threads=false", err)

        # Doctor catches corrupt first-mate.json and non-boolean opt_ins ("false" string must NOT activate)
        (self.tmp / "cfg" / "first-mate.json").write_text(
            json.dumps({"version": 1, "opt_ins": {"create_threads": "false"}}),
            encoding="utf-8",
        )
        code, out, err = run_cli(["doctor", "--offline", "--json"], client=t3)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        code, out, err = run_cli(["recover", "cm-branch", "--apply"], client=t3)
        self.assertEqual(code, 1)
        self.assertIn("must be a boolean", err)

        (self.tmp / "cfg" / "first-mate.json").write_text("{corrupt", encoding="utf-8")
        code, out, err = run_cli(["doctor", "--offline", "--json"], client=t3)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_markdown_hierarchy_protection_done_evidence_blocked_and_hook_ast(self):
        t3 = FakeT3Client()
        # 1. Valid Markdown hierarchy selected via T3_ORCHESTRATOR_HIERARCHY is never overwritten with JSON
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
        os.environ["T3_ORCHESTRATOR_HIERARCHY"] = str(self.tmp / "cfg" / "hierarchy.json")

        # 2. task done --evidence and task blocked work cleanly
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

        # 3. Hook registration parser ignores unrelated mentions, echo commands, and disabled hooks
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

        # 4. first-mate incidents CLI shows cleared incidents, and watch --report-only sends nothing to T3
        code, out, err = run_cli(["incidents", "--json"])
        self.assertEqual(code, 0, err)
        self.assertIsInstance(json.loads(out), list)

        sends_before = len(t3.send_log)
        code, out, err = run_cli(["watch", "--report-only"], client=t3)
        self.assertEqual(code, 0, err)
        w_rep = json.loads(out)
        self.assertEqual(w_rep["wakes"]["sent"], [])
        self.assertEqual(len(t3.send_log), sends_before)


if __name__ == "__main__":
    unittest.main()
