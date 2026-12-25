"""End-to-end tests for all 10 required First Mate scenarios against FakeT3Client."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from t3_orchestrator.ledger import LedgerError, TaskLedger
from t3_orchestrator.protocol import ProtocolError, build_envelope
from t3_orchestrator.recovery import RecoveryOptions, recover_task
from t3_orchestrator.t3_client import FakeT3Client
from t3_orchestrator.watcher import WatchOptions, deliver_pending_wakes, route_answer, watch_cycle


def contract(**overrides):
    base = {
        "goal": "Implement parser fix",
        "done_when": [{"kind": "command", "value": "python3 -m unittest"}],
        "allowed_scope": ["src/", "tests/"],
        "effects": "local",
        "delivery": "pr",
        "retry_limit": 2,
    }
    base.update(overrides)
    return base


class FirstMateE2ETests(unittest.TestCase):
    def setup_fleet(self, tmp: str):
        ledger = TaskLedger(Path(tmp))
        t3 = FakeT3Client()
        proj = t3.ensure_project("/tmp/demo-repo", title="demo")
        hub = t3.launch_thread({"projectId": proj["projectId"], "title": "hub"})
        sm = t3.launch_thread({"projectId": proj["projectId"], "title": "backend"})
        roles = {"hub": hub["threadId"], "backend": sm["threadId"]}
        return ledger, t3, proj["projectId"], roles

    def spawn_worker(self, ledger: TaskLedger, t3: FakeT3Client, proj_id: str, task_id: str, **c_overrides):
        ledger.create_task(
            task_id=task_id,
            owner_role=f"crew-{task_id}",
            parent_role="backend",
            level="crew-mate",
            contract=contract(**c_overrides),
        )
        launched = t3.launch_thread(
            {
                "projectId": proj_id,
                "title": f"crew-{task_id}",
                "modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol"},
                "workspaceStrategy": {"type": "worktree", "branch": f"fm/{task_id}"},
                "message": f"[backend] TASK: [id={task_id}] Do work",
            }
        )
        ledger.bind_thread(
            task_id,
            thread_id=launched["threadId"],
            run_id=launched["runId"],
            worktree_path=launched["worktreePath"],
            branch=launched["branch"],
            provider_instance="codex",
            model="gpt-6.2-sol",
        )
        ledger.record_envelope(
            build_envelope(
                sender="backend",
                target=f"crew-{task_id}",
                sender_level=1,
                target_level=2,
                kind="TASK",
                task_id=task_id,
                body="Do work",
            )
        )
        ledger.record_envelope(
            build_envelope(
                sender=f"crew-{task_id}",
                target="backend",
                sender_level=2,
                target_level=1,
                kind="ACK",
                task_id=task_id,
                body="Starting",
            )
        )
        return launched["threadId"]

    # Scenario 1: Person -> First Mate -> Second Mate -> Crew Mate -> checked result back up
    def test_01_full_hierarchy_checked_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, _ = self.setup_fleet(tmp)
            ledger.create_task(
                task_id="req-1",
                owner_role="backend",
                parent_role="hub",
                level="second-mate",
                contract=contract(),
            )
            ledger.record_envelope(
                build_envelope(
                    sender="hub", target="backend", sender_level=0, target_level=1,
                    kind="TASK", task_id="req-1", body="Fix parser",
                )
            )
            ledger.create_task(
                task_id="req-1-crew",
                parent_task_id="req-1",
                owner_role="crew-1",
                parent_role="backend",
                level="crew-mate",
                contract=contract(),
            )
            worker_tid = t3.launch_thread({"projectId": proj_id, "title": "crew-1", "message": "work"})["threadId"]
            ledger.bind_thread("req-1-crew", thread_id=worker_tid)
            done_crew = build_envelope(
                sender="crew-1", target="backend", sender_level=2, target_level=1,
                kind="DONE", task_id="req-1-crew", body="Fixed.\nEvidence: unittest passed",
            )
            ledger.record_envelope(done_crew)
            ledger.verify_task(
                "req-1-crew",
                verifier_role="backend",
                checks_passed=True,
                detail="ran tests",
                report_revision=done_crew.client_request_id,
            )
            ledger.deliver_task("req-1-crew", summary="Crew verified")

            done_sm = build_envelope(
                sender="backend", target="hub", sender_level=1, target_level=0,
                kind="DONE", task_id="req-1", body="Parser fixed.\nEvidence: PR #10 CI green",
            )
            ledger.record_envelope(done_sm)
            ledger.verify_task(
                "req-1",
                verifier_role="hub",
                checks_passed=True,
                detail="PR #10 CI green",
                report_revision=done_sm.client_request_id,
            )
            final = ledger.deliver_task("req-1", summary="Parser fix ready in PR #10")
            self.assertEqual(final["state"], "delivered")

    # Scenario 2: Crew Mate fails mid-task -> continued once, finishes, one result, no duplicate worker
    def test_02_worker_fails_mid_task_continued_once_no_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)
            wtid = self.spawn_worker(ledger, t3, proj_id, "t2")
            launches_before = len(t3.launch_log)
            t3.simulate_run_result(wtid, "failed", error="503 service unavailable")

            res = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_continue=True),
                now=1000.0,
            )
            self.assertEqual(res["actions"][0]["action"], "continued")
            self.assertEqual(len(t3.launch_log), launches_before)  # no duplicate worker launched
            self.assertEqual(ledger.get_task("t2")["attempts"], 1)

            # Worker finishes on continuation and reports DONE once
            t3.simulate_run_result(wtid, "completed")
            done_t2 = build_envelope(
                sender="crew-t2", target="backend", sender_level=2, target_level=1,
                kind="DONE", task_id="t2", body="Done.\nEvidence: pytest green",
            )
            ledger.record_envelope(done_t2)
            ledger.verify_task(
                "t2",
                verifier_role="backend",
                checks_passed=True,
                detail="pytest green",
                report_revision=done_t2.client_request_id,
            )
            delivered = ledger.deliver_task("t2", summary="t2 done")
            self.assertEqual(delivered["state"], "delivered")

    # Scenario 3: Quota runs out -> moves to eligible plan with work intact (plus fallback to replace if refused)
    def test_03_quota_exhausted_switches_plan_with_work_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)
            wtid = self.spawn_worker(ledger, t3, proj_id, "t3")
            original_wt = ledger.get_task("t3")["worktree_path"]
            t3.simulate_run_result(wtid, "failed", error="429 quota exceeded for codex")

            res = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_plan_switch=True, auto_replace=True),
                now=1000.0,
            )
            self.assertEqual(res["actions"][0]["action"], "switched_plan")
            self.assertEqual(t3.threads[wtid].model_selection["instanceId"], "claudeAgent")
            self.assertEqual(ledger.get_task("t3")["worktree_path"], original_wt)
            self.assertEqual(ledger.get_task("t3")["thread_id"], wtid)

            # Also verify Step 4 fallback when T3 refuses in-place configure
            wtid2 = self.spawn_worker(ledger, t3, proj_id, "t3b")
            wt2_path = ledger.get_task("t3b")["worktree_path"]
            t3.threads[wtid2].refuse_configure = True
            t3.simulate_run_result(wtid2, "failed", error="rate limit 429")
            res2 = recover_task(
                ledger, t3, "t3b",
                opts=RecoveryOptions(auto_plan_switch=True, auto_replace=True),
                apply=True,
                now=1100.0,
            )
            self.assertEqual(res2["action"], "replaced")
            self.assertTrue(t3.threads[wtid2].archived)
            self.assertEqual(ledger.get_task("t3b")["worktree_path"], wt2_path)
            self.assertNotEqual(ledger.get_task("t3b")["thread_id"], wtid2)

    # Scenario 4: Watcher killed between send and record -> rerun sends nothing twice
    def test_04_watcher_crash_between_send_and_record_no_duplicate_send(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, _, roles = self.setup_fleet(tmp)
            ledger.enqueue_wake(
                target_role="hub",
                incident_key="inc-crash-1",
                kind="worker_failed",
                payload={"detail": "worker failed"},
            )
            t3.fail_after_next_send = True  # server commits send, then reply is lost before DB record!
            first = deliver_pending_wakes(ledger, t3, roles, now=1000.0)
            self.assertEqual(len(first["unconfirmed"]), 1)
            self.assertEqual(len(t3.send_log), 1)
            self.assertIsNone(ledger.pending_wakes()[0]["sent_at"])

            # Watcher restarts and reruns with same durable wake + same clientRequestId
            second = deliver_pending_wakes(ledger, t3, roles, now=1005.0)
            self.assertEqual(len(second["sent"]), 1)
            self.assertEqual(len(t3.send_log), 1)  # deduplicated by clientRequestId, NOT sent twice!
            self.assertIsNotNone(ledger.pending_wakes()[0]["sent_at"])

    # Scenario 5: Retry limit reached -> one BLOCKED reaches First Mate
    def test_05_retry_limit_escalates_one_blocked_to_first_mate(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)
            wtid = self.spawn_worker(ledger, t3, proj_id, "t5", retry_limit=1)
            t3.simulate_run_result(wtid, "failed", error="500 internal error")

            # Attempt 1 continues
            r1 = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_continue=True),
                now=1000.0,
            )
            self.assertEqual(r1["actions"][0]["action"], "continued")

            # Fails again -> retry limit (1/1) reached -> BLOCKED escalates to backend AND hub
            t3.simulate_run_result(wtid, "failed", error="500 internal error again")
            r2 = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_continue=True),
                now=1100.0,
            )
            self.assertEqual(r2["actions"][0]["action"], "escalated_blocked")
            self.assertEqual(ledger.get_task("t5")["state"], "blocked")
            hub_msgs = [m for m in t3.send_log if m["threadId"] == roles["hub"]]
            self.assertEqual(len(hub_msgs), 1)
            self.assertIn("BLOCKED", hub_msgs[0]["message"])

            # Subsequent watch cycles do NOT escalate again
            r3 = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_continue=True),
                now=1200.0,
            )
            hub_msgs_after = [m for m in t3.send_log if m["threadId"] == roles["hub"]]
            self.assertEqual(len(hub_msgs_after), 1)

    # Scenario 6: External-effect task fails -> no automatic restart
    def test_06_external_effect_task_never_auto_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)
            wtid = self.spawn_worker(ledger, t3, proj_id, "t6", effects="external", retry_limit=2)
            sends_before = len(t3.send_log)
            t3.simulate_run_result(wtid, "failed", error="503 timeout during external deploy")

            res = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_continue=True, auto_plan_switch=True, auto_replace=True),
                now=1000.0,
            )
            self.assertEqual(res["actions"][0]["action"], "escalated_blocked")
            self.assertEqual(ledger.get_task("t6")["attempts"], 0)
            worker_sends = [m for m in t3.send_log[sends_before:] if m["threadId"] == wtid]
            self.assertEqual(worker_sends, [])

    # Scenario 7: Worker question climbs to First Mate and answer returns to the right worker
    def test_07_worker_question_climbs_and_answer_returns_to_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)
            wtid = self.spawn_worker(ledger, t3, proj_id, "t7")
            t3.simulate_question(wtid, "req-port", "Which port should the service bind?")

            res = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_continue=True),
                now=1000.0,
            )
            self.assertEqual(res["actions"][0]["action"], "question_escalated")
            self.assertEqual(ledger.get_task("t7")["attempts"], 0)  # NOT restarted!
            hub_msgs = [m for m in t3.send_log if m["threadId"] == roles["hub"]]
            self.assertEqual(len(hub_msgs), 1)
            self.assertIn("Which port", hub_msgs[0]["message"])

            routed = route_answer(
                ledger, t3,
                task_id="t7",
                answer="Use port 8080",
                request_id="req-port",
                answers_map={"port": "8080"},
                role_threads=roles,
                now=1050.0,
            )
            self.assertEqual(routed["legs"], ["hub->backend", "backend->crew-t7"])
            self.assertEqual(t3.threads[wtid].pending_questions, {})
            self.assertEqual(ledger.get_task("t7")["state"], "active")

    # Scenario 8: First Mate thread replaced -> state rebuilds full picture from ledger + T3
    def test_08_ledger_survives_first_mate_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger1, t3, proj_id, roles = self.setup_fleet(tmp)
            wtid = self.spawn_worker(ledger1, t3, proj_id, "t8")
            t3.simulate_question(wtid, "req-8", "Confirm region?")
            watch_cycle(ledger1, t3, roles, opts=WatchOptions(report_only=False), now=1000.0)

            # Simulate brand-new First Mate process opening the same SQLite ledger on disk
            ledger2 = TaskLedger(Path(tmp))
            open_tasks = ledger2.list_tasks(include_terminal=False)
            hub_wakes = ledger2.pending_wakes(target_role="hub")
            incidents = ledger2.open_incidents()
            self.assertEqual(len(open_tasks), 1)
            self.assertEqual(open_tasks[0]["state"], "question")
            self.assertEqual(len(hub_wakes), 1)
            self.assertEqual(len(incidents), 1)

    # Scenario 9: T3 unreachable -> nothing is restarted or declared dead
    def test_09_t3_unreachable_restarts_nothing_and_marks_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)
            self.spawn_worker(ledger, t3, proj_id, "t9")
            t3.reachable = False

            res = watch_cycle(
                ledger, t3, roles,
                opts=WatchOptions(report_only=False, auto_continue=True, auto_plan_switch=True, auto_replace=True),
                now=1000.0,
            )
            self.assertEqual(res["status"], "unknown")
            self.assertFalse(res["t3_reachable"])
            self.assertEqual(ledger.get_task("t9")["attempts"], 0)
            self.assertEqual(ledger.get_task("t9")["state"], "active")

    # Scenario 10: DONE without evidence or with failing check is not reported as finished
    def test_10_done_without_evidence_or_failing_check_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, _ = self.setup_fleet(tmp)
            self.spawn_worker(ledger, t3, proj_id, "t10")
            with self.assertRaises(ProtocolError):
                build_envelope(
                    sender="crew-t10", target="backend", sender_level=2, target_level=1,
                    kind="DONE", task_id="t10", body="Finished, trust me.",
                )
            done_t10 = build_envelope(
                sender="crew-t10", target="backend", sender_level=2, target_level=1,
                kind="DONE", task_id="t10", body="Finished.\nEvidence: ran build",
            )
            ledger.record_envelope(done_t10)
            # Still reported -> cannot deliver!
            with self.assertRaises(LedgerError):
                ledger.deliver_task("t10", summary="All done")
            # Verification fails -> still cannot deliver!
            ledger.verify_task(
                "t10",
                verifier_role="backend",
                checks_passed=False,
                detail="tests failed",
                report_revision=done_t10.client_request_id,
            )
            with self.assertRaises(LedgerError):
                ledger.deliver_task("t10", summary="All done")

    def test_11_review_regressions_reconcile_pending_fresh_session_sanitization_and_question_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)

            # 1. Replacement preserves original runtimeMode and embeds full contract in worker message
            wtid = self.spawn_worker(ledger, t3, proj_id, "t11-rep", retry_limit=2)
            t3.threads[wtid].runtime_mode = "auto-accept-edits"
            t3.threads[wtid].refuse_configure = True
            t3.simulate_run_result(wtid, "failed", error="429 quota exceeded")
            rep = recover_task(
                ledger, t3, "t11-rep",
                opts=RecoveryOptions(auto_plan_switch=True, auto_replace=True),
                apply=True,
                now=1000.0,
            )
            self.assertEqual(rep["action"], "replaced")
            self.assertEqual(rep["runtime_mode"], "auto-accept-edits")
            new_thread = t3.threads[rep["thread_id"]]
            self.assertEqual(new_thread.runtime_mode, "auto-accept-edits")
            self.assertIn("Allowed scope: src/, tests/", new_thread.messages[0]["text"])
            self.assertIn("Effects: local | Delivery: pr", new_thread.messages[0]["text"])

            # 2. Lost reply on final attempt reconciles instead of emitting false BLOCKED
            wtid2 = self.spawn_worker(ledger, t3, proj_id, "t11-lost", retry_limit=1)
            t3.simulate_run_result(wtid2, "failed", error="503 timeout")
            t3.fail_after_next_send = True
            r1 = recover_task(ledger, t3, "t11-lost", opts=RecoveryOptions(auto_continue=True), apply=True, now=1000.0)
            self.assertEqual(r1["action"], "delivery_unconfirmed")
            # Next cycle sees the message already landed in T3 -> reconciles without false BLOCKED
            r2 = recover_task(ledger, t3, "t11-lost", opts=RecoveryOptions(auto_continue=True), apply=True, now=1010.0)
            self.assertEqual(r2["action"], "reconciled_pending")
            self.assertNotEqual(ledger.get_task("t11-lost")["state"], "blocked")

            # 3. Fresh auth session (cleared sent_requests cache) still deduplicates via thread message receipt
            w, _ = ledger.enqueue_wake(
                target_role="hub", incident_key="fresh-sess-1", kind="worker_failed", payload={"detail": "boom"}
            )
            t3.fail_after_next_send = True
            deliver_pending_wakes(ledger, t3, roles, now=1000.0)
            t3.sent_requests.clear()  # Simulate brand new auth session on T3
            sends_before = len(t3.send_log)
            deliver_pending_wakes(ledger, t3, roles, now=1005.0)
            self.assertEqual(len(t3.send_log), sends_before)  # Reconciled from thread messages, no duplicate!

            # 4. Incident clears on healthy and re-alerts on a new run failure
            wtid3 = self.spawn_worker(ledger, t3, proj_id, "t11-inc")
            t3.simulate_run_result(wtid3, "failed", error="Bearer secret-tok-123 at /Users/someone/secret.py")
            w1 = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True), now=1000.0)
            self.assertEqual(len(w1["alerts"]), 1)
            # Alert payload is sanitized
            wake_payload = ledger.pending_wakes(target_role="backend")[-1]["payload"]["detail"]
            self.assertNotIn("secret-tok-123", wake_payload)
            self.assertNotIn("/Users/someone", wake_payload)
            # Healthy clears the open worker incident
            t3.simulate_run_result(wtid3, "running", started_at=1050.0)
            watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True), now=1060.0)
            self.assertEqual([i for i in ledger.open_incidents() if i["task_id"] == "t11-inc"], [])

            # 5. Untracked request_id cannot answer/close a bound question
            wtid4 = self.spawn_worker(ledger, t3, proj_id, "t11-q")
            t3.simulate_question(wtid4, "req-real", "Proceed?")
            watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False), now=1000.0)
            with self.assertRaises(LedgerError):
                route_answer(ledger, t3, task_id="t11-q", answer="Yes", request_id="req-wrong", role_threads=roles)
            self.assertEqual(ledger.get_task("t11-q")["state"], "question")

            # 6. Question answered directly in T3 UI, then second question arrives -> no crash, climbs cleanly
            t3.threads[wtid4].pending_questions.clear()
            t3.threads[wtid4].status = "running"
            watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False), now=1010.0)
            self.assertEqual(ledger.get_task("t11-q")["state"], "active")
            t3.simulate_question(wtid4, "req-second", "Second question?")
            q2 = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False), now=1020.0)
            self.assertEqual(q2["actions"][-1]["action"], "question_escalated")
            self.assertEqual(q2["actions"][-1]["request_id"], "req-second")

            # 7. Approval clears on healthy, and a second approval alerts again
            wtid5 = self.spawn_worker(ledger, t3, proj_id, "t11-appr")
            t3.simulate_approval(wtid5, "appr-1", "Run deploy?")
            a1 = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False), now=1000.0)
            self.assertTrue(any(k.startswith("approval:t11-appr:") for k in a1["alerts"]))
            t3.threads[wtid5].pending_approvals.clear()
            t3.threads[wtid5].status = "running"
            watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False), now=1010.0)
            t3.simulate_approval(wtid5, "appr-2", "Run second deploy?")
            a2 = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=False), now=1020.0)
            self.assertTrue(any(k.startswith("approval:t11-appr:") for k in a2["alerts"]))

            # 8. Lost launch_thread reply + fresh auth session reconciles without duplicate worker
            wtid6 = self.spawn_worker(ledger, t3, proj_id, "t11-dup", retry_limit=2)
            t3.threads[wtid6].refuse_configure = True
            t3.simulate_run_result(wtid6, "failed", error="429 quota exceeded")
            launches_before = len(t3.launch_log)
            t3.fail_after_next_launch = True
            l1 = recover_task(
                ledger, t3, "t11-dup",
                opts=RecoveryOptions(auto_plan_switch=True, auto_replace=True),
                apply=True,
                now=1000.0,
            )
            self.assertEqual(l1["action"], "launch_unconfirmed")
            self.assertEqual(len(t3.launch_log), launches_before + 1)
            # Add 30 newer activity items on the launched replacement thread to push Attempt-ID past tail window
            rep_tid = t3.launch_log[-1]["threadId"]
            for idx in range(30):
                t3.threads[rep_tid].items.append({"id": f"noise-{idx}", "type": "log", "text": f"step {idx}"})
            t3.sent_requests.clear()  # Simulate fresh auth session
            l2 = recover_task(
                ledger, t3, "t11-dup",
                opts=RecoveryOptions(auto_plan_switch=True, auto_replace=True),
                apply=True,
                now=1010.0,
            )
            self.assertEqual(l2["action"], "reconciled_pending")
            self.assertEqual(len(t3.launch_log), launches_before + 1)  # Zero duplicate launch!

            # 9. Idle/settled un-ACKed worker alerts overdue-ack once and does not re-alert every cycle,
            #    while an actively running owner is not alerted as late.
            ledger.create_task(
                task_id="t11-noack",
                owner_role="crew-noack",
                parent_role="backend",
                level="crew-mate",
                contract=contract(),
                now=100.0,
            )
            noack_launch = t3.launch_thread({"projectId": proj_id, "title": "crew-noack", "message": "go"})
            ledger.bind_thread("t11-noack", thread_id=noack_launch["threadId"], run_id=noack_launch["runId"], now=100.0)
            ledger.record_envelope(
                build_envelope(
                    sender="backend", target="crew-noack", sender_level=1, target_level=2,
                    kind="TASK", task_id="t11-noack", body="go",
                ),
                now=100.0,
            )
            # While the owner/worker run is actively running, no false overdue-ack alert fires
            t3.simulate_run_result(noack_launch["threadId"], "running", started_at=100.0)
            oa_active = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True, ack_timeout_secs=60), now=200.0)
            self.assertNotIn("overdue-ack:t11-noack", oa_active["alerts"])
            # Once idle/completed without ACKing, overdue-ack fires once and stays silent on next cycle
            t3.simulate_run_result(noack_launch["threadId"], "completed")
            oa1 = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True, ack_timeout_secs=60), now=210.0)
            self.assertIn("overdue-ack:t11-noack", oa1["alerts"])
            oa2 = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True, ack_timeout_secs=60), now=260.0)
            self.assertNotIn("overdue-ack:t11-noack", oa2["alerts"])

    def test_12_alert_text_cause_preserved_active_owner_and_grouping(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, t3, proj_id, roles = self.setup_fleet(tmp)

            # Two assigned tasks on the same owner (backend): while backend's thread is running, zero alerts fire
            for tid in ("t12-a", "t12-b"):
                ledger.create_task(
                    task_id=tid,
                    owner_role="backend",
                    parent_role="hub",
                    level="second-mate",
                    contract=contract(),
                    now=100.0,
                )
                ledger.bind_thread(tid, thread_id=roles["backend"], now=100.0)
                ledger.record_envelope(
                    build_envelope(
                        sender="hub", target="backend", sender_level=0, target_level=1,
                        kind="TASK", task_id=tid, body="work",
                    ),
                    now=100.0,
                )
            t3.simulate_run_result(roles["backend"], "running", started_at=100.0)
            w_running = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True, ack_timeout_secs=60), now=800.0)
            self.assertEqual(w_running["alerts"], [])

            # Once backend settles without ACKing either task, BOTH consolidate into ONE hub wake
            # whose message names event, task, owner, and age for each task.
            t3.simulate_run_result(roles["backend"], "completed")
            hub_msgs_before = len(t3.threads[roles["hub"]].messages)
            w_idle = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True, ack_timeout_secs=60), now=820.0)
            self.assertEqual(len(w_idle["alerts"]), 2)
            self.assertEqual(len(t3.threads[roles["hub"]].messages), hub_msgs_before + 1)
            msg = t3.threads[roles["hub"]].messages[-1]["text"]
            self.assertIn("event=overdue_ack", msg)
            self.assertIn("task=t12-a", msg)
            self.assertIn("task=t12-b", msg)
            self.assertIn("owner=backend", msg)
            self.assertIn("age=12m", msg)

            # Clearing an incident preserves its cause even after the same key recurs later
            ledger.clear_incident("overdue-ack:t12-a", now=900.0)
            ledger.record_incident(
                "overdue-ack:t12-a",
                kind="overdue_ack",
                detail="event=overdue_ack task=t12-a owner=backend age=20m: recurrence",
                task_id="t12-a",
                now=1000.0,
            )
            history = ledger.list_incidents(include_cleared=True)
            matching = [i for i in history if i["incident_key"] == "overdue-ack:t12-a"]
            self.assertEqual(len(matching), 2)
            self.assertTrue(any(i["cleared_at"] == 900.0 for i in matching))
            self.assertTrue(any(i["cleared_at"] is None for i in matching))

            # Pre-upgrade cleared incidents in `incidents` migrate into `incident_history` on open
            with ledger._write_tx() as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO incidents (
                        incident_key, task_id, kind, detail, first_seen, last_seen, notified_at, cleared_at
                    ) VALUES (?,?,?,?,?,?,?,?)""",
                    ("legacy-inc:t12-a", "t12-a", "overdue_ack", "legacy cleared cause", 10.0, 20.0, 20.0, 30.0),
                )
            reopened = TaskLedger(Path(tmp))
            reopened.record_incident("legacy-inc:t12-a", kind="overdue_ack", detail="new recurrence", task_id="t12-a", now=40.0)
            legacy_rows = [i for i in reopened.list_incidents(include_cleared=True) if i["incident_key"] == "legacy-inc:t12-a"]
            self.assertEqual(len(legacy_rows), 2)
            self.assertTrue(any(i["cleared_at"] == 30.0 and i["detail"] == "legacy cleared cause" for i in legacy_rows))

            # Interrupted wake insert leaves incident unnotified so retry still emits the wake
            orig_enqueue = ledger.enqueue_wake

            def fail_once(**kwargs):
                ledger.enqueue_wake = orig_enqueue
                raise RuntimeError("simulated crash before wake insert")

            ledger.enqueue_wake = fail_once
            with self.assertRaises(RuntimeError):
                watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True, ack_timeout_secs=60), now=1010.0)
            # Retry succeeds and emits the wake!
            w_retry = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True, ack_timeout_secs=60), now=1020.0)
            self.assertIn("overdue-ack:t12-a", w_retry["alerts"])
            self.assertTrue(len(w_retry["wakes"]["sent"]) >= 1)

            # Two tasks on the same owner awaiting approval consolidate into ONE hub wake
            a1_tid = t3.launch_thread({"projectId": proj_id, "title": "appr-a", "message": "go"})["threadId"]
            a2_tid = t3.launch_thread({"projectId": proj_id, "title": "appr-b", "message": "go"})["threadId"]
            for tid, th_id in (("t12-ap1", a1_tid), ("t12-ap2", a2_tid)):
                ledger.create_task(
                    task_id=tid,
                    owner_role="backend",
                    parent_role="hub",
                    level="second-mate",
                    contract=contract(),
                    now=1100.0,
                )
                ledger.bind_thread(tid, thread_id=th_id, now=1100.0)
                ledger.record_envelope(
                    build_envelope(
                        sender="hub", target="backend", sender_level=0, target_level=1,
                        kind="TASK", task_id=tid, body="work",
                    ),
                    now=1100.0,
                )
                ledger.record_envelope(
                    build_envelope(
                        sender="backend", target="hub", sender_level=1, target_level=0,
                        kind="ACK", task_id=tid, body="on it",
                    ),
                    now=1100.0,
                )
                t3.simulate_approval(th_id, f"ap-{tid}", f"Approve {tid}?")
            hub_before_ap = len(t3.threads[roles["hub"]].messages)
            w_ap = watch_cycle(ledger, t3, roles, opts=WatchOptions(report_only=True), now=1200.0)
            self.assertEqual(len(w_ap["alerts"]), 2)
            self.assertEqual(len(t3.threads[roles["hub"]].messages), hub_before_ap + 1)
            ap_msg = t3.threads[roles["hub"]].messages[-1]["text"]
            self.assertIn("event=human_approval", ap_msg)
            self.assertIn("task=t12-ap1", ap_msg)
            self.assertIn("task=t12-ap2", ap_msg)

            # Replacement falls back to approval-required (never full-access) when old thread has no runtimeMode
            wt_rm = self.spawn_worker(ledger, t3, proj_id, "t12-rm", retry_limit=2)
            t3.threads[wt_rm].runtime_mode = ""
            t3.threads[wt_rm].refuse_configure = True
            t3.simulate_run_result(wt_rm, "failed", error="429 quota exceeded")
            rep_rm = recover_task(
                ledger, t3, "t12-rm",
                opts=RecoveryOptions(auto_plan_switch=True, auto_replace=True),
                apply=True,
                now=1300.0,
            )
            self.assertEqual(rep_rm["action"], "replaced")
            self.assertEqual(t3.threads[rep_rm["thread_id"]].runtime_mode, "approval-required")


if __name__ == "__main__":
    unittest.main()
