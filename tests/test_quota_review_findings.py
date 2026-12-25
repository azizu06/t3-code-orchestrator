"""Regression tests for independently reviewed quota failover findings."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

from t3_orchestrator import plan_failover as pf
from t3_orchestrator.plan_quota import display_reset
from t3_orchestrator.plan_quota_alerts import update_quota_notices


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_snapshot(lane, hub=False, status="completed", active_run=None, pending=0):
    selection = pf.PLANS[lane].selection(hub)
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
        "selection": selection,
        "latestRun": {
            "runId": "run-1",
            "status": status,
            "providerInstanceId": selection["instanceId"],
            "completedAt": iso(1_700_000_000),
        },
        "goalStatus": None,
        "error": "",
    }


def quota_payload(now, specs):
    providers = []
    for lane, spec in specs.items():
        plan = pf.PLANS[lane]
        percent = spec.get("percent", 80)
        refreshed = spec.get("refreshed", now)
        state = {"status": "fresh", "refreshedAt": iso(refreshed)}
        if spec.get("reused"):
            state["reused"] = True
        windows = spec.get("windows")
        if windows is None:
            windows = [{"id": "w1", "label": "week", "percent": percent, "reset": now + 3600}]
        bounded = [window["id"] for window in windows]
        providers.append(
            {
                "provider": lane,
                "state": state,
                "quotaSemantics": {
                    "effectiveAvailability": [
                        {
                            "scope": plan.scope,
                            "status": "known",
                            "effectivePercentRemaining": percent,
                            "limitingWindowIds": bounded[:1],
                            "boundedBy": bounded,
                        }
                    ]
                },
                "windows": [
                    {
                        "id": window["id"],
                        "label": window.get("label", window["id"]),
                        "percentRemaining": window.get("percent"),
                        "resetsAt": iso(window["reset"]) if window.get("reset") else None,
                    }
                    for window in windows
                ],
            }
        )
    return {"generatedAt": iso(now), "providers": providers}


def healthy_specs(now, **overrides):
    specs = {
        lane: {"percent": 80, "windows": [{"id": "w1", "label": "week", "percent": 80, "reset": now + 3600}]}
        for lane in pf.PLANS
    }
    for lane, spec in overrides.items():
        base = specs.get(lane, {})
        base.update(spec)
        specs[lane] = base
    return specs


class NoticeT3:
    def __init__(self):
        self.calls = []

    def call(self, thread_id, operation="read", **kwargs):
        self.calls.append((thread_id, operation, kwargs))
        return {"outcome": "queued", "messageId": "message", "runId": "run"}


class CycleT3(NoticeT3):
    def __init__(self, snapshots, ids):
        super().__init__()
        self.snapshots = dict(snapshots)
        self.ids = dict(ids)

    def started(self, receipts):
        return set()

    def eligible(self, ids, snapshots):
        return {name: True for name in snapshots}, {name: set(pf.PLANS) for name in snapshots}

    def call(self, thread_id, operation="read", **kwargs):
        if operation == "read":
            name = next(role for role, tid in self.ids.items() if tid == thread_id)
            return self.snapshots[name]
        return super().call(thread_id, operation, **kwargs)


class QuotaReviewFindingTests(unittest.TestCase):
    def test_unknown_required_window_holds_entry_without_evicting_current_plan(self):
        now = 1_700_000_000
        specs = healthy_specs(
            now,
            devin={
                "percent": 80,
                "windows": [{"id": "weekly", "label": "week", "percent": None, "reset": now + 3600}],
            },
            codex={"percent": 0, "windows": [{"id": "w1", "label": "week", "percent": 0, "reset": now + 3600}]},
        )
        plans = pf.quotas(quota_payload(now, specs), now, hub=False)
        history = {"changedAt": now - pf.COOLDOWN - 1}
        counts = {lane: 0 for lane in pf.PLANS}

        dest, reason, _ = pf.choose(
            "backend",
            make_snapshot("codex"),
            dict(history),
            plans,
            counts,
            "codex",
            now,
            eligible={"codex", "devin"},
        )
        self.assertIsNone(dest)
        self.assertEqual(reason, "no usable plan")

        dest, reason, _ = pf.choose(
            "backend",
            make_snapshot("devin"),
            dict(history),
            plans,
            counts,
            "codex",
            now,
            eligible={"codex", "devin"},
        )
        self.assertIsNone(dest)
        self.assertEqual(reason, "current plan quota unavailable")

    def test_target_missing_from_t3_still_moves_when_its_quota_is_unknown(self):
        now = 1_800_000_000
        plans = {lane: pf.Quota(80, refreshed=now) for lane in pf.PLANS}
        plans["codex"] = pf.Quota()
        eligible = set(pf.PLANS) - {"codex"}
        destination, reason, _ = pf.choose(
            "backend", make_snapshot("codex"), {}, plans, {lane: 0 for lane in pf.PLANS}, "claude", now,
            eligible=eligible, supported=False,
        )
        self.assertEqual((destination, reason), ("devin", "current target unavailable in T3"))

    def test_paused_failover_does_not_send_hub_notice(self):
        now = 1_700_000_000
        plans = pf.quotas(quota_payload(now, healthy_specs(now)), now, hub=False)
        t3 = NoticeT3()
        state = {
            "pendingQuotaNotices": {
                "notice": {
                    "lane": "devin",
                    "event": "recovered",
                    "percent": 80,
                    "reset": now + 3600,
                    "createdAt": now,
                    "text": "[plan-failover] quota devin usable again: 80% left.",
                    "pendingTargets": ["hub"],
                }
            }
        }

        update_quota_notices(
            t3,
            {"hub": "hub-thread"},
            {"hub"},
            {"hub": make_snapshot("claude", hub=True)},
            plans,
            state,
            lambda: None,
            now,
            True,
            lambda _: False,
        )

        self.assertEqual(t3.calls, [])
        self.assertEqual(state.get("pendingQuotaNotices"), {})

    def test_fast_burn_is_tracked_per_window_and_names_the_burning_window(self):
        start = 1_700_000_000
        later = start + 35 * 60
        session_reset = start + 3 * 3600
        weekly_reset = start + 5 * 24 * 3600

        def specs_at(now, session_percent):
            return healthy_specs(
                now,
                claude={
                    "percent": 50,
                    "windows": [
                        {"id": "five_hour", "label": "session", "percent": session_percent, "reset": session_reset},
                        {"id": "seven_day", "label": "week", "percent": 50, "reset": weekly_reset},
                    ],
                },
            )

        ids = {"hub": "hub-thread", "backend": "backend-thread"}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = NoticeT3()
        state = {}

        first = pf.quotas(quota_payload(start, specs_at(start, 100)), start, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, first, state, lambda: None, start, True, lambda _: True
        )
        self.assertEqual(t3.calls, [])

        second = pf.quotas(quota_payload(later, specs_at(later, 56)), later, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, second, state, lambda: None, later, True, lambda _: True
        )

        notices = [kwargs for _, operation, kwargs in t3.calls if operation == "notice"]
        self.assertTrue(notices)
        message = notices[0]["message"]
        self.assertIn("session", message)
        self.assertIn("56%", message)
        self.assertIn("burning fast", message)
        self.assertIn(display_reset(session_reset), message)
        self.assertIn("week 50% left", message)
        self.assertIn(display_reset(weekly_reset), message)

    def test_replayed_or_reused_reading_does_not_change_watch_or_notify(self):
        start = 1_700_000_000
        later = start + 120
        ids = {"hub": "hub-thread", "backend": "backend-thread"}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = NoticeT3()
        state = {}

        down_specs = healthy_specs(
            start,
            devin={"percent": 0, "windows": [{"id": "w1", "label": "week", "percent": 0, "reset": start + 3600}]},
        )
        down = pf.quotas(quota_payload(start, down_specs), start, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, down, state, lambda: None, start, True, lambda _: True
        )
        self.assertEqual(state["quotaWatch"]["devin"]["percent"], 0)

        replay_specs = healthy_specs(
            later,
            devin={
                "percent": 100,
                "refreshed": start,
                "windows": [{"id": "w1", "label": "week", "percent": 100, "reset": start + 3600}],
            },
        )
        replay = pf.quotas(quota_payload(later, replay_specs), later, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, replay, state, lambda: None, later, True, lambda _: True
        )
        self.assertFalse(any(operation == "notice" for _, operation, _ in t3.calls))
        self.assertEqual(state["quotaWatch"]["devin"]["percent"], 0)
        self.assertTrue(state["quotaWatch"]["devin"]["blocked"])

        reused_specs = healthy_specs(
            later,
            devin={
                "percent": 100,
                "refreshed": later,
                "reused": True,
                "windows": [{"id": "w1", "label": "week", "percent": 100, "reset": start + 3600}],
            },
        )
        reused = pf.quotas(quota_payload(later, reused_specs), later, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, reused, state, lambda: None, later, True, lambda _: True
        )
        self.assertFalse(any(operation == "notice" for _, operation, _ in t3.calls))
        self.assertEqual(state["quotaWatch"]["devin"]["percent"], 0)
        self.assertTrue(state["quotaWatch"]["devin"]["blocked"])

    def test_notice_threshold_does_not_depend_on_notice_role(self):
        start = 1_700_000_000
        later = start + 120
        ids = {"hub": "hub-thread", "backend": "backend-thread"}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = CycleT3(snapshots, ids)
        state = {}

        def claude_specs(now):
            return healthy_specs(
                now,
                claude={
                    "percent": 15,
                    "refreshed": now,
                    "windows": [{"id": "w1", "label": "week", "percent": 15, "reset": now + 3600}],
                },
            )

        first_at = start
        first_payload = quota_payload(first_at, claude_specs(first_at))
        pf.run_cycle(
            t3,
            ids,
            {"hub", "backend"},
            lambda n, s: pf.quotas(first_payload, first_at, hub=n == "hub", selection=s),
            state,
            lambda: None,
            first_at,
            True,
            lambda _: True,
        )
        self.assertFalse(any(operation == "notice" for _, operation, _ in t3.calls))
        self.assertTrue(state["quotaWatch"]["claude"]["blocked"])

        second_payload = quota_payload(later, claude_specs(later))
        pf.run_cycle(
            t3,
            ids,
            {"hub"},
            lambda n, s: pf.quotas(second_payload, later, hub=n == "hub", selection=s),
            state,
            lambda: None,
            later,
            True,
            lambda _: True,
        )
        self.assertFalse(any(operation == "notice" for _, operation, _ in t3.calls))
        self.assertTrue(state["quotaWatch"]["claude"]["blocked"])

    def test_current_overall_samples_load_cleanly_into_windowed_format(self):
        start = 1_700_000_000
        later = start + 120
        session_reset = start + 3 * 3600
        weekly_reset = start + 5 * 24 * 3600
        state = json.loads(
            json.dumps(
                {
                    "quotaWatch": {
                        "claude": {
                            "blocked": False,
                            "percent": 50,
                            "refreshed": start,
                            "reset": weekly_reset,
                            "samples": [{"at": start, "percent": 50}],
                            "fastBurn": False,
                        }
                    }
                }
            )
        )
        specs = healthy_specs(
            later,
            claude={
                "percent": 50,
                "refreshed": later,
                "windows": [
                    {"id": "five_hour", "label": "session", "percent": 56, "reset": session_reset},
                    {"id": "seven_day", "label": "week", "percent": 50, "reset": weekly_reset},
                ],
            },
        )
        plans = pf.quotas(quota_payload(later, specs), later, hub=False)

        update_quota_notices(
            NoticeT3(),
            {"hub": "hub-thread"},
            {"hub"},
            {"hub": make_snapshot("claude", hub=True)},
            plans,
            state,
            lambda: None,
            later,
            True,
            lambda _: True,
        )

        samples = state["quotaWatch"]["claude"]["samples"]
        self.assertEqual(samples[0], {"at": start, "percent": 50})
        self.assertEqual(samples[-1]["windows"]["five_hour"], 56)
        self.assertEqual(samples[-1]["windows"]["seven_day"], 50)

    def test_unknown_window_reading_does_not_create_a_false_recovery_notice(self):
        start = 1_700_000_000
        unknown_at = start + 120
        known_at = start + 240
        ids = {"hub": "hub-thread", "backend": "backend-thread"}
        snapshots = {
            "hub": make_snapshot("claude", hub=True),
            "backend": make_snapshot("devin", status="running", active_run="run-active"),
        }
        t3 = NoticeT3()
        state = {}

        first = pf.quotas(quota_payload(start, healthy_specs(start)), start, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, first, state, lambda: None, start, True, lambda _: True
        )
        self.assertFalse(state["quotaWatch"]["devin"]["blocked"])

        unknown_specs = healthy_specs(
            unknown_at,
            devin={
                "percent": 80,
                "refreshed": unknown_at,
                "windows": [{"id": "weekly", "label": "week", "percent": None, "reset": unknown_at + 3600}],
            },
        )
        unknown = pf.quotas(quota_payload(unknown_at, unknown_specs), unknown_at, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, unknown, state, lambda: None, unknown_at, True, lambda _: True
        )
        self.assertFalse(state["quotaWatch"]["devin"]["blocked"])

        known_specs = healthy_specs(known_at, devin={"percent": 80, "refreshed": known_at})
        known = pf.quotas(quota_payload(known_at, known_specs), known_at, hub=False)
        update_quota_notices(
            t3, ids, {"hub", "backend"}, snapshots, known, state, lambda: None, known_at, True, lambda _: True
        )
        self.assertFalse(any(operation == "notice" for _, operation, _ in t3.calls))
        self.assertFalse(state["quotaWatch"]["devin"]["blocked"])


if __name__ == "__main__":
    unittest.main()
