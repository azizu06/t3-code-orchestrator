"""A plan that runs out during a turn: switch, continue once, and keep every managed role routable."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import plan_failover as pf
from t3_orchestrator.plan_choice import fingerprint
from tests.test_plan_failover import IDS, FakeT3, make_snapshot, quota_payload

ANTIGRAVITY_LIMIT = "You have reached your Antigravity quota for this period."
NOW = 1_700_000_000


class Clock:
    def __init__(self):
        self.now = NOW

    def time(self):
        return self.now

    def monotonic(self):
        return self.now - NOW

    def sleep(self, seconds):
        self.now += seconds


class DyingTurn(FakeT3):
    """The backend turn runs until its plan is spent, then T3 marks the turn failed."""

    def __init__(self, clock, dies_after):
        self.clock, self.dies_at = clock, NOW + dies_after
        running = make_snapshot("agy", status="running", active_run="run-1")
        super().__init__({"hub": make_snapshot("claude", hub=True), "backend": running})

    def call(self, thread_id, operation="read", snapshot=None, **kwargs):
        backend = self.snapshots["backend"]
        if self.clock.now >= self.dies_at and backend["thread"]["activeRunId"]:
            self.snapshots["backend"] = make_snapshot("agy", status="failed", error=ANTIGRAVITY_LIMIT)
        self.clock.now += 1
        return super().call(thread_id, operation, snapshot, **kwargs)


def without_options(lane, drop=None, **kwargs):
    snapshot = make_snapshot(lane, **kwargs)
    selection = dict(snapshot["selection"])
    if drop is None:
        selection.pop("options")
    else:
        selection["options"] = [row for row in selection["options"] if row["id"] != drop]
    snapshot["selection"] = selection
    return snapshot


class CatalogT3(FakeT3):
    """Reject a selection without options, as the live catalog check does."""

    def eligible(self, ids, snapshots):
        current, lanes = super().eligible(ids, snapshots)
        for name, snapshot in snapshots.items():
            selection = pf.lane_selection(name, snapshot["selection"])
            current[name] = isinstance(selection.get("options"), list)
        return current, lanes


class PlanOutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = {
            "HOME": tmp.name,
            "T3_ORCHESTRATOR_CONFIG_DIR": str(self.root / "config"),
            "T3_ORCHESTRATOR_STATE_DIR": str(self.root / "state"),
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        flags = self.root / "config/plan-failover"
        flags.mkdir(parents=True)
        (flags / "enable-hub").touch()
        (flags / "enable-mates").touch()
        (self.root / "config/hierarchy.json").write_text(
            json.dumps(
                {
                    "hub": "hub",
                    "group": {"id": "group-1", "name": "hub"},
                    "roles": {name: IDS[name] for name in ("hub", "backend", "ops")},
                    "managed_failover_roles": ["hub", "backend"],
                }
            )
        )

    def cycle(self, t3, levels, state=None, apply=True, now=NOW):
        state = {} if state is None else state
        data = quota_payload(now, levels)
        out = io.StringIO()
        with redirect_stdout(out):
            healthy = pf.run_cycle(
                t3,
                {"hub": IDS["hub"], "backend": IDS["backend"]},
                {"backend"},
                lambda name, selection: pf.quotas(data, now, hub=name == "hub", selection=selection),
                state,
                lambda: None,
                now,
                apply,
                lambda _: True,
            )
        return healthy, state, out.getvalue()

    def continuations(self, t3):
        return [kwargs["message"] for tid, op, kwargs in t3.calls if op == "queue" and tid == IDS["backend"]]

    def test_turn_that_outlives_the_old_watch_window_is_moved_and_continued_once(self):
        clock = Clock()
        t3 = DyingTurn(clock, dies_after=118)
        levels = {"claude": 70, "devin": 0, "codex": 0, "agy": 9, "grok": 0}
        with ExitStack() as stack:
            for target, value in (
                ("T3", lambda: t3),
                ("read_quotas", lambda *_: quota_payload(clock.now, levels)),
                ("time", clock),
            ):
                stack.enter_context(patch.object(pf, target, value))
            stack.enter_context(patch.object(pf.routine_host, "active", return_value=True))
            stack.enter_context(redirect_stdout(io.StringIO()))
            self.assertEqual(pf.main(["--watch-active"]), 0)
            self.assertEqual(pf.main(["--watch-active"]), 0)
        self.assertEqual(t3.snapshots["backend"]["selection"]["instanceId"], "claudeAgent")
        self.assertEqual(len(self.continuations(t3)), 1)
        self.assertIn("Continue the unfinished work", self.continuations(t3)[0])

    def test_watch_stops_when_the_turn_never_ends(self):
        clock = Clock()
        t3 = DyingTurn(clock, dies_after=10**6)
        levels = {"claude": 70, "devin": 0, "codex": 0, "agy": 9, "grok": 0}
        with patch.object(pf, "T3", lambda: t3), patch.object(
            pf, "read_quotas", lambda *_: quota_payload(clock.now, levels)
        ), patch.object(pf, "time", clock), patch.object(
            pf.routine_host, "active", return_value=True
        ), redirect_stdout(io.StringIO()):
            pf.main(["--watch-active"])
        self.assertLess(clock.now - NOW, pf.WATCH_SECONDS + 60)
        self.assertFalse(any(op == "configure" for _, op, _ in t3.calls))

    def test_usage_limit_class_counts_without_known_error_text(self):
        snapshot = make_snapshot("agy", status="failed", error="Reworded by the provider")
        self.assertEqual(pf.quota_failure(snapshot), (None, None))
        snapshot["failureClass"] = "usage_limit"
        self.assertEqual(pf.quota_failure(snapshot), ("run-1", "agy"))
        snapshot["failureClass"] = "transport_error"
        self.assertEqual(pf.quota_failure(snapshot), (None, None))

    def test_missing_lane_options_are_repaired_on_an_idle_mate(self):
        levels = {"claude": 70, "devin": 0, "codex": 80, "agy": 80, "grok": 0}
        for lane, drop in (("claude", None), ("claude", "effort"), ("codex", "reasoningEffort")):
            with self.subTest(lane=lane, drop=drop):
                hub = make_snapshot("devin" if lane == "claude" else "claude", hub=True)
                t3 = CatalogT3({"hub": hub, "backend": without_options(lane, drop)})
                healthy, state, _ = self.cycle(t3, levels)
                self.assertTrue(healthy)
                repaired = t3.snapshots["backend"]["selection"]
                self.assertEqual(fingerprint(repaired), fingerprint(pf.PLANS[lane].selection(False)))
                self.assertNotIn("unroutable", state["threads"]["backend"])
                t3.calls.clear()
                self.cycle(t3, levels, state)
                self.assertFalse(any(op == "configure" for _, op, _ in t3.calls))

    def test_repair_keeps_the_options_a_mate_already_has(self):
        levels = {"claude": 70, "devin": 0, "codex": 80, "agy": 80, "grok": 0}
        backend = without_options("codex", "reasoningEffort")
        backend["selection"]["options"] = [{"id": "serviceTier", "value": "fast"}]
        t3 = CatalogT3({"hub": make_snapshot("claude", hub=True), "backend": backend})
        healthy, state, _ = self.cycle(t3, levels)
        self.assertTrue(healthy)
        options = {row["id"]: row["value"] for row in t3.snapshots["backend"]["selection"]["options"]}
        self.assertEqual(options, {"serviceTier": "fast", "reasoningEffort": "medium"})
        t3.calls.clear()
        self.cycle(t3, levels, state)
        self.assertFalse(any(op == "configure" for _, op, _ in t3.calls))

    def test_missing_effort_keeps_failover_for_a_busy_mate_and_leaves_its_turn_alone(self):
        levels = {"claude": 70, "devin": 0, "codex": 80, "agy": 80, "grok": 0}
        busy = without_options("claude", status="running", active_run="run-1")
        t3 = CatalogT3({"hub": make_snapshot("devin", hub=True), "backend": busy})
        healthy, _, _ = self.cycle(t3, levels)
        self.assertTrue(healthy)
        self.assertFalse(any(op == "configure" for _, op, _ in t3.calls))

    def test_spent_plan_moves_a_mate_with_missing_effort(self):
        levels = {"claude": 0, "devin": 0, "codex": 80, "agy": 0, "grok": 0}
        dead = without_options("claude", status="failed", error="Usage limit reached")
        t3 = CatalogT3({"hub": make_snapshot("devin", hub=True), "backend": dead})
        healthy, _, _ = self.cycle(t3, levels)
        self.assertTrue(healthy)
        self.assertEqual(t3.snapshots["backend"]["selection"]["instanceId"], "codex")
        self.assertEqual(len(self.continuations(t3)), 1)

    def test_deliberate_custom_choices_are_not_repaired(self):
        hub = without_options("claude", hub=True)
        self.assertEqual(pf.lane_selection("hub", hub["selection"]), hub["selection"])
        other = {"instanceId": "claudeAgent", "model": "claude-custom"}
        self.assertEqual(pf.lane_selection("backend", other), other)
        chosen = {
            "instanceId": "codex",
            "model": pf.PLANS["codex"].model,
            "options": [{"id": "reasoningEffort", "value": "high"}],
        }
        self.assertEqual(pf.lane_selection("backend", chosen), chosen)

    def test_catalog_checks_the_repaired_selection(self):
        asked = []

        class Adapter(pf.T3):
            def __init__(self):
                pass

            def call(self, thread_id, operation="read", snapshot=None, **kwargs):
                asked.extend(kwargs["targets"])
                return {"allowed": [True] * len(kwargs["targets"])}

        Adapter().eligible(IDS, {"backend": without_options("claude")})
        self.assertEqual(asked[-1]["selection"], pf.PLANS["claude"].selection(False))

    def test_unroutable_roles_are_named_until_failover_can_route_them(self):
        levels = {"claude": 70, "devin": 0, "codex": 80, "agy": 80, "grok": 0}
        custom = make_snapshot("claude")
        custom["selection"] = {"instanceId": "claudeAgent", "model": "claude-custom"}
        t3 = CatalogT3({"hub": make_snapshot("devin", hub=True), "backend": custom})
        healthy, state, out = self.cycle(t3, levels)
        self.assertFalse(healthy)
        self.assertIn("T3 catalog blocks routing", out)
        ledger = pf.failover_state_dir() / "state.json"
        ledger.parent.mkdir(parents=True)
        pf.save_state(ledger, state)
        roles = pf.unroutable_roles()
        self.assertEqual(roles["backend"], "unsupported custom selection")
        self.assertEqual(roles["ops"], "not in managed_failover_roles")
        t3.snapshots["backend"] = make_snapshot("claude")
        self.cycle(t3, levels, state)
        pf.save_state(ledger, state)
        self.assertNotIn("backend", pf.unroutable_roles())

    def test_no_failover_configured_reports_no_unroutable_roles(self):
        for flag in ("enable-hub", "enable-mates"):
            (pf.failover_config_dir() / flag).unlink()
        self.assertEqual(pf.unroutable_roles(), {})


if __name__ == "__main__":
    unittest.main()
