"""Verify clean-HOME install and CLI entrypoints without access to private repos."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def test_install_script_and_cli_smoke_under_temp_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bin_dir = home / ".local/bin"
            env = {
                "HOME": str(home),
                "PATH": f"{bin_dir}:/usr/bin:/bin",
            }
            done = subprocess.run(
                ["/bin/sh", str(REPO / "install.sh")],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Linked 15 commands", done.stdout)
            self.assertFalse((home / ".config/t3-orchestrator/hierarchy.json").exists())
            self.assertFalse((home / ".config/t3-orchestrator/first-mate.json").exists())
            self.assertTrue((home / ".config/t3-orchestrator/routing.json").is_file())

            # first-mate demo works offline immediately after install
            demo = subprocess.run(
                [str(bin_dir / "first-mate"), "demo", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn('"final_state": "delivered"', demo.stdout)

            # agent-route works immediately from initialized example config
            routed = subprocess.run(
                [str(bin_dir / "agent-route"), "--kind", "review", "--difficulty", "medium"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("ROUTE v1 kind=review difficulty=medium -> model=sonnet effort=medium", routed.stdout)

            # routine-host status reports inactive on a fresh HOME (exit 1)
            host = subprocess.run(
                [str(bin_dir / "routine-host"), "status"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(host.returncode, 1)
            self.assertIn("Routine scheduling inactive", host.stdout)

            # plan-failover exits 0 cleanly when no role flags exist
            failover = subprocess.run(
                [str(bin_dir / "plan-failover")],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("no roles enabled", failover.stdout)

            # t3-hub-deliver --status works without T3 running
            status = subprocess.run(
                [str(bin_dir / "t3-hub-deliver"), "--status"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("waiting: 0", status.stdout)

    def test_install_refuses_to_overwrite_existing_command_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bin_dir = home / ".local/bin"
            bin_dir.mkdir(parents=True)
            existing = bin_dir / "agent-route"
            existing.write_text("#!/bin/sh\necho custom\n")
            existing.chmod(0o700)
            env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}
            refused = subprocess.run(
                ["/bin/sh", str(REPO / "install.sh")],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(refused.returncode, 1)
            self.assertIn("Refusing to overwrite", refused.stderr)
            self.assertEqual(existing.read_text(), "#!/bin/sh\necho custom\n")
            forced = subprocess.run(
                ["/bin/sh", str(REPO / "install.sh"), "--force"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Linked 15 commands", forced.stdout)
            self.assertTrue(existing.is_symlink())


if __name__ == "__main__":
    unittest.main()
