"""Contract fixtures for the T3 delegate_task pre-tool routing guard."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from t3_orchestrator import delegate_guard as guard
from t3_orchestrator.shell_scan import shell_commands

REPO = Path(__file__).resolve().parents[1]
CODEX = {"providerInstanceId": "codex", "model": "gpt-6.2-sol", "options": {"reasoningEffort": "medium"}}
T3 = "mcp__t3_code_direct__delegate_task"


def call(target=CODEX, task="Check a receipt."):
    return {"task": task, "target": target}


def fixture(tool=T3, args=None):
    return {"tool_name": tool, "tool_input": call() if args is None else args}


class GuardTests(unittest.TestCase):
    def test_only_identified_delegate_shapes(self):
        variants = [
            fixture(),
            fixture("mcp__t3-code__tool_call", {"name": "delegate_task", "arguments": json.dumps(call())}),
            fixture(
                "mcp_call_tool",
                {"server_name": "t3-code", "tool_name": "delegate_task", "arguments": json.dumps(call())},
            ),
            fixture("MCP:delegate_task"),
            fixture("Bash", {"command": "t3 acp-mcp-call delegate_task '" + json.dumps(call()) + "'"}),
        ]
        for payload, surface in zip(
            variants, ("direct", "t3-wrapper", "devin-mcp", "cursor-unqualified", "t3-cli")
        ):
            with self.subTest(surface=surface):
                seen = guard.identify(payload, shell_commands)
                self.assertEqual(seen.args, call())
                self.assertEqual(seen.surface, surface)
                self.assertEqual(seen.certain, surface != "cursor-unqualified")

    def test_t3_packaged_and_standalone_acp_shell_shapes(self):
        for prefix in (
            "acp-mcp-call",
            'ELECTRON_RUN_AS_NODE=1 "$T3_ACP_MCP_NODE" acp-mcp-call',
            'ELECTRON_RUN_AS_NODE=1 "$T3_ACP_MCP_NODE" ${T3_ACP_MCP_ENTRYPOINT:+"$T3_ACP_MCP_ENTRYPOINT"} acp-mcp-call',
        ):
            command = prefix + " delegate_task '" + json.dumps(call()) + "'"
            with self.subTest(prefix=prefix):
                found = guard.identify(fixture("exec", {"command": command}), shell_commands)
                self.assertEqual(found, guard.Call(call(), "t3-cli", True))

    def test_unrelated_native_and_mcp_tools_are_ignored(self):
        for payload in (
            fixture("Agent"),
            fixture("spawn_agent"),
            fixture("run_subagent"),
            fixture("mcp__other__delegate_task"),
            fixture("mcp__t3_code__t3_thread_send"),
            fixture("mcp_call_tool", {"server_name": "other", "tool_name": "delegate_task", "arguments": call()}),
            fixture("mcp__t3_code__tool_call", {"name": "preview_status", "arguments": {}}),
            fixture("Bash", {"command": "echo t3 acp-mcp-call delegate_task"}),
        ):
            with self.subTest(tool=payload["tool_name"]):
                self.assertIsNone(guard.identify(payload, shell_commands))

    def test_definite_invalid_targets_and_plan_exclusions(self):
        for target in (
            [CODEX],
            {**CODEX, "model": 99},
            {**CODEX, "driverKind": "claudeAgent"},
            {**CODEX, "model": "claude-sonnet-5-6"},
            {"providerInstanceId": "claudeAgent", "model": "claude-fable-5-2"},
        ):
            with self.subTest(target=target):
                blocks, _ = guard.evaluate(
                    guard.Call(call(target), "direct", True),
                    "mcp:00000000-0000-4000-8000-000000000001",
                    quota=lambda _: ([], []),
                )
                self.assertTrue(blocks)

    def test_supported_option_clear_and_pair_shapes(self):
        for options in (None, [], {}, [{"id": "reasoningEffort", "value": "medium"}]):
            with self.subTest(options=options):
                self.assertEqual(guard.target_findings(call({**CODEX, "options": options}))[1], [])
        self.assertTrue(guard.target_findings(call({**CODEX, "options": [{"id": "missing-value"}]}))[1])

    def test_custom_effort_pin_is_advisory_and_driver_pin_is_supported(self):
        target = {"providerInstanceId": "pi", "model": "openai-codex/gpt-6-luna", "options": {"effort": "medium"}}
        _, blocks, notes = guard.target_findings(
            call(target, "T3-PIN provider=pi model=openai-codex/gpt-6-luna effort=medium\r\nCheck")
        )
        self.assertFalse(blocks)
        self.assertIn("custom provider's pinned effort", notes[0])
        driver_target = dict(CODEX)
        driver_target.pop("providerInstanceId")
        driver_target["driverKind"] = "codex"
        _, blocks, _ = guard.target_findings(
            call(driver_target, "T3-PIN provider=codex model=gpt-6.2-sol effort=medium")
        )
        self.assertFalse(blocks)

    def test_compound_redirections_and_unrelated_wrappers_preserve_later_denial(self):
        invalid = call({**CODEX, "driverKind": "claudeAgent"})
        other = json.dumps({"name": "preview_status", "arguments": {}})
        command = (
            "t3 acp-mcp-call tool_call '"
            + other
            + "' && t3 acp-mcp-call delegate_task '"
            + json.dumps(call())
            + "' && t3 acp-mcp-call delegate_task '"
            + json.dumps(invalid)
            + "' 2>&1"
        )
        with tempfile.TemporaryDirectory() as directory, patch.object(guard, "record"):
            decision = guard.hook(
                fixture("Bash", {"command": command}), shell_commands, cfg_dir=Path(directory)
            )["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")

    def test_clean_home_cli(self):
        invalid = call({**CODEX, "driverKind": "claudeAgent"})
        with tempfile.TemporaryDirectory() as directory:
            env = {
                **os.environ,
                "HOME": directory,
                "PYTHONPATH": str(REPO / "src"),
            }
            for flags, payload in (
                ([], fixture(args=invalid)),
                (["--codex"], fixture(args=json.dumps(invalid))),
            ):
                result = subprocess.run(
                    [sys.executable, "-m", "t3_orchestrator.delegate_guard", *flags],
                    input=json.dumps(payload),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=5,
                )
                self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
            record = Path(directory) / ".local/state/t3-orchestrator/t3-delegate-guard/events.jsonl"
            rows = [json.loads(raw) for raw in record.read_text().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(set(row) == {"at", "surface", "decision"} for row in rows))

    def test_pin_is_validation_only_and_supports_inheritance(self):
        target = {**CODEX, "driverKind": "codex"}
        good = "T3-PIN provider=codex model=gpt-6.2-sol effort=medium\nCheck a receipt."
        bad = good.replace("medium", "high")
        self.assertEqual(guard.target_findings(call(target, good))[1], [])
        self.assertIn("T3-PIN disagrees", guard.target_findings(call(target, bad))[1][0])
        self.assertFalse(guard.target_findings({"task": "Inherit the local model"})[1])

    def test_codex_lineage_requires_unique_active_thread(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"T3CODE_HOME": folder}):
            path = Path(folder) / "userdata/statev2.sqlite"
            path.parent.mkdir()
            self.assertIsNone(guard.codex_caller("session"))
            self.assertFalse(path.exists())
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            db.executescript(
                """
                CREATE TABLE orchestration_v2_projection_threads(thread_id,active_provider_thread_id,archived_at,deleted_at);
                CREATE TABLE orchestration_v2_projection_provider_threads(thread_id,provider_thread_id,driver,status,payload_json);
                INSERT INTO orchestration_v2_projection_threads VALUES ('hub','p',NULL,NULL);
                INSERT INTO orchestration_v2_projection_provider_threads VALUES
                    ('hub','p','codex','active','{"nativeThreadRef":{"driver":"codex","nativeId":"session"}}');
            """
            )
            self.assertEqual(guard.codex_caller("session"), "hub")
            self.assertIsNone(guard.codex_caller("other"))
            db.executescript("UPDATE orchestration_v2_projection_threads SET archived_at=1;")
            self.assertIsNone(guard.codex_caller("session"))

    def test_child_lineage_and_unqualified_and_global_advisory(self):
        item = guard.Call(call(), "direct", True)
        blocks, notes = guard.evaluate(item, "thread:delegated-task:task-key", quota=lambda _: ([], []))
        self.assertEqual(blocks, [])
        self.assertIn("Crew Mate", notes[0])
        invalid = call({**CODEX, "driverKind": "claudeAgent"})
        for candidate, globally_advisory in (
            (guard.Call(invalid, "cursor-unqualified", False), False),
            (guard.Call(invalid, "direct", True), True),
        ):
            blocks, notes = guard.evaluate(candidate, "mcp:123", advisory=globally_advisory)
            self.assertEqual(blocks, [])
            self.assertIn("different T3 targets", notes[0])

    def test_fresh_quota_blocks_confirmed_limits_only(self):
        generated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for provider, lane, scope, remaining, state, hard in (
            ("codex", "codex", "all_models", 0, "fresh", True),
            ("codex", "codex", "all_models", 50, "stale", False),
            ("cursor", "grok", "all_products", 40, "fresh", True),
            ("cursor", "grok", "all_products", 41, "fresh", False),
            ("claudeAgent", "claude", "all_models", 19.9, "fresh", True),
            ("claudeAgent", "claude", "all_models", 20, "fresh", False),
            ("acpRegistry_devin", "devin", "included_quota", 50, "auth_required", False),
        ):
            with self.subTest(provider=provider, remaining=remaining, state=state):
                payload = {
                    "generatedAt": generated,
                    "providers": [
                        {
                            "provider": lane,
                            "state": {"status": state},
                            "quotaSemantics": {
                                "effectiveAvailability": [
                                    {"scope": scope, "status": "known", "effectivePercentRemaining": remaining}
                                ]
                            },
                        }
                    ],
                }
                reply = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
                with patch("shutil.which", return_value="quota-axi"), patch("subprocess.run", return_value=reply):
                    blocks, notes = guard.quota_findings((provider, CODEX["model"]))
                self.assertEqual(bool(blocks), hard)
                if state != "fresh":
                    self.assertTrue(notes)

    def test_configured_floor_honored_for_any_provider(self):
        generated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for remaining, blocked in ((20, True), (30, False)):
            payload = {
                "generatedAt": generated,
                "providers": [
                    {
                        "provider": "codex",
                        "state": {"status": "fresh"},
                        "quotaSemantics": {
                            "effectiveAvailability": [
                                {"scope": "all_models", "status": "known", "effectivePercentRemaining": remaining}
                            ]
                        },
                    }
                ],
            }
            reply = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
            with patch("shutil.which", return_value="quota-axi"), patch("subprocess.run", return_value=reply):
                blocks, _ = guard.quota_findings(("codex", CODEX["model"]), policy={"floors": {"codex": 25}})
            self.assertEqual(bool(blocks), blocked)

    def test_local_quota_cannot_deny_remote_environment_and_timeout_is_advisory(self):
        item = guard.Call(call({**CODEX, "environmentId": "linked-remote"}), "direct", True)
        with patch.dict(os.environ, {"T3CODE_ENVIRONMENT_ID": "local"}), patch.object(guard, "record"):
            blocks, notes = guard.evaluate(item, "mcp:123", quota=lambda _: (["local plan exhausted"], []))
        self.assertEqual(blocks, [])
        self.assertIn("explicitly targeted T3 environment", notes[0])
        with patch("shutil.which", return_value="quota-axi"), patch(
            "subprocess.run", side_effect=subprocess.TimeoutExpired([], 2)
        ):
            blocks, notes = guard.quota_findings(("codex", CODEX["model"]))
        self.assertFalse(blocks)
        self.assertIn("unavailable", notes[0])

    def test_hook_protocol_preserves_native_tools_and_off_switch(self):
        invalid = call({**CODEX, "driverKind": "claudeAgent"})
        with tempfile.TemporaryDirectory() as directory, patch.object(guard, "record") as record:
            config = Path(directory)
            self.assertIsNone(guard.hook(fixture("Agent", invalid), shell_commands, cfg_dir=config))
            record.assert_not_called()
            decision = guard.hook(fixture(args=invalid), shell_commands, cfg_dir=config)["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "deny")
            (config / "advisory").touch()
            decision = guard.hook(fixture(args=invalid), shell_commands, cfg_dir=config)["hookSpecificOutput"]
            self.assertNotIn("permissionDecision", decision)
            self.assertIn("different T3 targets", decision["additionalContext"])
            (config / "disabled").touch()
            self.assertIsNone(guard.hook(fixture(args=invalid), shell_commands, cfg_dir=config))


if __name__ == "__main__":
    unittest.main()
