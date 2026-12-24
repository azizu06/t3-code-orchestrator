#!/usr/bin/env python3
"""Run the full Python and Node test suite under a fresh temporary HOME."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="t3-orch-test-home-") as tmp_home:
        env = dict(os.environ)
        env["HOME"] = tmp_home
        env["PYTHONPATH"] = str(REPO / "src")
        for key in list(env):
            if key.startswith(("T3_ORCHESTRATOR_", "T3_HUB_DELIVER_", "T3CODE_", "AGENT_ROUTE_", "ROUTINE_")):
                env.pop(key, None)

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

    print("All Python and Node tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
