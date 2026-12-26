"""Hub dispatch budget, sleep limit, and proof that other mates are left alone."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import delegate_guard as guard
from t3_orchestrator import hub_guard

REPO = Path(__file__).resolve().parents[1]
HUB = "mcp:00000000-0000-4000-8000-000000000001"
MATE = "mcp:launch:" + "1" * 64
CREW = "thread:delegated-task:command%3Amcp%3Ax%3Adelegate-task%3Ay"
SHELL = {"tool_name": "Bash", "tool_input": {"command": "git log --oneline"}}
SEND = {
    "tool_name": "mcp__t3-code__t3_thread_send",
    "tool_input": {"threadId": MATE, "mode": "queue", "message": "Update the docs"},
}


class HubGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {
            "HOME": tmp.name,
            "T3CODE_HOME": str(self.root / "t3"),
            "T3_ORCHESTRATOR_CONFIG_DIR": str(self.root / "config"),
            "T3_ORCHESTRATOR_STATE_DIR": str(self.root / "state"),
        }
        patcher = patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / "config").mkdir()
        (self.root / "config/hierarchy.json").write_text(
            json.dumps(
                {
                    "hub": "hub",
                    "group": {"id": "g", "name": "hub"},
                    "roles": {"hub": HUB, "devtools": MATE, "ops": "mcp:launch:" + "2" * 64},
                    "domains": {"devtools": ["launchctl", "orchestrator"]},
                }
            )
        )
        (self.root / "config/delegate-guard.json").write_text(
            json.dumps({"hub_budget": {"warn": 2, "block": 3}, "max_sleep_seconds": 600})
        )
        (self.root / "t3/userdata").mkdir(parents=True)
        self.db = sqlite3.connect(self.root / "t3/userdata/statev2.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute(
            "CREATE TABLE orchestration_v2_projection_messages(thread_id,message_id,role,created_at,payload_json)"
        )
        self.message("m1", "user", "web", 1)

    def message(self, ident, author, source, at):
        payload = json.dumps({"createdBy": author, "creationSource": source})
        self.db.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,'user',?,?)", (HUB, ident, f"{at:03}", payload)
        )
        self.db.commit()

    def call(self, event=SHELL, thread=HUB):
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": thread}):
            result = guard.hub_hook(event)
        if result is None:
            return "pass", ""
        output = result["hookSpecificOutput"]
        if output.get("permissionDecision") == "deny":
            return "deny", output["permissionDecisionReason"]
        return "warn", output["additionalContext"]

    def test_budget_warns_then_blocks_and_names_the_owner(self):
        event = {"tool_name": "Bash", "tool_input": {"command": "launchctl list"}}
        self.assertEqual(self.call(event)[0], "pass")
        kind, text = self.call(event)
        self.assertEqual(kind, "warn")
        self.assertIn("hand this to devtools", text)
        self.assertEqual(self.call(event)[0], "warn")
        kind, text = self.call(event)
        self.assertEqual(kind, "deny")
        self.assertIn("send this to devtools", text)
        self.assertNotIn("\n", text)
        self.assertIn("its owner (devtools, ops)", self.call()[1])

    def test_only_a_message_a_person_typed_resets_the_count(self):
        for _ in range(3):
            self.call()
        self.message("m2", "agent", "mcp", 2)
        self.message("m3", "agent", "server", 3)
        self.message("m4", "user", "server", 4)
        self.assertEqual(self.call()[0], "deny")
        self.message("m5", "user", "mobile", 5)
        self.assertEqual(self.call()[0], "pass")

    def test_second_mates_crew_mates_and_native_children_are_never_budgeted(self):
        for thread in (MATE, CREW, "mcp:launch:" + "9" * 64):
            for _ in range(30):
                self.assertEqual(self.call(thread=thread), ("pass", ""))
        for _ in range(30):
            self.assertEqual(self.call({**SHELL, "agent_id": "native-child"}), ("pass", ""))
        self.assertEqual(self.call()[0], "pass")

    def test_coordination_calls_are_free(self):
        shell = [
            "first-mate status --json | head -40",
            "quota-axi; agent-route --pick --kind review --difficulty hard 2>/dev/null",
            "mate-message hub devtools TASK t1 <<'E'\n> quoted\nsleep 43200\nE",
            'mate-message hub ops ANSWER t2 "> quoted line"',
            "sleep 50; date; mate-status --json",
            "t3-delegate-guard --hub-override 'checking one line myself'",
        ]
        events = [{"tool_name": "Bash", "tool_input": {"command": command}} for command in shell]
        events += [
            {"tool_name": name, "tool_input": {}}
            for name in ("mcp__t3-code__delegate_task", "mcp__t3-code__t3_thread_read", "Read", "ToolSearch", "Skill")
        ]
        events.append(
            {"tool_name": "mcp__t3-code__tool_call", "tool_input": {"name": "t3_thread_send", "arguments": {}}}
        )
        for event in events * 2:
            self.assertEqual(self.call(event), ("pass", ""), event)

    def test_hub_queue_requires_a_dependency(self):
        kind, text = self.call(SEND)
        self.assertEqual(kind, "deny")
        self.assertIn("delegate_task", text)
        self.assertIn("WAITS-BECAUSE:", text)
        for message in ("Update the docs\nWAITS-BECAUSE:  ", "Update the docs (WAITS-BECAUSE: draft)"):
            with self.subTest(message=message):
                args = {**SEND["tool_input"], "message": message}
                self.assertEqual(self.call({**SEND, "tool_input": args})[0], "deny")

    def test_hub_queue_with_a_dependency_is_allowed(self):
        args = {**SEND["tool_input"], "message": "Update the docs\nWAITS-BECAUSE: needs the API review result"}
        self.assertEqual(self.call({**SEND, "tool_input": args}), ("pass", ""))

    def test_hub_non_queue_modes_are_allowed(self):
        for mode in ("auto", "steer", "restart"):
            with self.subTest(mode=mode):
                args = {**SEND["tool_input"], "mode": mode}
                self.assertEqual(self.call({**SEND, "tool_input": args}), ("pass", ""))

    def test_queue_rule_leaves_other_threads_and_native_children_alone(self):
        self.assertEqual(self.call(SEND, MATE), ("pass", ""))
        self.assertEqual(self.call({**SEND, "agent_id": "native-child"}), ("pass", ""))

    def test_malformed_queue_input_is_allowed(self):
        self.assertEqual(self.call({**SEND, "tool_input": "{broken"}), ("pass", ""))
        self.assertEqual(self.call({**SEND, "tool_input": {**SEND["tool_input"], "message": []}}), ("pass", ""))

    def test_queued_result_adds_non_blocking_context(self):
        event = {
            **SEND,
            "hook_event_name": "PostToolUse",
            "tool_input": {**SEND["tool_input"], "mode": "auto"},
            "tool_response": [{"type": "text", "text": '{"delivery":"queued"}'}],
        }
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": HUB}):
            result = guard.hub_hook(event)
        output = (result or {}).get("hookSpecificOutput", {})
        self.assertEqual(output.get("hookEventName"), "PostToolUse")
        self.assertNotIn("permissionDecision", output)
        self.assertIn("delegate_task", output["additionalContext"])
        self.assertIn("WAITS-BECAUSE:", output["additionalContext"])
        self.assertEqual(self.call(event, MATE), ("pass", ""))
        self.assertEqual(self.call({**event, "tool_name": "mcp__t3-code__t3_thread_read"}), ("pass", ""))
        for response in ({"delivery": "queued"}, {"structuredContent": {"delivery": "queued"}}):
            with self.subTest(response=response):
                self.assertEqual(self.call({**event, "tool_response": response})[0], "warn")
        for response in ('{"delivery":"steered"}', '{broken', '{"message":"queued"}'):
            with self.subTest(response=response):
                self.assertEqual(self.call({**event, "tool_response": response}), ("pass", ""))

    def test_hands_on_surfaces_are_counted(self):
        for name, args in (
            ("Bash", {"command": "cat notes.md"}),
            ("Bash", {"command": "first-mate status; git push"}),
            ("Bash", {"command": "quota-axi; echo x > notes.md"}),
            ("Bash", {"command": "quota-axi; sed -i '' s/a/b/ notes.md"}),
            ("exec", {"command": "ls"}),
            ("Edit", {"file_path": "a"}),
            ("write", {"file_path": "a"}),
            ("NotebookEdit", {}),
            ("mcp__browser-harness__browser_click", {}),
            ("mcp__computer-use__click", {}),
            ("mcp__t3-code__tool_call", {"name": "preview_act", "arguments": "{}"}),
            ("mcp_call_tool", {"server_name": "argent", "tool_name": "gesture-tap", "arguments": {}}),
        ):
            with self.subTest(name=name, args=args):
                self.assertTrue(hub_guard.hands_on(name, args))

    def test_override_is_logged_and_lasts_until_the_next_user_message(self):
        for _ in range(4):
            self.call()
        self.assertEqual(self.call()[0], "deny")
        run = lambda reason, thread: subprocess.run(
            [sys.executable, "-m", "t3_orchestrator.delegate_guard", "--hub-override", reason],
            env={**os.environ, "PYTHONPATH": str(REPO / "src"), "T3CODE_THREAD_ID": thread},
            capture_output=True,
            text=True,
        )
        self.assertEqual(run("because", HUB).returncode, 1)
        self.assertEqual(run("one line fix here", MATE).returncode, 1)
        self.assertEqual(self.call()[0], "deny")
        self.assertEqual(run("one line fix here", HUB).returncode, 0)
        log = self.root / "state/t3-delegate-guard/hub-overrides.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(row["reason"], row["message"]) for row in rows], [("one line fix here", "m1")])
        self.assertEqual([self.call()[0] for _ in range(4)], ["warn", "warn", "warn", "deny"])
        self.message("m2", "user", "web", 2)
        self.assertEqual([self.call()[0] for _ in range(4)], ["pass", "warn", "warn", "deny"])

    def test_override_that_cannot_be_logged_grants_nothing(self):
        for _ in range(3):
            self.call()
        self.assertEqual(self.call()[0], "deny")
        log = self.root / "state/t3-delegate-guard/hub-overrides.jsonl"
        log.mkdir()
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": HUB}), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(guard.hub_override("one line fix here"), 1)
        self.assertIn("override refused", err.getvalue())
        self.assertEqual(self.call()[0], "deny")
        log.rmdir()
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": HUB}), redirect_stdout(io.StringIO()):
            self.assertEqual(guard.hub_override("one line fix here"), 0)
        self.assertEqual([self.call()[0] for _ in range(4)], ["warn", "warn", "warn", "deny"])

    def test_long_sleeps_are_rejected_for_every_mate(self):
        long_waits = [
            ("Bash", {"command": "sleep 43200"}),
            ("exec", {"command": "sleep 12h && first-mate status"}),
            ("Bash", {"command": "bash -c 'sleep 1d'"}),
            ("Bash", {"command": "sleep infinity"}),
            ("Bash", {"command": "python3 -c 'import time; time.sleep(43200)'"}),
            ("schedule", {"DurationSeconds": 43200, "Prompt": "audit"}),
            ("ScheduleWakeup", {"delaySeconds": 3600}),
            ("clock__sleep", {"duration_ms": 601000}),
            ("mcp__clock__sleep", {"durationMs": 601000}),
            ("wait_agent", {"timeout_ms": 601000}),
            ("Bash", {"command": 'python3 -c "import time; time.sleep(1_200)"'}),
            ("Bash", {"command": "python3 -c 'time.sleep(1__0)'; sleep 43200"}),
            ("Bash", {"command": "python3 - <<'E'\nfrom time import sleep\nsleep(1.2e3)\nE"}),
            ("Bash", {"command": "python3 -c 'import asyncio; asyncio.run(asyncio.sleep(20 * 60))'"}),
        ]
        for thread in (HUB, MATE, CREW):
            for name, args in long_waits:
                with self.subTest(thread=thread[:12], args=args):
                    kind, text = self.call({"tool_name": name, "tool_input": args}, thread)
                    self.assertEqual(kind, "deny")
                    self.assertIn("schedule_task", text)
        for name, args in (
            ("Bash", {"command": "sleep 600"}),
            ("Bash", {"command": "for i in 1 2 3; do sleep 15; done"}),
            ("Bash", {"command": "echo 'sleep 43200'"}),
            ("mcp__t3-code__schedule_task", {"seconds": 43200}),
            ("clock__sleep", {"duration_ms": 600000}),
            ("wait_agent", {"timeout_ms": 600000}),
            ("Bash", {"command": "python3 -c 'import time; time.sleep(6_00)'"}),
            ("Bash", {"command": "ls", "timeout_ms": 601000}),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.call({"tool_name": name, "tool_input": args}, MATE), ("pass", ""))

    def test_unreadable_state_and_switches_never_block(self):
        flags = self.root / "config/delegate-guard"
        flags.mkdir()
        (flags / "advisory").touch()
        self.assertEqual([self.call()[0] for _ in range(5)][-1], "warn")
        (flags / "advisory").unlink()
        self.assertEqual(self.call()[0], "deny")
        (flags / "disabled").touch()
        self.assertEqual(self.call()[0], "pass")
        (flags / "disabled").unlink()
        (self.root / "t3/userdata/statev2.sqlite").unlink()
        self.assertEqual(self.call()[0], "pass")
        with patch.dict(os.environ):
            os.environ.pop("T3CODE_THREAD_ID", None)
            self.assertIsNone(guard.hub_hook({"tool_name": "Bash", "tool_input": {"command": "sleep 43200"}}))

    def test_default_hook_mode_does_not_apply_the_budget(self):
        event = json.dumps(SHELL)
        env = {**os.environ, "PYTHONPATH": str(REPO / "src"), "T3CODE_THREAD_ID": HUB}
        run = lambda *flags: subprocess.run(
            [sys.executable, "-m", "t3_orchestrator.delegate_guard", *flags],
            input=event, env=env, capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual([run() for _ in range(5)], [""] * 5)
        self.assertIn('"permissionDecision": "deny"', [run("--hub-guard") for _ in range(4)][-1])


if __name__ == "__main__":
    unittest.main()
