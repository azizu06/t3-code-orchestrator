"""Tests for narrow public-only prompt intake grammar and opt-outs."""
from __future__ import annotations

import tempfile
from pathlib import Path
import unittest

from t3_orchestrator import intake


class IntakeTests(unittest.TestCase):
    def test_splits_safe_public_topics_and_blocks_private_or_mixed_prompts(self):
        tasks = intake.assignments("Compare Redis and Memcached. Also compute the mean of 2, 4, 6.")
        self.assertEqual(len(tasks), 2)
        self.assertEqual({t["kind"] for t in tasks}, {"review", "mechanical"})
        self.assertEqual(intake.assignments("Read my private email and summarize it."), [])
        self.assertEqual(intake.assignments("Compare Redis and Memcached. Also check my inbox."), [])

    def test_opt_out_and_duplicate_claim_protection(self):
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "00000000-0000-4000-8000-000000000001",
            "turn_id": "turn-1",
            "prompt": "Explain Redis",
        }
        self.assertTrue(intake.eligible(event))
        self.assertFalse(intake.eligible({**event, "prompt": "Explain Redis, do not delegate"}))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = intake.claim(event, state_root=root)
            second = intake.claim(event, state_root=root)
            self.assertEqual(len(first), 1)
            self.assertIsNone(second)


if __name__ == "__main__":
    unittest.main()
