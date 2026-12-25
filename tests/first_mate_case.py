"""Shared test case that keeps First Mate tests away from the real HOME and the real schedulers."""
from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import first_mate

SCHEDULER_TOOLS = ("launchctl", "systemctl", "crontab")


def run_cli(argv: list[str], *, client=None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = first_mate.main(argv, client=client)
    return code, out.getvalue(), err.getvalue()


class FirstMateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        real_which = shutil.which
        for patcher in (
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.tmp),
                    "T3_ORCHESTRATOR_CONFIG_DIR": str(self.tmp / "cfg"),
                    "T3_ORCHESTRATOR_STATE_DIR": str(self.tmp / "state"),
                    "T3_ORCHESTRATOR_HIERARCHY": str(self.tmp / "cfg" / "hierarchy.json"),
                    "T3_ORCHESTRATOR_LAUNCHD_LABEL": f"local.t3o.first-mate-watch.test-{self.tmp.name}",
                },
            ),
            patch(
                "t3_orchestrator.scheduler.shutil.which",
                side_effect=lambda name, *args, **kwargs: None
                if name in SCHEDULER_TOOLS
                else real_which(name, *args, **kwargs),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
