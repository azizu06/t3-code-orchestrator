"""Tests for watcher schedule installer, honest status output, tier/quota plan switching, and single-owner arbitration."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest import mock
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

    def test_review_regressions_cron_discovery_crontab_error_tier_lock_ask_retry_and_workspace_change(self):
        # 1. Explicit cron discovered on systemd host + undo keeps disabled file if schedule removal fails
        cron_store = {"text": "0 9 * * * /usr/bin/true\n"}

        def fake_cron_run(cmd, **kwargs):
            if cmd[:2] == ["crontab", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, cron_store["text"], "")
            if cmd[:2] == ["crontab", "-"]:
                cron_store["text"] = kwargs.get("input", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "")

        with mock.patch("t3_orchestrator.scheduler.sys.platform", "linux"), mock.patch(
            "t3_orchestrator.scheduler.shutil.which",
            side_effect=lambda x: f"/usr/bin/{x}" if x in ("systemctl", "crontab") else None,
        ), mock.patch("t3_orchestrator.scheduler.subprocess.run", side_effect=fake_cron_run):
            scheduler.install_schedule(interval_secs=60, backend="cron", apply=True)
            st = scheduler.schedule_status("auto")
            self.assertTrue(st["installed"])
            self.assertEqual(st["backend"], "cron")
            self.assertIn("cron", st["installed_backends"])
            rem = scheduler.remove_schedule("auto")
            self.assertTrue(rem["removed"])
            self.assertIn("cron", rem["removed_backends"])
            self.assertIn("/usr/bin/true", cron_store["text"])

        # Undo preserves off switch if schedule removal fails
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        off_file = self.tmp / "cfg/disabled"
        off_file.write_text("paused\n", encoding="utf-8")
        with mock.patch("t3_orchestrator.scheduler.remove_schedule", side_effect=RuntimeError("still active")):
            with self.assertRaises(RuntimeError):
                first_mate.main(["init", "--undo"])
        self.assertTrue(off_file.exists())
        off_file.unlink()

        # 2. Failed crontab -l (not 'no crontab for') aborts without overwriting
        def failing_crontab(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "crontab: permission denied")

        with mock.patch("t3_orchestrator.scheduler.shutil.which", return_value="/usr/bin/crontab"), mock.patch(
            "t3_orchestrator.scheduler.subprocess.run", side_effect=failing_crontab
        ):
            with self.assertRaises(RuntimeError):
                scheduler.install_schedule(interval_secs=60, backend="cron", apply=True)

        # 3. Opus never downgrades to gemini-4-neon-low, and missing required high effort rejects candidate
        self.assertEqual(recovery.infer_model_tier("gemini-4-neon-low"), "easy")
        providers = [
            {
                "providerInstanceId": "claudeAgent",
                "driverKind": "claudeAgent",
                "models": [{"id": "claude-opus-5-6", "options": [{"id": "effort", "values": ["medium", "high"]}]}],
                "constraints": [],
            },
            {
                "providerInstanceId": "antigravity",
                "driverKind": "antigravity",
                "models": [{"id": "gemini-4-neon-low", "options": [{"id": "thought_level", "values": ["low"]}]}],
                "constraints": [],
            },
            {
                "providerInstanceId": "codex",
                "driverKind": "codex",
                "models": [{"id": "gpt-6.2-sol-high", "options": [{"id": "reasoningEffort", "values": ["low", "medium"]}]}],
                "constraints": [],
            },
        ]
        sel_low = recovery.default_plan_selector(
            {"instanceId": "claudeAgent", "model": "claude-opus-5-6"},
            providers,
            preference_order=["antigravity:gemini-4-neon-low", "codex:gpt-6.2-sol-high"],
        )
        self.assertIsNone(sel_low)

        # 4. Contention test: holding ownership.thread_switch_lock blocks plan_failover.run_cycle from calling configure
        t3 = FakeT3Client()
        proj = t3.ensure_project(str(self.tmp), title="demo")
        hub_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})["threadId"]
        sm_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})["threadId"]
        (self.tmp / "cfg/plan-failover").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg/plan-failover/enable-mates").touch()
        (self.tmp / "cfg/first-mate.json").write_text(
            json.dumps({"version": 1, "plan_switch_owner": "auto", "opt_ins": {"auto_plan_switch": True}}),
            encoding="utf-8",
        )
        (self.tmp / "cfg/hierarchy.json").write_text(
            json.dumps({
                "hub": "hub",
                "group": {"id": "00000000-0000-4000-8000-000000000010", "name": "hub"},
                "roles": {"hub": hub_tid, "backend": sm_tid},
                "managed_failover_roles": ["hub", "backend"],
            }),
            encoding="utf-8",
        )

        class LockStubT3:
            def __init__(self):
                self.configured = []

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
                return {r: "claude" for r in ids}, {r: {"claude", "codex"} for r in ids}

            def call(self, thread_id, op="read", *args, **kwargs):
                if op == "read":
                    return {
                        "thread": {"status": "completed", "latestRunId": "r1", "pendingRequestCount": 0},
                        "selection": plan_failover.PLANS["claude"].selection(False),
                        "latestRun": {"runId": "r1", "status": "completed"},
                        "goalStatus": None,
                        "error": "",
                    }
                self.configured.append((thread_id, op))
                return {"outcome": "ok", "verified": {"selection": kwargs.get("selection")}}

        stub = LockStubT3()
        plans_low = {
            "claude": plan_failover.Quota(percent=0, runway=0, refreshed=900.0, hard_exhaustion=True),
            "codex": plan_failover.Quota(percent=90, runway=7200, refreshed=900.0),
            "devin": plan_failover.Quota(percent=0, runway=0, refreshed=900.0, hard_exhaustion=True),
            "agy": plan_failover.Quota(percent=0, runway=0, refreshed=900.0, hard_exhaustion=True),
            "grok": plan_failover.Quota(percent=0, runway=0, refreshed=900.0, hard_exhaustion=True),
        }
        buf = io.StringIO()
        with ownership.thread_switch_lock(sm_tid) as held:
            self.assertTrue(held)
            with contextlib.redirect_stdout(buf):
                plan_failover.run_cycle(
                    stub,
                    {"hub": hub_tid, "backend": sm_tid},
                    {"backend"},
                    lambda name, sel: plans_low,
                    {},
                    lambda: None,
                    1000.0,
                    True,
                    lambda name: True,
                    set(),
                )
        self.assertEqual(stub.configured, [])
        self.assertIn("switch lock held", buf.getvalue())

        # 5. Interrupted ASK retry heals missing wake instead of stranding worker
        ledger = TaskLedger(self.tmp / "state/mate-audit")
        contract = {
            "goal": "Check ask retry",
            "done_when": [{"kind": "command", "value": "true"}],
            "allowed_scope": ["src/"],
            "effects": "local",
            "delivery": "report",
            "retry_limit": 2,
        }
        ledger.create_task(task_id="ask-retry", owner_role="crew-1", parent_role="backend", level="crew-mate", contract=contract)
        ledger.bind_thread("ask-retry", thread_id=sm_tid)
        from t3_orchestrator.protocol import build_envelope
        from t3_orchestrator.watcher import climb_question, deliver_pending_wakes

        # Simulate crash right after record_envelope(ASK), before enqueue_wake ran
        ledger.record_envelope(
            build_envelope(sender="crew-1", target="backend", sender_level=2, target_level=1, kind="ASK", task_id="ask-retry", body="Need key")
        )
        self.assertEqual([w for w in ledger.pending_wakes() if w.get("task_id") == "ask-retry"], [])
        res_retry = climb_question(ledger, task_id="ask-retry", question="Need key", escalate_to_hub=False)
        self.assertEqual(len(res_retry["wakes"]), 1)

        # 6. Changing --project without --create-threads drops stale cached project_id
        ws_a = self.tmp / "ws_a"
        ws_b = self.tmp / "ws_b"
        ws_a.mkdir()
        ws_b.mkdir()
        code, _, err = run_cli(
            ["init", "--apply", "--project", str(ws_a), "--second-mates", "backend", "--create-threads", "--json"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        cfg_a = json.loads((self.tmp / "cfg/first-mate.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg_a["project_id"])
        code, _, err = run_cli(
            ["init", "--apply", "--project", str(ws_b), "--no-create-threads", "--json"],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        cfg_b = json.loads((self.tmp / "cfg/first-mate.json").read_text(encoding="utf-8"))
        self.assertIsNone(cfg_b["project_id"])

        # Minor 1 & Minor 2: sibling Second Mate task not suppressed by another task's child; superseded DONE wake skipped
        ledger.create_task(task_id="sm-a", owner_role="ops", parent_role="hub", level="second-mate", contract=contract)
        ledger.create_task(task_id="sm-b", owner_role="ops", parent_role="hub", level="second-mate", contract=contract)
        ledger.create_task(task_id="cm-for-a", owner_role="crew-a", parent_role="ops", parent_task_id="sm-a", level="crew-mate", contract=contract)
        self.assertTrue(recovery.task_has_open_children(ledger, ledger.get_task("sm-a")))
        self.assertFalse(recovery.task_has_open_children(ledger, ledger.get_task("sm-b")))

        ledger.create_task(task_id="sup-1", owner_role="crew-s", parent_role="backend", level="crew-mate", contract=contract)
        env1 = build_envelope(sender="crew-s", target="backend", sender_level=2, target_level=1, kind="DONE", task_id="sup-1", body="v1\nEvidence: ok", revision="r1")
        ledger.record_envelope(env1)
        ledger.enqueue_wake(target_role="backend", incident_key="report-ready:sup-1:r1", kind="report_ready", payload={"report_revision": env1.client_request_id, "message": "v1"}, task_id="sup-1")
        env2 = build_envelope(sender="crew-s", target="backend", sender_level=2, target_level=1, kind="DONE", task_id="sup-1", body="v2\nEvidence: ok2", revision="r2")
        ledger.record_envelope(env2)
        ledger.enqueue_wake(target_role="backend", incident_key="report-ready:sup-1:r2", kind="report_ready", payload={"report_revision": env2.client_request_id, "message": "v2"}, task_id="sup-1")
        deliv = deliver_pending_wakes(ledger, t3, {"hub": hub_tid, "backend": sm_tid})
        # Only r2 should be sent; r1 should be skipped/acked as superseded
        self.assertEqual(len([s for s in t3.send_log if s["threadId"] == sm_tid and s["message"].startswith("v1")]), 0)
        self.assertEqual(len([s for s in t3.send_log if s["threadId"] == sm_tid and s["message"].startswith("v2")]), 1)

    def test_recheck_blockers_live_service_stop_ask_watch_replay_and_switch_retry_effort(self):
        # 1a. launchd still loaded after file deletion -> remove_schedule raises
        plist = self.tmp / "Library/LaunchAgents" / f"{scheduler.LAUNCHD_LABEL}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text("<plist/>", encoding="utf-8")

        def launchctl_still_loaded(cmd, **kwargs):
            if cmd[:2] == ["launchctl", "print"]:
                return subprocess.CompletedProcess(cmd, 0, "state = running", "")
            return subprocess.CompletedProcess(cmd, 1, "", "bootout failed")

        with mock.patch("t3_orchestrator.scheduler.shutil.which", return_value="/bin/launchctl"), mock.patch(
            "t3_orchestrator.scheduler.subprocess.run", side_effect=launchctl_still_loaded
        ):
            with self.assertRaises(RuntimeError):
                scheduler.remove_schedule(backend="launchd")

        # 1b. cron verification read failure raises RuntimeError
        calls = {"n": 0}

        def cron_fail_verify(cmd, **kwargs):
            if cmd[:2] == ["crontab", "-l"]:
                calls["n"] += 1
                if calls["n"] == 1:
                    return subprocess.CompletedProcess(cmd, 0, f"{scheduler.CRON_BEGIN}\n* * * * * true\n{scheduler.CRON_END}\n", "")
                return subprocess.CompletedProcess(cmd, 1, "", "crontab: read error")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("t3_orchestrator.scheduler.shutil.which", return_value="/usr/bin/crontab"), mock.patch(
            "t3_orchestrator.scheduler.subprocess.run", side_effect=cron_fail_verify
        ):
            with self.assertRaises(RuntimeError):
                scheduler.remove_schedule(backend="cron")

        # 2. watch_cycle replay after crash before parent wake & before hub wake preserves state='question'
        from t3_orchestrator.watcher import WatchOptions, route_answer, watch_cycle

        t3 = FakeT3Client()
        proj = t3.ensure_project(str(self.tmp), title="demo")
        hub_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})["threadId"]
        sm_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})["threadId"]
        cm_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "crew-q"})["threadId"]
        roles = {"hub": hub_tid, "backend": sm_tid}
        ledger = TaskLedger(self.tmp / "state/mate-audit")
        contract = {
            "goal": "Ask question cleanly",
            "done_when": [{"kind": "command", "value": "true"}],
            "allowed_scope": ["src/"],
            "effects": "local",
            "delivery": "report",
            "retry_limit": 2,
        }
        ledger.create_task(task_id="q-crash", owner_role="crew-q", parent_role="backend", level="crew-mate", contract=contract)
        ledger.bind_thread("q-crash", thread_id=cm_tid)
        t3.simulate_question(cm_tid, "req-99", "Pick a codename")

        # Simulate an older pending wake for req-old sitting in wakes while current ASK envelope is for req-99
        ledger.enqueue_wake(
            target_role="hub",
            incident_key="ask-hub:q-crash:req-old",
            kind="worker_question",
            payload={"request_id": "req-old", "worker_thread_id": cm_tid, "message": "old"},
            task_id="q-crash",
        )
        # Simulate crash right after first ASK envelope was saved (before parent wake and before hub hop/wake)
        ledger.record_envelope(
            build_envelope(
                sender="crew-q",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="ASK",
                task_id="q-crash",
                body="Pick a codename\nRequest-ID: req-99",
                revision="req-99",
            )
        )
        res = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False, deliver_wakes=False))
        self.assertEqual(ledger.get_task("q-crash")["state"], "question")
        self.assertEqual(ledger.get_task("q-crash")["ask_path"], [["crew-q", "backend"], ["backend", "hub"]])
        pending = [w for w in ledger.pending_wakes() if w.get("task_id") == "q-crash" and w["incident_key"].endswith("req-99")]
        self.assertEqual(sorted(w["target_role"] for w in pending), ["backend", "hub"])
        # Answering works because state stayed 'question'
        ans = route_answer(ledger, t3, task_id="q-crash", answer="aurora", request_id="req-99", role_threads=roles)
        self.assertEqual(ans["task_id"], "q-crash")

        # 3a. Plan-switch retry after transport failure preserves required high effort
        t3_sw = FakeT3Client()
        t3_sw.providers = [
            {
                "providerInstanceId": "claudeAgent",
                "driverKind": "claudeAgent",
                "models": [{"id": "claude-opus-5-6", "options": [{"id": "effort", "values": ["medium", "high", "xhigh"]}]}],
                "constraints": [],
            },
            {
                "providerInstanceId": "codex",
                "driverKind": "codex",
                "models": [{"id": "gpt-6.2-sol-high", "options": [{"id": "reasoningEffort", "values": ["medium", "high"]}]}],
                "constraints": [],
            },
        ]
        proj2 = t3_sw.ensure_project(str(self.tmp), title="demo2")
        wt_tid = t3_sw.launch_thread({
            "projectId": proj2["projectId"],
            "title": "crew-sw",
            "modelSelection": {"instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": [{"id": "effort", "value": "high"}]},
        })["threadId"]
        t3_sw.simulate_run_result(wt_tid, "failed", error="429 quota exceeded")
        ledger.create_task(task_id="sw-retry", owner_role="crew-sw", parent_role="hub", level="crew-mate", contract=contract)
        ledger.bind_thread("sw-retry", thread_id=wt_tid, provider_instance="claudeAgent", model="claude-opus-5-6")
        ledger.reserve_attempt("sw-retry", "switch_plan", provider_instance="codex", model="gpt-6.2-sol-high", thread_id=wt_tid)
        r_sw = recovery.recover_task(
            ledger,
            t3_sw,
            "sw-retry",
            opts=recovery.RecoveryOptions(auto_plan_switch=True),
            apply=True,
        )
        self.assertEqual(r_sw["action"], "switched_plan")
        self.assertEqual(r_sw["model_selection"].get("options"), [{"id": "reasoningEffort", "value": "high"}])

        # 3b. When required xhigh effort cannot be satisfied by target capped at high, retry refuses instead of dropping options
        wt_tid_x = t3_sw.launch_thread({
            "projectId": proj2["projectId"],
            "title": "crew-sw-xhigh",
            "modelSelection": {"instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": [{"id": "effort", "value": "xhigh"}]},
        })["threadId"]
        t3_sw.simulate_run_result(wt_tid_x, "failed", error="429 quota exceeded")
        ledger.create_task(task_id="sw-retry-x", owner_role="crew-sw-x", parent_role="hub", level="crew-mate", contract=contract)
        ledger.bind_thread("sw-retry-x", thread_id=wt_tid_x, provider_instance="claudeAgent", model="claude-opus-5-6")
        ledger.reserve_attempt("sw-retry-x", "switch_plan", provider_instance="codex", model="gpt-6.2-sol-high", thread_id=wt_tid_x)
        r_sw_x = recovery.recover_task(
            ledger,
            t3_sw,
            "sw-retry-x",
            opts=recovery.RecoveryOptions(auto_plan_switch=True),
            apply=True,
        )
        self.assertEqual(r_sw_x["action"], "escalated_blocked")
        self.assertEqual(ledger.get_task("sw-retry-x")["state"], "blocked")






if __name__ == "__main__":
    unittest.main()
