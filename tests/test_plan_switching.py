"""Tests for tier-preserving plan selection and single-owner plan switching."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import unittest

from t3_orchestrator import ownership, plan_failover, recovery
from t3_orchestrator.ledger import TaskLedger
from t3_orchestrator.t3_client import FakeT3Client
from tests.first_mate_case import FirstMateCase


class PlanSwitchingTests(FirstMateCase):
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

        sel_hard = recovery.default_plan_selector(
            {"instanceId": "claudeAgent", "model": "claude-opus-5-6"},
            providers,
            quota=None,
            route_cfg={},
            preference_order=["acpRegistry_devin:swe-2-1-high", "codex:gpt-6.3-astra"],
        )
        self.assertEqual(sel_hard["instanceId"], "acpRegistry_devin")
        self.assertEqual(sel_hard["model"], "swe-2-1-high")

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

        class StubT3:
            def __init__(self):
                self.switches = []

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

    def test_opus_never_downgrades_to_a_low_tier_or_lower_effort_model(self):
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

    def test_failover_does_not_switch_a_thread_whose_switch_lock_is_held(self):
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


if __name__ == "__main__":
    unittest.main()
