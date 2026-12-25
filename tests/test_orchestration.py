"""Tests for dispatch_guard, route_worker, and crew_batch DAG scheduling."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from t3_orchestrator import crew_batch, dispatch_guard as guard, provider_cli


class OrchestrationTests(unittest.TestCase):
    def test_parent_normalization_and_replay_verification(self):
        self.assertEqual(
            guard.parent("mcp:00000000-0000-4000-8000-000000000001"),
            "00000000-0000-4000-8000-000000000001",
        )
        launched = guard.parent("mcp:launch:" + "a" * 64)
        self.assertEqual(len(launched), 36)
        self.assertEqual(launched, guard.parent("mcp:launch:" + "a" * 64))

        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            ident = "external-" + "b" * 32
            folder = runs / ident
            folder.mkdir()
            result = folder / "result.md"
            result.write_bytes(b"OK\n")
            checksum = hashlib.sha256(b"OK\n").hexdigest()
            sig = guard.signature_for("mcp:00000000-0000-4000-8000-000000000001", tmp, "review", "medium", "auto", "OK", True, None, "Check")
            (folder / "meta.json").write_text(
                json.dumps(
                    {
                        "id": ident,
                        "name": "check",
                        "parent_thread_id": "00000000-0000-4000-8000-000000000001",
                        "provider": "codex",
                        "status": "completed",
                        "exit_code": 0,
                        "verified": True,
                        "signature": sig,
                        "result_sha256": checksum,
                    }
                )
            )
            claim = runs / "claim.json"
            claim.write_text(json.dumps({"id": ident, "signature": sig, "state": "completed", "result_sha256": checksum}))
            reused = guard.replay(claim, sig, runs, name="check", thread="mcp:00000000-0000-4000-8000-000000000001", expect="OK")
            self.assertEqual(reused["status"], "completed")
            self.assertTrue(reused["reused"])
            # Tampered output invalidates replay
            result.write_bytes(b"TAMPERED\n")
            self.assertIsNone(guard.replay(claim, sig, runs, name="check", expect="OK"))

    def test_crew_batch_validates_dag_dependencies_and_serializes_shared_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Missing acceptance check on prerequisite fails validation
            bad = {
                "thread": "00000000-0000-4000-8000-000000000001",
                "request": "r1",
                "tasks": [
                    {"name": "a", "kind": "review", "difficulty": "easy", "directory": tmp, "task": "first"},
                    {"name": "b", "kind": "review", "difficulty": "easy", "directory": tmp, "task": "second", "after": ["a"]},
                ],
            }
            with self.assertRaises(ValueError):
                crew_batch.validate(bad)

            # Shared resource runs serially
            plan = {
                "thread": "00000000-0000-4000-8000-000000000001",
                "request": "r2",
                "tasks": [
                    {"name": "a", "kind": "review", "difficulty": "easy", "directory": tmp, "task": "first", "expect": "OK", "resource": "shared"},
                    {"name": "b", "kind": "review", "difficulty": "easy", "directory": tmp, "task": "second", "resource": "shared"},
                    {"name": "c", "kind": "review", "difficulty": "easy", "directory": tmp, "task": "third", "after": ["a"]},
                ],
            }
            active = 0
            max_shared = 0
            order = []
            lock = threading.Lock()

            def execute(_plan, task):
                nonlocal active, max_shared
                if task.get("resource") == "shared":
                    with lock:
                        active += 1
                        max_shared = max(max_shared, active)
                    time.sleep(0.015)
                    with lock:
                        active -= 1
                with lock:
                    order.append(task["name"])
                return {"status": "completed", "provider": "codex", "result": "/tmp/out.md"}

            outcome = crew_batch.run(plan, execute=execute)
            self.assertEqual(max_shared, 1)
            self.assertLess(order.index("a"), order.index("c"))
            self.assertTrue(all(v["status"] == "completed" for v in outcome.values()))

    def test_provider_cli_prefers_local_bin_and_rejects_unknown_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_bin = Path(tmp) / "bin"
            local_bin.mkdir()
            stub = local_bin / "codex"
            stub.write_text("#!/bin/sh\nexit 0\n")
            stub.chmod(0o700)
            self.assertEqual(provider_cli.provider_cli("codex", local_bin), str(stub))
            self.assertIsNone(provider_cli.provider_cli("unknown", local_bin))


if __name__ == "__main__":
    unittest.main()
