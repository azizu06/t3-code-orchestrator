#!/usr/bin/env python3
"""Run the full Python and Node test suite under a fresh temporary HOME."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from launchd_guard import launchctl_mutations, write_launchctl_stub

REPO = Path(__file__).resolve().parents[1]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="t3-orch-test-home-") as tmp_home:
        env = dict(os.environ)
        env["HOME"] = tmp_home
        env["PYTHONPATH"] = str(REPO / "src")
        for key in list(env):
            if key.startswith(("T3_ORCHESTRATOR_", "T3_HUB_DELIVER_", "T3CODE_", "AGENT_ROUTE_", "ROUTINE_")):
                env.pop(key, None)
        for key in ("PLAN_WORKER", "CODEX_WORKER", "CODEX_AUTOMATION_ID", "AGENT_DISPATCH_OFF"):
            env.pop(key, None)
        stub_dir = Path(tmp_home) / "launchctl-stub"
        write_launchctl_stub(stub_dir)
        env["PATH"] = str(stub_dir) + os.pathsep + env.get("PATH", "")

        print("Running Python unittest suite under isolated HOME...")
        py = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(REPO / "tests"), "-v"],
            cwd=REPO,
            env=env,
        )
        if py.returncode != 0:
            return py.returncode

        node = shutil.which("node")
        if not node:
            print("ERROR: node is required to run JS adapter tests.", file=sys.stderr)
            return 1

        for script in sorted((REPO / "tests").glob("test_*.mjs")):
            print(f"Running {script.name}...")
            res = subprocess.run([node, str(script)], cwd=REPO, env=env)
            if res.returncode != 0:
                return res.returncode

        mutations = launchctl_mutations(stub_dir)
        if mutations:
            print("ERROR: a test tried to change a launchd service:\n" + "\n".join(mutations), file=sys.stderr)
            return 1

    print("All Python and Node tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
