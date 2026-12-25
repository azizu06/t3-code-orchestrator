"""Regression tests for early quota recovery and one-shot quota recovery notices."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest

from t3_orchestrator import plan_failover as pf
from t3_orchestrator.plan_quota import display_reset

IDS = {
    "hub": "mcp:00000000-0000-4000-8000-000000000001",
    "backend": "mcp:launch:1111111111111111111111111111111111111111111111111111111111111111",
    "frontend": "mcp:launch:2222222222222222222222222222222222222222222222222222222222222222",
}


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_snapshot(lane, hub=False, status="completed", active_run=None, pending=0):
    plan = pf.PLANS[lane]
    sel = plan.selection(hub)
    return {
        "thread": {
            "status": status,
            "activeRunId": active_run,
            "latestRunId": "run-1",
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
            "runId": "run-1",
            "status": status,
            "providerInstanceId": sel["instanceId"],
            "completedAt": iso(1_700_000_000),
        },
        "goalStatus": None,
        "error": "",
    }


def quota_payload(now, levels):
    providers = []
    for lane, info in levels.items():
        plan = pf.PLANS[lane]
        if info == "stale":
            providers.append({"provider": lane, "state": {"status": "fresh", "stale": True}})
            continue
        pct, reset, reused = info if isinstance(info, tuple) else (info, now + 3600, False)
        state = {"status": "fresh", "refreshedAt": iso(now)}
        if reused:
            state["reused"] = True
        providers.append(
            {
                "provider": lane,
                "state": state,
                "quotaSemantics": {
                    "effectiveAvailability": [
                        {
                            "scope": plan.scope,
                            "status": "known",
                            "effectivePercentRemaining": pct,
                            "limitingWindowIds": ["w1"],
                            "boundedBy": ["w1"],
                        }
                    ]
                },
                "windows": [{"id": "w1", "percentRemaining": pct, "resetsAt": iso(reset)}],
            }
        )
    return {"generatedAt": iso(now), "providers": providers}


class FakeT3:
    def __init__(self, snapshots):
        self.snapshots = dict(snapshots)
        self.calls = []
        self.started_ids = set()

    def started(self, receipts):
        return set(receipts).intersection(self.started_ids)

    def eligible(self, ids, snapshots):
        return {name: True for name in snapshots}, {name: set(pf.PLANS) for name in snapshots}

    def call(self, thread_id, operation="read", snapshot=None, **kwargs):
        self.calls.append((thread_id, operation, kwargs))
        name = next(role for role, tid in IDS.items() if tid == thread_id)
        if operation == "read":
            return self.snapshots[name]
        if operation == "configure":
            updated = dict(self.snapshots[name])
            updated["selection"] = kwargs["selection"]
            self.snapshots[name] = updated
            return {"outcome": "configured", "verified": updated}
        if operation == "queue":
            return {"outcome": "queued", "messageId": "message:" + kwargs["key"], "runId": "run-new"}
        if operation == "notice":
            return {"outcome": "queued", "messageId": "message:" + kwargs["key"], "runId": "run-new"}
        raise AssertionError(operation)


class QuotaRecoveryAlertTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_env = dict(os.environ)
        os.environ["T3_ORCHESTRATOR_CONFIG_DIR"] = str(self.tmp / "cfg")
        os.environ["T3_ORCHESTRATOR_STATE_DIR"] = str(self.tmp / "state")
        os.environ["PLAN_FAILOVER_CONFIG_DIR"] = str(self.tmp / "cfg" / "plan-failover")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_live_reading_overrides_future_recover_after_before_listed_reset(self):
        now = 1_700_000_000
        history = {"changedAt": now - pf.COOLDOWN - 1, "recoverAfter": {"devin": now + 3600}}
        plans = pf.quotas(
            quota_payload(now, {"claude": 80, "devin": 100, "codex": 80, "agy": 80, "grok": 80}),
            now,
            hub=False,
        )
        dest, reason, _ = pf.choose(
            "backend", make_snapshot("codex"), history, plans, {lane: 0 for lane in pf.PLANS}, "codex", now
        )
        self.assertEqual(dest, "devin")
        self.assertEqual(reason, "preferred plan reset")
        self.assertNotIn("devin", history.get("recoverAfter", {}))

    def test_normal_reset_still_returns_after_listed_time(self):
        now = 1_700_000_000
        history = {"changedAt": now - pf.COOLDOWN - 1, "recoverAfter": {"devin": now - 1}}
        plans = pf.quotas(
            quota_payload(now, {"claude": 80, "devin": 100, "codex": 80, "agy": 80, "grok": 80}),
            now,
            hub=False,
        )
        dest, reason, _ = pf.choose(
            "backend", make_snapshot("codex"), history, plans, {lane: 0 for lane in pf.PLANS}, "codex", now
        )
        self.assertEqual(dest, "devin")
        self.assertEqual(reason, "preferred plan reset")

    def test_stale_or_reused_cached_reading_does_not_clear_future_recovery(self):
        now = 1_700_000_000
        for marker in ("stale", (100, now + 3600, True)):
            history = {"changedAt": now - pf.COOLDOWN - 1, "recoverAfter": {"devin": now + 3600}}
            levels = {"claude": 80, "devin": marker, "codex": 80, "agy": 80, "grok": 80}
            plans = pf.quotas(quota_payload(now, levels), now, hub=False)
            dest, reason, _ = pf.choose(
                "backend", make_snapshot("codex"), history, plans, {lane: 0 for lane in pf.PLANS}, "codex", now
            )
            self.assertIsNone(dest)
            self.assertEqual(reason, "current plan usable")
            self.assertIn("devin", history.get("recoverAfter", {}))

    def test_blocked_to_usable_alerts_hub_and_active_mates_once(self):
        start = 1_700_000_000
        reset = start + 1800
        ids = {"hub": IDS["hub"], "backend": IDS["backend"], "frontend": IDS["frontend"]}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
            "frontend": make_snapshot("devin"),
        }
        t3 = FakeT3(snapshots)
        state: dict = {}
        enabled = {"hub", "backend", "frontend"}

        down = quota_payload(start, {"claude": 80, "devin": (0, reset, False), "codex": 80, "agy": 80, "grok": 80})
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(down, start, hub=n == "hub", selection=s),
            state,
            lambda: None,
            start,
            True,
            lambda _: True,
        )
        self.assertFalse(any(op == "notice" for _, op, _ in t3.calls))

        later = start + 120
        up = quota_payload(later, {"claude": 80, "devin": (100, reset, False), "codex": 80, "agy": 80, "grok": 80})
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(up, later, hub=n == "hub", selection=s),
            state,
            lambda: None,
            later,
            True,
            lambda _: True,
        )
        notices = [(tid, kwargs) for tid, op, kwargs in t3.calls if op == "notice"]
        self.assertEqual([tid for tid, _ in notices], [IDS["hub"], IDS["backend"]])
        for _, kwargs in notices:
            message = kwargs["message"]
            self.assertIn("devin", message)
            self.assertIn("100%", message)
            self.assertIn("reset", message.lower())
        self.assertFalse(any(tid == IDS["frontend"] for tid, _ in notices))

        t3.calls.clear()
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(up, later + 120, hub=n == "hub", selection=s),
            state,
            lambda: None,
            later + 120,
            True,
            lambda _: True,
        )
        self.assertFalse(any(op == "notice" for _, op, _ in t3.calls))

    def test_twenty_five_point_quota_jump_alerts_once(self):
        start = 1_700_000_000
        ids = {"hub": IDS["hub"], "backend": IDS["backend"]}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="queued", active_run="run-active"),
        }
        t3 = FakeT3(snapshots)
        state: dict = {}
        enabled = {"hub", "backend"}

        low = quota_payload(start, {"claude": 80, "devin": 40, "codex": 80, "agy": 80, "grok": 80})
        high = quota_payload(start + 120, {"claude": 80, "devin": 70, "codex": 80, "agy": 80, "grok": 80})
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(low, start, hub=n == "hub", selection=s),
            state,
            lambda: None,
            start,
            True,
            lambda _: True,
        )
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(high, start + 120, hub=n == "hub", selection=s),
            state,
            lambda: None,
            start + 120,
            True,
            lambda _: True,
        )
        notices = [(tid, kwargs) for tid, op, kwargs in t3.calls if op == "notice"]
        self.assertEqual([tid for tid, _ in notices], [IDS["hub"], IDS["backend"]])
        self.assertIn("70%", notices[0][1]["message"])

        t3.calls.clear()
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(high, start + 240, hub=n == "hub", selection=s),
            state,
            lambda: None,
            start + 240,
            True,
            lambda _: True,
        )
        self.assertFalse(any(op == "notice" for _, op, _ in t3.calls))


    def test_first_usable_reading_does_not_send_a_late_legacy_recovery_alert(self):
        now = 1_700_000_000
        ids = {"hub": IDS["hub"], "backend": IDS["backend"]}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = FakeT3(snapshots)
        state = {"threads": {"backend": {"recoverAfter": {"devin": now + 3600}}}}
        enabled = {"hub", "backend"}
        up = quota_payload(now, {"claude": 80, "devin": 100, "codex": 80, "agy": 80, "grok": 80})
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(up, now, hub=n == "hub", selection=s),
            state,
            lambda: None,
            now,
            True,
            lambda _: True,
        )
        self.assertFalse(any(op == "notice" for _, op, _ in t3.calls))


    def test_reused_usable_reading_for_saved_recovery_needs_forced_refresh(self):
        now = 1_700_000_000
        state = {"threads": {"backend": {"recoverAfter": {"devin": now + 3600}}}}
        reused = quota_payload(
            now, {"claude": 80, "devin": (100, now + 3600, True), "codex": 80, "agy": 80, "grok": 80}
        )
        fresh = quota_payload(now, {"claude": 80, "devin": (100, now + 3600, False), "codex": 80, "agy": 80, "grok": 80})
        blocked = quota_payload(
            now, {"claude": 80, "devin": (0, now + 3600, True), "codex": 80, "agy": 80, "grok": 80}
        )
        self.assertTrue(pf.reused_recovery_mismatch(reused, state, now))
        self.assertFalse(pf.reused_recovery_mismatch(fresh, state, now))
        self.assertFalse(pf.reused_recovery_mismatch(blocked, state, now))


    def test_stale_pending_notice_is_dropped_instead_of_delivered_late(self):
        now = 1_700_000_000
        ids = {"hub": IDS["hub"], "backend": IDS["backend"]}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = FakeT3(snapshots)
        state = {
            "pendingQuotaNotices": {
                "old": {
                    "lane": "devin",
                    "event": "recovered",
                    "percent": 56,
                    "reset": now + 3600,
                    "createdAt": now - 11 * 60,
                    "text": "[plan-failover] quota devin usable again: 56% left.",
                    "pendingTargets": ["hub", "backend"],
                }
            }
        }
        enabled = {"hub", "backend"}
        levels = quota_payload(now, {"claude": 80, "devin": 56, "codex": 80, "agy": 80, "grok": 80})
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(levels, now, hub=n == "hub", selection=s),
            state,
            lambda: None,
            now,
            True,
            lambda _: True,
        )
        self.assertFalse(any(op == "notice" for _, op, _ in t3.calls))
        self.assertFalse(state.get("pendingQuotaNotices"))

    def test_fast_burn_alert_uses_recent_rate_and_fires_once_per_episode(self):
        start = 1_700_000_000
        ids = {"hub": IDS["hub"], "backend": IDS["backend"]}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = FakeT3(snapshots)
        state: dict = {}
        enabled = {"hub", "backend"}

        high = quota_payload(start, {"claude": 80, "devin": 96, "codex": 80, "agy": 80, "grok": 80})
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(high, start, hub=n == "hub", selection=s),
            state,
            lambda: None,
            start,
            True,
            lambda _: True,
        )
        later = start + 35 * 60
        low = quota_payload(later, {"claude": 80, "devin": 52, "codex": 80, "agy": 80, "grok": 80})
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(low, later, hub=n == "hub", selection=s),
            state,
            lambda: None,
            later,
            True,
            lambda _: True,
        )
        notices = [(tid, kwargs) for tid, op, kwargs in t3.calls if op == "notice"]
        self.assertEqual([tid for tid, _ in notices], [IDS["hub"], IDS["backend"]])
        message = notices[0][1]["message"]
        self.assertIn("burning fast", message)
        self.assertIn("52%", message)
        self.assertIn("points/hour", message)
        self.assertIn("reset", message)

        t3.calls.clear()
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(low, later + 120, hub=n == "hub", selection=s),
            state,
            lambda: None,
            later + 120,
            True,
            lambda _: True,
        )
        self.assertFalse(any(op == "notice" for _, op, _ in t3.calls))

    def test_notice_lists_each_window_with_its_own_reset(self):
        start = 1_700_000_000
        session_reset = start + 3 * 3600
        weekly_reset = start + 5 * 24 * 3600
        ids = {"hub": IDS["hub"], "backend": IDS["backend"]}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = FakeT3(snapshots)
        state: dict = {}
        enabled = {"hub", "backend"}

        def claude_payload(now, session_percent):
            payload = quota_payload(now, {"claude": session_percent, "devin": 80, "codex": 80, "agy": 80, "grok": 80})
            provider = next(row for row in payload["providers"] if row["provider"] == "claude")
            available = provider["quotaSemantics"]["effectiveAvailability"][0]
            available["effectivePercentRemaining"] = min(session_percent, 60)
            available["boundedBy"] = ["five_hour", "seven_day"]
            available["limitingWindowIds"] = ["five_hour" if session_percent < 60 else "seven_day"]
            provider["windows"] = [
                {
                    "id": "five_hour",
                    "label": "session",
                    "percentRemaining": session_percent,
                    "resetsAt": iso(session_reset),
                },
                {"id": "seven_day", "label": "week", "percentRemaining": 60, "resetsAt": iso(weekly_reset)},
            ]
            return payload

        down = claude_payload(start, 5)
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(down, start, hub=n == "hub", selection=s),
            state,
            lambda: None,
            start,
            True,
            lambda _: True,
        )
        switch_report = "\n".join(kwargs.get("message", "") for _, op, kwargs in t3.calls if op == "queue")
        self.assertIn("session 5% left", switch_report)
        self.assertIn("week 60% left", switch_report)
        self.assertIn(display_reset(session_reset), switch_report)
        self.assertIn(display_reset(weekly_reset), switch_report)
        later = start + 120
        up = claude_payload(later, 25)
        pf.run_cycle(
            t3,
            ids,
            enabled,
            lambda n, s: pf.quotas(up, later, hub=n == "hub", selection=s),
            state,
            lambda: None,
            later,
            True,
            lambda _: True,
        )
        notices = [kwargs for _, op, kwargs in t3.calls if op == "notice"]
        self.assertTrue(notices)
        message = notices[0]["message"]
        self.assertIn("session 25% left", message)
        self.assertIn("week 60% left", message)
        self.assertIn(display_reset(session_reset), message)
        self.assertIn(display_reset(weekly_reset), message)


if __name__ == "__main__":
    unittest.main()
