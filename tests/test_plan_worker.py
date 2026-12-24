"""Tests for plan_worker slot locks, API-key stripping, and receipt parsing."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import plan_worker as pw


class PlanWorkerTests(unittest.TestCase):
    def test_environment_strips_api_keys_and_sets_worker_flag(self):
        env = pw.environment(
            {
                "PATH": "/usr/bin",
                "GEMINI_API_KEY": "secret",
                "XAI_API_KEY": "secret2",
                "CLAUDECODE": "1",
            }
        )
        self.assertEqual(env["PLAN_WORKER"], "1")
        for key in ("GEMINI_API_KEY", "XAI_API_KEY", "CLAUDECODE"):
            self.assertNotIn(key, env)

    def test_read_result_parses_grok_and_gemini_and_halts_on_refusal(self):
        text, err = pw.read_result("grok", json.dumps({"text": "done", "stopReason": "end_turn", "is_error": False}), "", 0)
        self.assertEqual((text, err), ("done", None))
        stream = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}) + "\n"
        text, err = pw.read_result("agy", stream, "", 0)
        self.assertEqual((text, err), ("ok", None))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            text, err = pw.read_result("agy", "403 Terms of Service violation", "", 1, state_root=root)
            self.assertIsNone(text)
            self.assertIn("stopped", err)
            self.assertTrue((root / "agy.stopped").is_file())
            with self.assertRaises(pw.Unavailable):
                with pw.slot("agy", state_root=root):
                    pass

    def test_slot_blocks_when_live_agy_present(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(pw, "live_agy", return_value=True):
            with self.assertRaises(pw.Unavailable):
                with pw.slot("agy", state_root=Path(tmp)):
                    pass

    def test_blank_answer_reports_empty_error(self):
        text, err = pw.read_result("grok", json.dumps({"text": "   ", "stopReason": "end_turn", "is_error": False}), "", 0)
        self.assertIsNone(text)
        self.assertIn("empty", err)


if __name__ == "__main__":
    unittest.main()
