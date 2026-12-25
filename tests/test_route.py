"""Tests for deterministic multi-plan routing and dispatch-rule repair."""
from __future__ import annotations

from collections import Counter
from datetime import date
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import plan_failover, route, route_rules
from tests.test_plan_failover import make_snapshot, quota_payload

EXAMPLES = Path(__file__).resolve().parents[1] / "examples/config"


class RouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg_dir = Path(tmp.name)
        shutil.copy(EXAMPLES / "routing.json", self.cfg_dir / "routing.json")
        shutil.copy(EXAMPLES / "dispatch-rules.json", self.cfg_dir / "dispatch-rules.json")
        env = patch.dict(os.environ, {"T3_ORCHESTRATOR_CONFIG_DIR": str(self.cfg_dir)})
        env.start()
        self.addCleanup(env.stop)

    def test_difficulty_and_three_axis_scoring(self):
        model, effort, score = route.resolve("mechanical", difficulty="easy")
        self.assertEqual((model, effort, score), ("haiku", "low", None))
        model, effort, score = route.resolve("research", "low", "low", "direct")
        self.assertEqual((model, effort, score), ("sonnet", "medium", 0))
        model, effort, score = route.resolve("architecture", "high", "high", "none")
        self.assertEqual((model, effort, score), ("fable", "high", 6))

    def test_pick_ranks_by_spend_priority_and_respects_floors_and_runway(self):
        quota = {
            "claude": {"all_models": {"effectivePercentRemaining": 60, "selection": {"spendPriority": 20}}},
            "codex": {"all_models": {"effectivePercentRemaining": 80, "selection": {"spendPriority": 50}}},
            "agy": {
                "all_models": {
                    "effectivePercentRemaining": 30,
                    "selection": {"spendPriority": 70},
                    "runway": {"status": "projected_exhaustion", "usableRunwaySeconds": 1800},
                }
            },
            "grok": {"all_products": {"effectivePercentRemaining": 40, "selection": {"spendPriority": 90}}},
            "devin": {"included_quota": {"effectivePercentRemaining": 75, "selection": {"spendPriority": 40}}},
        }
        tier, ranked, skipped = route.pick("review", difficulty="medium", quota=quota)
        self.assertEqual(tier, "medium")
        self.assertEqual([row[0] for row in ranked], ["codex", "devin", "devin_terra", "devin_sonnet", "claude"])
        skip_map = {provider: reason for provider, _, reason in skipped}
        self.assertIn("grok", skip_map)
        self.assertIn("agy", skip_map)

    def test_stale_or_missing_quota_is_never_ranked_eligible(self):
        _, ranked, skipped = route.pick("review", difficulty="medium", quota={})
        self.assertEqual(ranked, [])
        skip_map = {provider: reason for provider, _, reason in skipped}
        self.assertEqual(skip_map["codex"], "quota unavailable or stale")
        self.assertEqual(skip_map["claude"], "quota unavailable or stale")

    def expire(self, provider, last):
        path = self.cfg_dir / "dispatch-rules.json"
        data = json.loads(path.read_text())
        for rule in data["rules"]:
            for use in rule["use"]:
                if use["harness"] == provider:
                    use["expires"] = last
        path.write_text(json.dumps(data))

    def test_plan_is_picked_through_its_last_day_and_never_after(self):
        self.expire("grok", "2026-12-25")
        quota = {"grok": {"all_products": {"effectivePercentRemaining": 90, "selection": {"spendPriority": 90}}}}
        for today, expected in ((date(2026, 12, 25), ["grok"]), (date(2026, 12, 26), []), (date(2027, 1, 1), [])):
            with self.subTest(today=today), patch.object(route_rules, "date", wraps=date) as clock:
                clock.today.return_value = today
                for tier in route.DIFFICULTIES:
                    _, ranked, skipped = route.pick("engineering", difficulty=tier, quota=quota)
                    self.assertEqual([row[0] for row in ranked], expected)
                    if not expected:
                        self.assertIn("plan ended 2026-12-25", [row[2] for row in skipped])
                self.assertEqual(route.ended_providers(), set() if expected else {"grok"})

    def test_invalid_expiry_date_is_rejected_with_the_last_valid_rules_kept(self):
        cfg = route.load()
        route.dispatch_table(cfg)
        self.expire("grok", "next week")
        with self.assertRaises(ValueError):
            route.parse_rules(self.cfg_dir / "dispatch-rules.json", cfg)
        self.assertNotIn("expires", route.dispatch_table(cfg)["medium"]["grok"])
        self.assertEqual(route.ended_providers(), set())

    def test_plan_failover_leaves_and_never_picks_an_ended_plan(self):
        now = 1_700_000_000
        payload = quota_payload(now, {lane: 90 for lane in plan_failover.PLANS})
        plans = plan_failover.quotas(payload, now, ended={"grok"})
        self.assertEqual(plans["grok"].reason("grok", False), "plan ended")
        lane, reason, _ = plan_failover.choose("ops", make_snapshot("grok"), {}, plans, Counter(), "claude", now)
        self.assertNotEqual(lane, "grok")
        self.assertEqual(reason, "plan ended")

    def test_broken_rules_fallback_and_repair(self):
        cfg = route.load()
        table = route.dispatch_table(cfg)
        self.assertIn("medium", table)
        rules_file = self.cfg_dir / "dispatch-rules.json"
        rules_file.write_text("{corrupt")
        fallback = route.dispatch_table(cfg)
        self.assertEqual(fallback["easy"]["codex"]["model"], "gpt-6-luna")
        message = route.repair_rules(cfg)
        self.assertIn("restored the last valid rules", message)
        self.assertEqual(route.parse_rules(rules_file, cfg)["medium"]["claude"]["model"], "sonnet")

    def test_devin_offers_other_vendors_for_writing_and_hard_work(self):
        quota = {"devin": {"included_quota": {"effectivePercentRemaining": 75, "selection": {"spendPriority": 4}}}}
        for kind, tier, wanted in (("writing", "hard", {"devin_astra", "devin_neon"}), ("engineering", "hard", {"devin_sol", "devin_neon", "devin"}),
                                   ("engineering", "top", {"devin_astra"}), ("review", "medium", {"devin", "devin_terra", "devin_sonnet"})):
            with self.subTest(kind=kind, tier=tier):
                self.assertEqual({row[0] for row in route.pick(kind, difficulty=tier, quota=quota)[1]}, wanted)

    def test_a_small_claude_plan_takes_heavy_work_last(self):
        cfg = route.load()
        cfg["providers"]["claude_limit"] = {
            "starts": "2000-01-01T00:00:00+00:00", "row": "devin_claude", "last_resort": ["top"],
            "plan": {"quota_provider": "devin", "quota_scope": "included_quota"},
            "moved": {tier: {"model": "claude-fable-5-2-medium", "effort": "high"} for tier in ("hard", "top")},
            "normal_quota_kinds": [], "not_for": ["computer-use"],
        }
        rows = {"claude": ("all_models", 9), "devin": ("included_quota", 4)}
        quota = {plan: {scope: {"effectivePercentRemaining": 75, "selection": {"spendPriority": priority}}}
                 for plan, (scope, priority) in rows.items()}
        order = [row[:2] for row in route.pick("engineering", difficulty="top", cfg=cfg, quota=quota)[1]]
        self.assertEqual((order[0], order[-1]), (("devin_claude", "claude-fable-5-2-medium"), ("claude", "fable")))
        self.assertNotIn("claude", [row[0] for row in route.pick("engineering", difficulty="hard", cfg=cfg, quota=quota)[1]])
        self.assertEqual(route.moved_route("engineering", None, None, None, "top", cfg)[0], "devin_claude")
        self.assertEqual(route.resolve("engineering", difficulty="top", cfg=cfg)[0], "fable")

    def test_host_only_and_claude_refusal(self):
        with self.assertRaises(ValueError):
            route.resolve("image-gen", difficulty="medium")
        model, effort, line = route.codex_route("image-gen", difficulty="medium")
        self.assertEqual((model, effort), ("gpt-6.2-sol", "medium"))
        self.assertIn("harness=codex", line)


if __name__ == "__main__":
    unittest.main()
