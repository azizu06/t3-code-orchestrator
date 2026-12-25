"""`first-mate status` and `doctor` report T3 threads, delegated children and unroutable roles."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from t3_orchestrator import first_mate, live_work, plan_failover
from tests.test_health import GROUP, IDS, iso, make_db

NOW = time.time()
OPS = "mcp:launch:" + "2" * 64


class LiveStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = patch.dict(
            os.environ,
            {
                "HOME": tmp.name,
                "T3CODE_HOME": str(self.root / "t3"),
                "T3_ORCHESTRATOR_CONFIG_DIR": str(self.root / "config"),
                "T3_ORCHESTRATOR_STATE_DIR": str(self.root / "state"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        schedule = patch.object(
            first_mate.scheduler,
            "schedule_status",
            return_value={"installed": False, "loaded": False, "backend": "launchd", "path": ""},
        )
        schedule.start()
        self.addCleanup(schedule.stop)
        (self.root / "config").mkdir()
        self.ids = {**IDS, "ops": OPS}
        self.write_hierarchy(list(self.ids))
        (self.root / "t3/userdata").mkdir(parents=True)
        self.db = sqlite3.connect(self.root / "t3/userdata/statev2.sqlite")
        self.addCleanup(self.db.close)
        template = make_db()
        self.db.executescript("\n".join(template.iterdump()))
        template.close()
        self.db.executescript(
            """
            ALTER TABLE orchestration_v2_projection_runs ADD COLUMN completed_at TEXT;
            CREATE TABLE orchestration_v2_projection_turn_items(
                thread_id TEXT, run_id TEXT, type TEXT, status TEXT, ordinal INTEGER, payload_json TEXT);
        """
        )
        for role, thread in self.ids.items():
            self.thread(thread, role)
        self.run_row(self.ids["hub"], "completed")

    def write_hierarchy(self, managed):
        (self.root / "config/hierarchy.json").write_text(
            json.dumps(
                {
                    "hub": "hub",
                    "group": {"id": GROUP, "name": "hub"},
                    "roles": self.ids,
                    "managed_failover_roles": managed,
                }
            )
        )

    def thread(self, thread, title, parent=None, settled=None):
        payload = {"group": {"id": GROUP}, "settledAt": settled, "modelSelection": {"model": "m"}}
        self.db.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,NULL,NULL)",
            (thread, title, "p", "antigravity", None, json.dumps(payload), iso(NOW)),
        )
        if parent:
            self.db.execute(
                "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (parent, thread, "n-" + thread, "antigravity", "running", "delivered", "app_owned", None, None, iso(NOW), "{}"),
            )
        self.db.commit()

    def run_row(self, thread, status, age=60, ordinal=1, error=None):
        self.db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?)",
            (thread, f"r{ordinal}", ordinal, status, "antigravity", iso(NOW - age), '{"modelSelection":{"model":"gem"}}', iso(NOW - age)),
        )
        if error:
            self.db.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,'error','failed',1,?)",
                (thread, f"r{ordinal}", json.dumps({"failure": {"class": error}})),
            )
        self.db.commit()

    def status(self, *flags):
        out = io.StringIO()
        with redirect_stdout(out), patch.object(live_work, "usable_plans", return_value=["claude"]):
            code = first_mate.main(["status", "--offline", *flags])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue()) if "--json" in flags else out.getvalue()

    def test_plan_outage_shows_failed_roles_and_native_children(self):
        self.run_row(self.ids["backend"], "failed", error="usage_limit")
        self.run_row(OPS, "running")
        for number in range(4):
            self.thread(f"child-{number}", f"Crew {number}", parent=self.ids["backend"])
            self.run_row(f"child-{number}", "failed", error="usage_limit")
        self.thread("child-ok", "Crew running", parent=OPS)
        self.run_row("child-ok", "running")
        self.thread("grandchild", "Nested crew", parent="child-ok")
        self.run_row("grandchild", "running")
        text = self.status()
        self.assertIn("In flight (3):", text)
        self.assertIn("Failed / Blocked (5):", text)
        self.assertIn("Crew 0 [failed] crew of backend model=gem error=usage_limit", text)
        self.assertIn("Parallelism: 2 Crew Mates running", text)
        data = self.status("--json")
        self.assertEqual({row["title"] for row in data["threads"]["running"]}, {"ops", "Crew running", "Nested crew"})

    def test_handled_old_and_retried_failures_drop_out(self):
        self.thread("settled", "Settled", parent=OPS, settled=iso(NOW))
        self.run_row("settled", "failed")
        self.thread("old", "Old", parent=OPS)
        self.run_row("old", "failed", age=2 * 86400)
        self.thread("stopped", "Stopped", parent=OPS)
        self.run_row("stopped", "interrupted")
        self.thread("retried", "Retried", parent=OPS)
        self.run_row("retried", "failed")
        self.run_row("retried", "completed", ordinal=2)
        self.assertEqual(self.status("--json")["threads"], {"waiting": [], "running": [], "failed": []})

    def test_child_waiting_for_a_person_is_listed_there(self):
        self.thread("asks", "Asks", parent=OPS)
        self.run_row("asks", "waiting")
        self.db.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('asks','pending')")
        self.db.commit()
        self.assertIn("Waiting on person (1):\n  - Asks [waiting] crew of ops", self.status())

    def test_missing_t3_database_is_stated_instead_of_reported_as_zero(self):
        (self.root / "t3/userdata/statev2.sqlite").unlink()
        self.assertIn("T3 threads outside the ledger: not shown, no local T3 database", self.status())

    def test_status_and_doctor_name_roles_failover_cannot_route(self):
        flags = self.root / "config/plan-failover"
        flags.mkdir()
        (flags / "enable-hub").touch()
        (flags / "enable-mates").touch()
        ledger = plan_failover.failover_state_dir() / "state.json"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({"threads": {"backend": {"unroutable": "unsupported custom selection"}}}))
        self.write_hierarchy(["hub", "backend"])
        expected = "backend (unsupported custom selection), ops (not in managed_failover_roles)"
        self.assertIn("Failover cannot route: " + expected, self.status())
        out = io.StringIO()
        with redirect_stdout(out):
            first_mate.main(["doctor", "--offline"])
        self.assertIn("[WARN] failover_routes: " + expected, out.getvalue())


class ParallelismTests(unittest.TestCase):
    ready = [{"task_id": "t1", "state": "pending", "level": "crew-mate", "thread_id": None}]

    def factor(self, tasks, live=None, free=60.0, plans=("claude",)):
        return live_work.parallelism(
            tasks, live, memory=lambda: free, plans=lambda: None if plans is None else list(plans)
        )

    def test_limiting_factor(self):
        blocked = [{"task_id": "t2", "state": "blocked", "level": "crew-mate", "thread_id": "x"}]
        for tasks, options, expected in (
            (self.ready, {}, "none"),
            (self.ready, {"free": 4.0}, "memory"),
            (self.ready, {"plans": ()}, "quota"),
            (self.ready, {"plans": None}, "none"),
            (self.ready, {"free": None}, "none"),
            (blocked, {}, "dependency"),
            (self.ready + blocked, {}, "none"),
            ([], {"free": 4.0, "plans": ()}, "none"),
        ):
            with self.subTest(expected=expected, options=options):
                self.assertEqual(self.factor(tasks, **options)["limiting_factor"], expected)
        self.assertEqual(self.factor(self.ready, plans=None)["detail"], "quota unread")

    def test_handoff_is_ready_only_while_its_owner_and_crew_are_idle(self):
        tickets = {"job-1": {"owner": "ops", "state": "assigned"}, "job-2": {"owner": "backend", "state": "question"}}
        row = {"thread_id": "c", "role": "ops", "crew": True, "state": "running"}
        idle = self.factor([], {"threads": [], "tickets": tickets})
        self.assertEqual((idle["ready"], idle["held"]), (["job-1"], ["job-2"]))
        busy = self.factor([], {"threads": [row], "tickets": tickets})
        self.assertEqual((busy["ready"], busy["running_crew"]), ([], 1))


if __name__ == "__main__":
    unittest.main()
