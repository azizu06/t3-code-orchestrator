"""Tests for machine-local scheduling host binding."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import routine_host

REPO = Path(__file__).resolve().parents[1]


class HostTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "PYTHONPATH": str(REPO / "src"),
        }
        self.owner = self.home / ".local/state/t3-orchestrator/routine-host/owner"

    def test_binding_is_local_and_migration_never_reassigns_implicitly(self):
        with patch.dict(os.environ, {"HOME": str(self.home)}), patch.object(
            routine_host, "fingerprint", return_value="a" * 64
        ):
            self.assertFalse(routine_host.active())
            self.assertTrue(routine_host.bind())
            self.assertTrue(routine_host.bind())
        before = self.owner.read_bytes()
        with patch.dict(os.environ, {"HOME": str(self.home)}), patch.object(
            routine_host, "fingerprint", return_value="b" * 64
        ):
            self.assertFalse(routine_host.active())
            self.assertFalse(routine_host.bind())
            self.assertEqual(before, self.owner.read_bytes())

    def test_linked_or_corrupt_binding_and_unavailable_identity_fail_closed(self):
        self.owner.parent.mkdir(parents=True)
        self.owner.write_bytes(b"partial")
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertFalse(routine_host.active())
        self.owner.write_text("a" * 64 + "\n")

        def unavailable():
            raise subprocess.TimeoutExpired("ioreg", 4)

        with patch.dict(os.environ, {"HOME": str(self.home)}), patch.object(
            routine_host, "fingerprint", side_effect=unavailable
        ):
            self.assertFalse(routine_host.active())
        other = self.owner.rename(self.home / "other")
        self.owner.symlink_to(other)
        with patch.dict(os.environ, {"HOME": str(self.home)}), patch.object(
            routine_host, "fingerprint", return_value="a" * 64
        ):
            self.assertFalse(routine_host.bind())
            self.assertFalse(routine_host.active())

    def test_copied_flags_cannot_start_rotation_or_drain_hub(self):
        flags = self.home / ".config/t3-orchestrator/plan-failover"
        flags.mkdir(parents=True)
        (flags / "enable-hub").touch()
        (flags / "enable-mates").touch()
        self.owner.parent.mkdir(parents=True)
        self.owner.write_text("0" * 64 + "\n")
        for mod, arg in [
            ("t3_orchestrator.plan_failover", "--watch-active"),
            ("t3_orchestrator.hub_deliver", "--scan-inbox"),
        ]:
            result = subprocess.run(
                [sys.executable, "-m", mod, arg],
                env=self.env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertIn("scheduling inactive", result.stdout)
        self.assertFalse((self.home / ".t3").exists())


if __name__ == "__main__":
    unittest.main()
