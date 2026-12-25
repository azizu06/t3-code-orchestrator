"""Tests for honest status output, ASK and wake handling, and plan-switch retries."""
from __future__ import annotations

import json
import unittest

from t3_orchestrator import recovery
from t3_orchestrator.ledger import TaskLedger
from t3_orchestrator.protocol import build_envelope
from t3_orchestrator.t3_client import FakeT3Client
from t3_orchestrator.watcher import WatchOptions, climb_question, deliver_pending_wakes, route_answer, watch_cycle
from tests.first_mate_case import FirstMateCase, run_cli


class GapsTests(FirstMateCase):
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

    def test_review_regressions_ask_retry_and_workspace_change(self):
        t3 = FakeT3Client()
        proj = t3.ensure_project(str(self.tmp), title="demo")
        hub_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})["threadId"]
        sm_tid = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})["threadId"]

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
        deliver_pending_wakes(ledger, t3, {"hub": hub_tid, "backend": sm_tid})
        # Only r2 should be sent; r1 should be skipped/acked as superseded
        self.assertEqual(len([s for s in t3.send_log if s["threadId"] == sm_tid and s["message"].startswith("v1")]), 0)
        self.assertEqual(len([s for s in t3.send_log if s["threadId"] == sm_tid and s["message"].startswith("v2")]), 1)

    def test_recheck_blockers_ask_watch_replay_and_switch_retry_effort(self):
        # 2. watch_cycle replay after crash before parent wake & before hub wake preserves state='question'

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
        watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False, deliver_wakes=False))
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
