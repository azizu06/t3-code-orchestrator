"""Offline subprocess coverage from batch dispatch to subscription receipts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class WorkerEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "PYTHONPATH": str(REPO / "src"),
            "T3_ORCHESTRATOR_BIN_DIR": str(self.bin),
            "T3_ORCHESTRATOR_STATE_DIR": str(self.home / ".local/state/t3-orchestrator"),
        }
        (self.bin / "plan-worker").symlink_to(REPO / "bin/plan-worker")
        self.stub("ps", "exit 0")
        self.stub(
            "agent-route",
            """echo tier=medium
echo '1 agy gemini-4-neon-medium effort=medium left=50%'
echo '2 grok grok-4.7 effort=medium left=50%'""",
        )
        self.stub(
            "agy",
            """cat >/dev/null
echo '{"event":"result","result":{"status":"SUCCESS","response":"verified"}}'""",
        )
        self.stub("grok", """echo '{"text":"verified","stopReason":"end_turn","is_error":false}'""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        path.chmod(0o700)

    def test_real_launchers_accept_matching_result_and_reuse_once(self):
        for provider in ("agy", "grok"):
            cmd = [
                sys.executable,
                "-m",
                "t3_orchestrator.route_worker",
                "--thread",
                "00000000-0000-4000-8000-000000000001",
                "--kind",
                "review",
                "--difficulty",
                "medium",
                "--name",
                "check-worker",
                "--provider",
                provider,
                "--expect",
                "verified",
                "--request-id",
                "check-" + provider,
                "--directory",
                str(self.home),
            ]
            for repeated in (False, True):
                done = subprocess.run(
                    cmd, env=self.env, input="inspect fixture", text=True, capture_output=True, timeout=20
                )
                self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
                receipt = json.loads(done.stdout)
                self.assertEqual(receipt.get("reused", False), repeated)
                self.assertEqual(Path(receipt["result"]).read_bytes(), b"verified\n")
                self.assertEqual(receipt["provider"], provider)
        receipts = list((self.home / ".local/state/t3-orchestrator/plan-workers").glob("*/meta.json"))
        self.assertEqual(len(receipts), 2)
        for path in receipts:
            self.assertNotIn("inspect fixture", path.read_text())

    def test_changed_dependency_blocks_next_launch_and_invalidates_descendants(self):
        self.stub("agent-route", "echo '1 codex gpt-6.2-sol effort=medium left=50%'")
        self.stub(
            "codex",
            """while [ "$1" != "-o" ]; do shift; done
task=$(tail -1)
echo "$task" >> "$HOME/calls"
if [ "$task" = first ]; then echo "$2" > "$HOME/path"; fi
if [ "$task" = second ]; then echo changed > "$(cat "$HOME/path")"; fi
echo "$task" > "$2" """,
        )
        tasks = [
            dict(name=n, task=n, expect=n, kind="review", difficulty="medium", directory=str(self.home))
            for n in ("first", "second", "third")
        ]
        tasks[1]["after"] = ["first"]
        tasks[2]["after"] = ["second"]
        plan = dict(thread="00000000-0000-4000-8000-000000000001", request="proof", tasks=tasks)
        done = subprocess.run(
            [sys.executable, "-m", "t3_orchestrator.crew_batch"],
            env=self.env,
            input=json.dumps(plan),
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(done.returncode, 1, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual(
            [result[n]["status"] for n in ("first", "second", "third")],
            ["unverified", "unverified", "blocked"],
        )
        self.assertEqual((self.home / "calls").read_text().splitlines(), ["first", "second"])

    def test_crew_batch_refuses_non_readonly_providers(self):
        # Only agy and grok are ranked (setUp default); crew_batch enforces --read-only
        plan = dict(
            thread="00000000-0000-4000-8000-000000000001",
            request="ro-only",
            tasks=[dict(name="check", task="inspect", kind="review", difficulty="medium", directory=str(self.home))],
        )
        done = subprocess.run(
            [sys.executable, "-m", "t3_orchestrator.crew_batch"],
            env=self.env,
            input=json.dumps(plan),
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(done.returncode, 1)
        result = json.loads(done.stdout)
        self.assertEqual(result["check"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
