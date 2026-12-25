"""Simulated quota, switching, recovery, and safety tests for plan_failover."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import plan_failover as pf

IDS = {
    "hub": "mcp:00000000-0000-4000-8000-000000000001",
    "backend": "mcp:launch:1111111111111111111111111111111111111111111111111111111111111111",
    "frontend": "mcp:launch:2222222222222222222222222222222222222222222222222222222222222222",
    "ops": "mcp:launch:3333333333333333333333333333333333333333333333333333333333333333",
}


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_snapshot(lane, hub=False, status="completed", active_run=None, pending=0, goal=None, error="", failed_run=None):
    plan = pf.PLANS[lane]
    sel = plan.selection(hub)
    latest_id = failed_run or "run-1"
    return {
        "thread": {
            "status": status,
            "activeRunId": active_run,
            "latestRunId": latest_id,
            "pendingRequestCount": pending,
            "archived": False,
            "settled": False,
            "snoozed": False,
            "waitingForInput": False,
            "readOnly": False,
            "blockedOnThreadWait": False,
            "pendingBackgroundTasks": [],
        },
        "selection": sel,
        "latestRun": {
            "runId": latest_id,
            "status": status,
            "providerInstanceId": sel["instanceId"],
            "completedAt": iso(1_700_000_000),
        },
        "goalStatus": goal,
        "error": error,
    }


def quota_payload(now, levels):
    providers = []
    for lane, info in levels.items():
        plan = pf.PLANS[lane]
        if info == "signed_out":
            providers.append({"provider": lane, "state": {"status": "signed_out"}})
            continue
        if info == "stale":
            providers.append({"provider": lane, "state": {"status": "fresh", "stale": True}})
            continue
        pct, reset, runway = info if isinstance(info, tuple) else (info, now + 3600, None)
        avail = {"scope": plan.scope, "status": "known", "effectivePercentRemaining": pct, "limitingWindowIds": ["w1"], "boundedBy": ["w1"]}
        if runway is not None:
            avail["runway"] = {
                "status": "projected_exhaustion",
                "projectionConfidence": "established",
                "usableRunwaySeconds": runway,
                "limitingWindowId": "w1",
            }
        providers.append(
            {
                "provider": lane,
                "state": {"status": "fresh", "refreshedAt": iso(now)},
                "quotaSemantics": {"effectiveAvailability": [avail]},
                "windows": [{"id": "w1", "percentRemaining": pct, "resetsAt": iso(reset)}],
            }
        )
    return {"generatedAt": iso(now), "providers": providers}


class FakeT3:
    def __init__(self, snapshots, eligible=None, defer_configure=False):
        self.snapshots = dict(snapshots)
        self.eligible_map = eligible
        self.defer_configure = defer_configure
        self.calls = []
        self.started_ids = set()

    def started(self, receipts):
        return set(receipts).intersection(self.started_ids)

    def eligible(self, ids, snapshots):
        current = {name: True for name in snapshots}
        if self.eligible_map is not None:
            return current, {name: set(self.eligible_map.get(name, set(pf.PLANS))) for name in snapshots}
        return current, {name: set(pf.PLANS) for name in snapshots}

    def call(self, thread_id, operation="read", snapshot=None, **kwargs):
        self.calls.append((thread_id, operation, kwargs))
        name = next(role for role, tid in IDS.items() if tid == thread_id)
        if operation == "read":
            return self.snapshots[name]
        if operation == "configure":
            if self.defer_configure:
                return {"outcome": "deferred"}
            updated = dict(self.snapshots[name])
            updated["selection"] = kwargs["selection"]
            self.snapshots[name] = updated
            return {"outcome": "configured", "verified": updated}
        if operation == "queue":
            return {"outcome": "queued", "messageId": "message:mcp:c:thread-send:" + kwargs["key"], "runId": "run-new"}
        raise AssertionError(operation)


class PlanFailoverTests(unittest.TestCase):
    def test_parses_quota_scopes_floors_and_stale_data(self):
        now = 1_700_000_000
        payload = quota_payload(now, {"claude": 50, "devin": "signed_out", "codex": "stale", "agy": (8, now + 600, 300), "grok": 40})
        parsed = pf.quotas(payload, now, hub=False)
        self.assertIsNone(parsed["claude"].reason("claude", False))
        self.assertEqual(parsed["devin"].reason("devin", False), "signed out")
        self.assertEqual(parsed["codex"].reason("codex", False), "quota unavailable")
        self.assertEqual(parsed["agy"].reason("agy", False), "8% left")
        self.assertEqual(parsed["grok"].reason("grok", False), "40% left")
        self.assertEqual(pf.Quota(19, None, None).reason("claude", False), "19% left")
        self.assertIsNone(pf.Quota(19, None, None).reason("claude", True))


    def test_routing_checks_every_bounded_window_not_only_effective_percent(self):
        now = 1_700_000_000
        payload = quota_payload(now, {"claude": 60, "devin": 80, "codex": 80, "agy": 80, "grok": 80})
        provider = next(row for row in payload["providers"] if row["provider"] == "claude")
        available = provider["quotaSemantics"]["effectiveAvailability"][0]
        available["boundedBy"] = ["five_hour", "seven_day"]
        available["limitingWindowIds"] = ["seven_day"]
        provider["windows"] = [
            {"id": "five_hour", "label": "session", "percentRemaining": 5, "resetsAt": iso(now + 1800)},
            {"id": "seven_day", "label": "week", "percentRemaining": 60, "resetsAt": iso(now + 5 * 24 * 3600)},
        ]
        parsed = pf.quotas(payload, now, hub=False)
        self.assertEqual(parsed["claude"].reason("claude", False), "session 5% left")
        dest, _, _ = pf.choose(
            "backend", make_snapshot("codex"), {"changedAt": 0}, parsed, {lane: 0 for lane in pf.PLANS}, "codex", now
        )
        self.assertNotEqual(dest, "claude")

    def test_each_lane_exhausted_and_all_out_pauses_then_resumes(self):
        now = 1_700_000_000
        all_down = pf.quotas(
            quota_payload(now, {lane: (0, now + 1800, None) for lane in pf.PLANS}), now, hub=True
        )
        history = {}
        dest, reason, reset = pf.choose("hub", make_snapshot("claude", hub=True), history, all_down, {}, "claude", now)
        self.assertIsNone(dest)
        self.assertEqual(reason, "no usable plan")
        self.assertEqual(reset, now + 1800)
        self.assertTrue(history["paused"])

        later = now + 2000
        recovered = pf.quotas(quota_payload(later, {"claude": 80, "devin": 0, "codex": 0, "agy": 0, "grok": 0}), later, hub=True)
        dest, reason, _ = pf.choose("hub", make_snapshot("claude", hub=True), history, recovered, {}, "claude", later)
        self.assertIsNone(dest)
        self.assertEqual(reason, "current plan usable")
        self.assertNotIn("paused", history)

    def test_manual_hub_pick_stays_until_exhaustion_and_reset_returns_after_cooldown(self):
        now = 1_700_000_000
        history = {}
        snap = make_snapshot("codex", hub=True)
        pf.observe("hub", snap, history)
        self.assertTrue(history["manual"])
        healthy = pf.quotas(quota_payload(now, {"claude": 90, "devin": 90, "codex": 25, "agy": 90, "grok": 90}), now, hub=True)
        dest, reason, _ = pf.choose("hub", snap, history, healthy, {}, "codex", now)
        self.assertIsNone(dest)
        self.assertEqual(reason, "manual Hub selection")

        exhausted = pf.quotas(quota_payload(now, {"claude": 90, "devin": 90, "codex": 0, "agy": 90, "grok": 90}), now, hub=True)
        dest, reason, _ = pf.choose("hub", snap, history, exhausted, {}, "codex", now)
        self.assertEqual(dest, "claude")
        self.assertEqual(reason, "quota exhausted")

        # Return to preferred after reset and cooldown
        auto_history = {"changedAt": now, "recoverAfter": {"claude": now + 1000}}
        dest, reason, _ = pf.choose("hub", snap, auto_history, healthy, {}, "codex", now + 1100)
        self.assertIsNone(dest)
        self.assertEqual(reason, "cooldown")
        dest, reason, _ = pf.choose("hub", snap, auto_history, healthy, {}, "codex", now + pf.COOLDOWN + 10)
        self.assertEqual(dest, "claude")
        self.assertEqual(reason, "preferred plan reset")

    def test_active_turn_defers_and_pending_question_or_goal_holds(self):
        now = 1_700_000_000
        low_claude = pf.quotas(quota_payload(now, {"claude": 5, "devin": 80, "codex": 80, "agy": 80, "grok": 80}), now, hub=True)
        running_hub = make_snapshot("claude", hub=True, status="running", active_run="run-active")
        t3 = FakeT3({"hub": running_hub, "backend": make_snapshot("devin")})
        urgent = set()
        state = {}
        pf.run_cycle(t3, {"hub": IDS["hub"], "backend": IDS["backend"]}, {"hub"}, lambda n, s: low_claude, state, lambda: None, now, True, lambda _: True, urgent)
        self.assertIn("hub", urgent)
        self.assertFalse(any(op == "configure" for _, op, _ in t3.calls))

        for held in (
            make_snapshot("claude", hub=True, pending=1),
            make_snapshot("claude", hub=True, goal="active"),
        ):
            t3_held = FakeT3({"hub": held})
            pf.run_cycle(t3_held, {"hub": IDS["hub"]}, {"hub"}, lambda n, s: low_claude, {}, lambda: None, now, True, lambda _: True)
            self.assertFalse(any(op in ("configure", "queue") for _, op, _ in t3_held.calls))

    def test_dead_turn_switches_and_replays_once_and_delivers_report(self):
        now = 1_700_000_000
        dead_mate = make_snapshot(
            "devin", status="failed", error="Monthly usage limit reached", failed_run="run-dead"
        )
        hub_snap = make_snapshot("claude", hub=True)
        t3 = FakeT3({"hub": hub_snap, "backend": dead_mate})
        data = quota_payload(now, {"claude": 70, "devin": 0, "codex": 80, "agy": 80, "grok": 80})
        state = {}
        ok = pf.run_cycle(
            t3,
            {"hub": IDS["hub"], "backend": IDS["backend"]},
            {"backend"},
            lambda n, s: pf.quotas(data, now, hub=n == "hub", selection=s),
            state,
            lambda: None,
            now,
            True,
            lambda _: True,
        )
        self.assertTrue(ok)
        self.assertEqual(t3.snapshots["backend"]["selection"]["instanceId"], "codex")
        queues = [tid for tid, op, _ in t3.calls if op == "queue"]
        self.assertEqual(queues.count(IDS["backend"]), 1)
        self.assertEqual(queues.count(IDS["hub"]), 1)
        # Re-running does not replay recovery a second time
        t3.calls.clear()
        pf.run_cycle(
            t3,
            {"hub": IDS["hub"], "backend": IDS["backend"]},
            {"backend"},
            lambda n, s: pf.quotas(data, now + 10, hub=n == "hub", selection=s),
            state,
            lambda: None,
            now + 10,
            True,
            lambda _: True,
        )
        self.assertFalse(any(op == "queue" and tid == IDS["backend"] for tid, op, _ in t3.calls))

    def test_unmanaged_extra_role_gets_no_switch_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hierarchy.json"
            path.write_text(
                json.dumps(
                    {
                        "group": {"id": "00000000-0000-4000-8000-000000000010", "name": "hub"},
                        "hub": "hub",
                        "roles": {
                            **IDS,
                            "extra": "mcp:launch:4444444444444444444444444444444444444444444444444444444444444444",
                        },
                        "managed_failover_roles": ["hub", "backend"],
                    }
                )
            )
            selected = pf.thread_ids(path)
            self.assertEqual(set(selected), {"hub", "backend"})
            self.assertNotIn("extra", selected)

            # Omitting managed_failover_roles must not auto-enroll any role
            path.write_text(
                json.dumps(
                    {
                        "group": {"id": "00000000-0000-4000-8000-000000000010", "name": "hub"},
                        "hub": "hub",
                        "roles": IDS,
                    }
                )
            )
            with self.assertRaises(ValueError):
                pf.thread_ids(path)

    def test_malformed_failover_config_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"T3_ORCHESTRATOR_CONFIG_DIR": tmp}
        ):
            (Path(tmp) / "failover.json").write_text("{broken")
            with self.assertRaises(ValueError):
                pf.routines_active()

    def test_projected_start_requires_exact_envelope_and_attempt(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            """
            CREATE TABLE orchestration_v2_projection_messages(thread_id,message_id,run_id,role,streaming,created_at,payload_json);
            CREATE TABLE orchestration_v2_projection_run_attempts(thread_id,run_id,status);
        """
        )
        key = "a" * 24
        msg = "Continue work."
        state = {}
        marker = pf.reserve_delivery(state, key, "hub", IDS["hub"], "recovery", 1_700_000_000, msg, "run-old")
        self.assertEqual(pf.started_messages(db, state["pendingStarts"]), set())
        db.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
            (
                IDS["hub"],
                "message:mcp:client1:thread-send:" + key,
                "run-new",
                "user",
                0,
                iso(1_700_000_005),
                json.dumps({"text": msg, "createdBy": "agent", "creationSource": "mcp"}),
            ),
        )
        self.assertEqual(pf.started_messages(db, state["pendingStarts"]), set())
        db.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            (IDS["hub"], "run-new", "running"),
        )
        self.assertEqual(pf.started_messages(db, state["pendingStarts"]), {marker})


if __name__ == "__main__":
    unittest.main()
