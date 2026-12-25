"""Tests for watcher schedule installer, honest status output, tier/quota plan switching, and single-owner arbitration."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import first_mate, ownership, plan_failover, recovery, scheduler
from t3_orchestrator.ledger import TaskLedger
from t3_orchestrator.protocol import build_envelope
from t3_orchestrator.t3_client import FakeT3Client


def run_cli(argv: list[str], *, client=None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = first_mate.main(argv, client=client)
    return code, out.getvalue(), err.getvalue()


class GapsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_env = dict(os.environ)
        os.environ["HOME"] = str(self.tmp)
        os.environ["T3_ORCHESTRATOR_CONFIG_DIR"] = str(self.tmp / "cfg")
        os.environ["T3_ORCHESTRATOR_STATE_DIR"] = str(self.tmp / "state")
        os.environ["T3_ORCHESTRATOR_HIERARCHY"] = str(self.tmp / "cfg" / "hierarchy.json")
        os.environ["PLAN_FAILOVER_CONFIG_DIR"] = str(self.tmp / "cfg" / "plan-failover")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_schedule_launchd_systemd_cron_doctor_and_undo(self):
        # Dry run writes nothing
        code, out, err = run_cli(["schedule", "install", "--backend", "launchd", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["mode"], "dry-run")
        self.assertFalse((self.tmp / "Library/LaunchAgents/local.t3o.first-mate-watch.plist").exists())

        # launchd apply (without calling host launchctl)
        res = scheduler.install_schedule(interval_secs=90, backend="launchd", apply=True, load=False)
        plist_path = Path(res["path"])
        self.assertTrue(plist_path.is_file())
        parsed = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(parsed["StartInterval"], 90)
        self.assertEqual(parsed["Label"], scheduler.LAUNCHD_LABEL)
        st = scheduler.schedule_status(backend="launchd")
        self.assertTrue(st["installed"])
        self.assertEqual(st["interval_secs"], 90)

        # init --undo removes the managed schedule too
        with patch.object(scheduler, "detect_backend", return_value="launchd"), patch.object(
            scheduler.shutil, "which", return_value=None
        ):
            code, out, err = run_cli(["init", "--undo", "--json"])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["schedule_removed"]["removed"])
        self.assertFalse(plist_path.exists())

        # systemd apply and remove
        sres = scheduler.install_schedule(interval_secs=60, backend="systemd", apply=True, load=False)
        self.assertTrue(Path(sres["path"]).is_file())
        self.assertTrue(Path(sres["service_path"]).is_file())
        srm = scheduler.remove_schedule(backend="systemd", unload=False)
        self.assertTrue(srm["removed"])
        self.assertFalse(Path(sres["path"]).exists())

        # cron block strip preserves unrelated user lines
        block = scheduler._build_cron_block(120, "/bin/first-mate", self.tmp / "w.log")
        combined = "0 9 * * * /usr/local/bin/other-job\n" + block
        stripped = scheduler._strip_cron_block(combined)
        self.assertIn("/usr/local/bin/other-job", stripped)
        self.assertNotIn("t3o-first-mate-watch", stripped)

        # doctor warns when watcher_enabled=true and no schedule installed
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg/first-mate.json").write_text(
            json.dumps({"version": 1, "opt_ins": {"watcher_enabled": True}}),
            encoding="utf-8",
        )
        code, out, err = run_cli(["doctor", "--offline", "--json"])
        checks = {c["name"]: c for c in json.loads(out)["checks"]}
        self.assertEqual(checks["schedule"]["status"], "warn")
        self.assertIn("first-mate schedule install --apply", checks["schedule"]["fix"])

    def test_status_honestly_reports_off_on_and_paused(self):
        # Fresh install with all opt-ins off -> OFF, never ACTIVE
        code, out, err = run_cli(["status", "--offline"])
        self.assertEqual(code, 0, err)
        self.assertIn("Automation: OFF (all opt-ins disabled)", out)
        self.assertNotIn("Automation: ACTIVE", out)
        code, jout, _ = run_cli(["status", "--offline", "--json"])
        self.assertEqual(json.loads(jout)["automation_mode"], "off")
        self.assertEqual(json.loads(jout)["enabled_opt_ins"], [])

        # Opting into auto_continue reports ON (auto_continue)
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg/first-mate.json").write_text(
            json.dumps({"version": 1, "opt_ins": {"auto_continue": True, "auto_plan_switch": True}}),
            encoding="utf-8",
        )
        code, out, err = run_cli(["status", "--offline"])
        self.assertEqual(code, 0, err)
        self.assertIn("Automation: ON (auto_continue, auto_plan_switch)", out)

        # Off switch reports PAUSED
        (self.tmp / "cfg/disabled").touch()
        code, out, err = run_cli(["status", "--offline"])
        self.assertIn("Automation: PAUSED (off switch active)", out)

    def test_tier_aware_and_quota_aware_plan_selector(self):
        providers = [
            {
                "providerInstanceId": "claudeAgent",
                "driverKind": "claudeAgent",
                "constraints": [],
                "models": [
                    {"id": "claude-opus-5-6", "options": []},
                    {"id": "claude-haiku-5-5", "options": []},
                ],
            },
            {
                "providerInstanceId": "codex",
                "driverKind": "codex",
                "constraints": [],
                "models": [
                    {"id": "gpt-6.2-sol", "options": []},
                    {"id": "gpt-6.3-astra", "options": []},
                ],
            },
            {
                "providerInstanceId": "acpRegistry_devin",
                "driverKind": "acp",
                "constraints": [],
                "models": [
                    {"id": "swe-2-1-high", "options": []},
                ],
            },
        ]

        # Hard model (opus) NEVER silently drops to weak-only provider
        weak_only = [
            providers[0],
            {
                "providerInstanceId": "codex",
                "driverKind": "codex",
                "constraints": [],
                "models": [{"id": "gpt-6.2-sol", "options": []}],
            },
        ]
        sel_none = recovery.default_plan_selector(
            {"instanceId": "claudeAgent", "model": "claude-opus-5-6"},
            weak_only,
            quota=None,
            route_cfg={},
            preference_order=[],
        )
        self.assertIsNone(sel_none)

        # Hard model moves to matching hard tier model on another provider
        sel_hard = recovery.default_plan_selector(
            {"instanceId": "claudeAgent", "model": "claude-opus-5-6"},
            providers,
            quota=None,
            route_cfg={},
            preference_order=["acpRegistry_devin:swe-2-1-high", "codex:gpt-6.3-astra"],
        )
        self.assertEqual(sel_hard["instanceId"], "acpRegistry_devin")
        self.assertEqual(sel_hard["model"], "swe-2-1-high")

        # Quota-aware path uses agent-route ranking and skips providers below floor
        repo_cfg = Path(__file__).resolve().parents[1] / "examples/config"
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        for name in ("routing.json", "dispatch-rules.json"):
            (self.tmp / "cfg" / name).write_text((repo_cfg / name).read_text(encoding="utf-8"), encoding="utf-8")
        quota_data = {
            "claude": {"all_models": {"effectivePercentRemaining": 2, "selection": {"spendPriority": 10}}},
            "devin": {"included_quota": {"effectivePercentRemaining": 0, "selection": {"spendPriority": 95}}},
            "codex": {"all_models": {"effectivePercentRemaining": 80, "selection": {"spendPriority": 70}}},
        }
        sel_quota = recovery.default_plan_selector(
            {"instanceId": "claudeAgent", "model": "claude-opus-5-6"},
            providers,
            quota=quota_data,
        )
        self.assertEqual(sel_quota["instanceId"], "codex")
        self.assertEqual(sel_quota["model"], "gpt-6.2-sol")

    def test_single_owner_first_mate_and_plan_failover_never_both_act(self):
        t3 = FakeT3Client()
        proj = t3.ensure_project(str(self.tmp), title="demo")
        hub_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})["threadId"]
        sm_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})["threadId"]

        (self.tmp / "cfg/plan-failover").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg/hierarchy.json").write_text(
            json.dumps(
                {
                    "hub": "hub",
                    "group": {"id": "00000000-0000-4000-8000-000000000010", "name": "hub"},
                    "roles": {"hub": hub_tid, "backend": sm_tid},
                    "managed_failover_roles": ["hub", "backend"],
                }
            ),
            encoding="utf-8",
        )
        (self.tmp / "cfg/first-mate.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "plan_switch_owner": "auto",
                    "opt_ins": {"watcher_enabled": True, "auto_plan_switch": True},
                }
            ),
            encoding="utf-8",
        )
        # Case A: plan-failover has enable-mates -> plan-failover owns backend; first-mate yields!
        (self.tmp / "cfg/plan-failover/enable-mates").touch()
        self.assertEqual(ownership.thread_switch_owner(sm_tid, role="backend"), "plan-failover")

        ledger = TaskLedger(self.tmp / "state/mate-audit")
        ledger.create_task(
            task_id="t-own",
            owner_role="backend",
            parent_role="hub",
            level="second-mate",
            contract={
                "goal": "Check owner arbitration",
                "done_when": [{"kind": "command", "value": "true"}],
                "allowed_scope": ["src/"],
                "effects": "local",
                "delivery": "report",
                "retry_limit": 2,
            },
        )
        ledger.bind_thread("t-own", thread_id=sm_tid, provider_instance="codex", model="gpt-6.2-sol")
        t3.simulate_run_result(sm_tid, "failed", error="429 quota exceeded")
        res = recovery.recover_task(
            ledger,
            t3,
            "t-own",
            opts=recovery.RecoveryOptions(auto_plan_switch=True),
            apply=True,
        )
        self.assertEqual(res["action"], "skipped_owned_by_plan_failover")
        self.assertEqual(len(t3.configure_log), 0)

        # Case B: plan_switch_owner = "first-mate" -> first-mate owns backend; plan-failover yields!
        (self.tmp / "cfg/first-mate.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "plan_switch_owner": "first-mate",
                    "opt_ins": {"watcher_enabled": True, "auto_plan_switch": True},
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(ownership.thread_switch_owner(sm_tid, role="backend"), "first-mate")

        # Verify plan_failover.run_cycle skips backend with "owned by first-mate"
        class StubT3:
            def __init__(self):
                self.switches = []

            def snapshot(self, ids):
                return {
                    r: {
                        "thread": {"status": "completed", "latestRunId": "r1"},
                        "selection": {"instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": []},
                        "latestRun": {"runId": "r1", "status": "completed"},
                        "goalStatus": None,
                        "error": "",
                    }
                    for r in ids
                }

            def eligible(self, ids, snaps):
                return {r: "claude" for r in ids}, {r: ["codex"] for r in ids}

            def call(self, thread_id, op="read", **kwargs):
                if op == "read":
                    return {
                        "thread": {"status": "completed", "latestRunId": "r1"},
                        "selection": {"instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": []},
                        "latestRun": {"runId": "r1", "status": "completed"},
                        "goalStatus": None,
                        "error": "",
                    }
                self.switches.append((thread_id, op))
                return {"outcome": "ok"}

        stub = StubT3()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            plan_failover.run_cycle(
                stub,
                {"hub": hub_tid, "backend": sm_tid},
                {"backend"},
                lambda name, sel: {},
                {},
                lambda: None,
                1000.0,
                True,
                lambda name: True,
                set(),
            )
        self.assertIn("backend: owned by first-mate", buf.getvalue())
        self.assertEqual(stub.switches, [])

    def test_report_only_watch_does_not_deliver_queued_wakes(self):
        t3 = FakeT3Client()
        proj = t3.ensure_project(str(self.tmp), title="demo")
        hub_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})["threadId"]
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg/hierarchy.json").write_text(
            json.dumps(
                {
                    "hub": "hub",
                    "group": {"id": "00000000-0000-4000-8000-000000000010", "name": "hub"},
                    "roles": {"hub": hub_tid},
                    "managed_failover_roles": [],
                }
            ),
            encoding="utf-8",
        )
        ledger = TaskLedger(self.tmp / "state/mate-audit")
        ledger.enqueue_wake(
            target_role="hub",
            incident_key="test:pending",
            kind="overdue_ack",
            payload={"detail": "must stay unsent in report-only"},
        )
        sends_before = len(t3.send_log)
        code, out, err = run_cli(["watch", "--report-only"], client=t3)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["wakes"]["sent"], [])
        self.assertEqual(len(t3.send_log), sends_before)

    def test_auto_project_id_immediate_done_wake_and_two_step_ask_escalation(self):
        t3 = FakeT3Client()
        code, _, err = run_cli(
            [
                "init",
                "--apply",
                "--project",
                str(self.tmp),
                "--second-mates",
                "backend",
                "--create-threads",
                "--enable-watcher",
                "--json",
            ],
            client=t3,
        )
        self.assertEqual(code, 0, err)

        # Create + launch Crew Mate WITHOUT passing --project-id (auto-resolved from first-mate.json)
        code, _, err = run_cli(
            [
                "task",
                "create",
                "cm-auto",
                "--owner",
                "crew-auto",
                "--parent",
                "backend",
                "--level",
                "crew-mate",
                "--goal",
                "Auto-resolve project id",
                "--done-cmd",
                "true",
                "--scope",
                "src/",
                "--effects",
                "local",
                "--delivery",
                "branch",
            ],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["task", "launch", "cm-auto"], client=t3)
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["launch"]["threadId"])

        # Step 1: Crew Mate asks parent (backend) -> queues wake for backend
        code, _, err = run_cli(["task", "ask", "cm-auto", "--body", "Which codename?"], client=t3)
        self.assertEqual(code, 0, err)
        ledger = TaskLedger(self.tmp / "state/mate-audit")
        self.assertTrue(any(w["target_role"] == "backend" and w["kind"] == "worker_question" for w in ledger.pending_wakes()))

        # Step 2: Second Mate (backend) escalates open question to hub without duplicate hop error
        code, _, err = run_cli(
            ["task", "ask", "cm-auto", "--escalate-to-hub", "--body", "Need human codename"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(any(w["target_role"] == "hub" and w["kind"] == "worker_question" for w in ledger.pending_wakes()))

        # Step 3: Hub answers -> returns to worker
        code, _, err = run_cli(["task", "answer", "cm-auto", "--body", "Use aurora"], client=t3)
        self.assertEqual(code, 0, err)

        # Step 4: Crew Mate sends DONE -> immediately enqueues report_ready wake for backend
        code, _, err = run_cli(
            ["task", "done", "cm-auto", "--body", "Done", "--evidence", "pytest passed"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(any(w["target_role"] == "backend" and w["kind"] == "report_ready" for w in ledger.pending_wakes()))

        # Step 5: first-mate start shows project_root and bound_roles
        code, out, err = run_cli(["start", "--role", "hub", "--offline", "--json"], client=t3)
        self.assertEqual(code, 0, err)
        digest = json.loads(out)
        self.assertEqual(digest["project_root"], str(self.tmp.resolve()))
        self.assertEqual(digest["second_mates"], ["backend"])

    def test_second_mate_waiting_on_open_child_is_healthy_and_idle_ask_stays_question(self):
        t3 = FakeT3Client()
        proj = t3.ensure_project(str(self.tmp), title="demo")
        hub_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})["threadId"]
        sm_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})["threadId"]
        cm_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "crew-1"})["threadId"]
        roles = {"hub": hub_tid, "backend": sm_tid}

        ledger = TaskLedger(self.tmp / "state/mate-audit")
        contract = {
            "goal": "Implement release info",
            "done_when": [{"kind": "command", "value": "true"}],
            "allowed_scope": ["src/"],
            "effects": "local",
            "delivery": "branch",
            "retry_limit": 2,
        }
        ledger.create_task(task_id="sm-1", owner_role="backend", parent_role="hub", level="second-mate", contract=contract)
        ledger.bind_thread("sm-1", thread_id=sm_tid)
        ledger.set_state("sm-1", "active")
        ledger.create_task(
            task_id="cm-1",
            owner_role="crew-1",
            parent_role="backend",
            parent_task_id="sm-1",
            level="crew-mate",
            contract=contract,
        )
        ledger.bind_thread("cm-1", thread_id=cm_tid)
        ledger.set_state("cm-1", "active")

        # Second Mate ended its turn cleanly while Crew Mate is working; Crew Mate asked via CLI (even while still finishing its turn!)
        t3.simulate_run_result(sm_tid, "completed")
        t3.threads[cm_tid].status = "running"
        from t3_orchestrator.watcher import WatchOptions, climb_question, watch_cycle

        climb_question(ledger, task_id="cm-1", question="What codename?", escalate_to_hub=False)
        # Cycle 1: Crew Mate still running its closing text right after CLI `task ask`
        res1 = watch_cycle(
            ledger,
            t3,
            roles,
            opts=WatchOptions(report_only=False, auto_continue=True, deliver_wakes=False),
        )
        self.assertEqual(res1["actions"], [])
        self.assertEqual(ledger.get_task("cm-1")["state"], "question")

        # Cycle 2: Crew Mate finishes its turn and waits idle for ANSWER
        t3.simulate_run_result(cm_tid, "completed")
        res2 = watch_cycle(
            ledger,
            t3,
            roles,
            opts=WatchOptions(report_only=False, auto_continue=True, deliver_wakes=False),
        )
        # Neither Second Mate (waiting on open child) nor Crew Mate (paused on ASK) should be continued!
        self.assertEqual(res2["actions"], [])
        self.assertEqual(ledger.get_task("sm-1")["state"], "active")
        self.assertEqual(ledger.get_task("cm-1")["state"], "question")




if __name__ == "__main__":
    unittest.main()
