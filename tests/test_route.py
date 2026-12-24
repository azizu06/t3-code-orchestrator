"""Tests for deterministic multi-plan routing and dispatch-rule repair."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import route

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
        self.assertEqual([row[0] for row in ranked], ["codex", "devin", "claude"])
        skip_map = {provider: reason for provider, _, reason in skipped}
        self.assertIn("grok", skip_map)
        self.assertIn("agy", skip_map)

    def test_stale_or_missing_quota_is_never_ranked_eligible(self):
        _, ranked, skipped = route.pick("review", difficulty="medium", quota={})
        self.assertEqual(ranked, [])
        skip_map = {provider: reason for provider, _, reason in skipped}
        self.assertEqual(skip_map["codex"], "quota unavailable or stale")
        self.assertEqual(skip_map["claude"], "quota unavailable or stale")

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

    def test_host_only_and_claude_refusal(self):
        with self.assertRaises(ValueError):
            route.resolve("image-gen", difficulty="medium")
        model, effort, line = route.codex_route("image-gen", difficulty="medium")
        self.assertEqual((model, effort), ("gpt-6.2-sol", "medium"))
        self.assertIn("harness=codex", line)


if __name__ == "__main__":
    unittest.main()
