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

        # Answer climbs back down, worker finishes, parent verifies with --run-checks, then delivers
        code, out, err = run_cli(
            ["task", "answer", "t-restart", "--body", "Use 300s", "--request-id", "req-q1"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(
            ["task", "done", "t-restart", "--body", "Cache fixed.\nEvidence: true exited 0"]
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(
            ["task", "verify", "t-restart", "--verifier", "backend", "--run-checks"]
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

        # Off switch disables watch and recover --apply
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg" / "disabled").touch()
        code, out, err = run_cli(["watch", "--apply"], client=FakeT3Client())
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "disabled")


if __name__ == "__main__":
    unittest.main()
