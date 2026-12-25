"""Quota-aware first-mate launch ranking and status reporting tests."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from t3_orchestrator import first_mate
from t3_orchestrator.t3_client import FakeT3Client


def run_cli(argv: list[str], *, client=None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = first_mate.main(argv, client=client)
    return code, out.getvalue(), err.getvalue()


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def quota_fixture(now=None, devin_percent=80):
    now = int(time.time()) if now is None else now
    reset = now + 3600
    specs = {
        "claude": ("all_models", 75, 10),
        "codex": ("all_models", 85, 90),
        "devin": ("included_quota", devin_percent, 80),
        "agy": ("gemini", 70, 50),
        "grok": ("all_products", 70, 40),
    }
    providers = []
    for provider, (scope, percent, priority) in specs.items():
        providers.append(
            {
                "provider": provider,
                "state": {"status": "fresh", "stale": False, "refreshedAt": iso(now)},
                "quotaSemantics": {
                    "effectiveAvailability": [
                        {
                            "scope": scope,
                            "status": "known",
                            "effectivePercentRemaining": percent,
                            "limitingWindowIds": ["w1"],
                            "boundedBy": ["w1"],
                            "selection": {"status": "known", "spendPriority": priority},
                        }
                    ]
                },
                "windows": [{"id": "w1", "percentRemaining": percent, "resetsAt": iso(reset)}],
            }
        )
    return {"generatedAt": iso(now), "providers": providers}, reset


class FirstMateQuotaTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_env = dict(os.environ)
        os.environ["HOME"] = str(self.tmp)
        os.environ["T3_ORCHESTRATOR_CONFIG_DIR"] = str(self.tmp / "cfg")
        os.environ["T3_ORCHESTRATOR_STATE_DIR"] = str(self.tmp / "state")
        os.environ["T3_ORCHESTRATOR_HIERARCHY"] = str(self.tmp / "cfg" / "hierarchy.json")
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()
        repo_cfg = Path(__file__).resolve().parents[1] / "examples/config"
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        for name in ("routing.json", "dispatch-rules.json"):
            (self.tmp / "cfg" / name).write_text((repo_cfg / name).read_text(encoding="utf-8"), encoding="utf-8")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def install_quota_stub(self, payload):
        bindir = self.tmp / "bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "quota-axi"
        script.write_text("#!/bin/sh\ncat <<'JSON'\n" + json.dumps(payload) + "\nJSON\n", encoding="utf-8")
        script.chmod(0o755)
        os.environ["PATH"] = str(bindir) + os.pathsep + self._old_env.get("PATH", "")

    def make_t3(self):
        t3 = FakeT3Client()
        t3.providers = [
            {
                "providerInstanceId": "claudeAgent",
                "driverKind": "claudeAgent",
                "constraints": [],
                "models": [
                    {
                        "id": "claude-sonnet-5-6",
                        "options": [{"id": "effort", "values": [{"id": "low"}, {"id": "medium"}, {"id": "high"}]}],
                    }
                ],
            },
            {
                "providerInstanceId": "codex",
                "driverKind": "codex",
                "constraints": [],
                "models": [
                    {
                        "id": "gpt-6.2-sol",
                        "options": [{"id": "reasoningEffort", "values": [{"id": "low"}, {"id": "medium"}, {"id": "high"}]}],
                    }
                ],
            },
            {
                "providerInstanceId": "acpRegistry_devin",
                "driverKind": "acp",
                "constraints": [],
                "models": [
                    {
                        "id": "swe-2-1-medium",
                        "options": [{"id": "effort", "values": [{"id": "low"}, {"id": "medium"}, {"id": "high"}]}],
                    }
                ],
            },
        ]
        return t3

    def launch_one(self, t3, goal="Repair the cache", task_id="t-quota"):
        code, out, err = run_cli(
            [
                "init",
                "--apply",
                "--create-threads",
                "--project",
                str(self.workspace),
                "--json",
            ],
            client=t3,
        )
        self.assertEqual(code, 0, err)
        project_id = json.loads(out)["project_id"] if "project_id" in json.loads(out) else list(t3.projects.keys())[0]
        code, out, err = run_cli(
            [
                "task",
                "create",
                task_id,
                "--owner",
                "crew-quota",
                "--parent",
                "hub",
                "--level",
                "crew-mate",
                "--goal",
                goal,
                "--done-cmd",
                "true",
                "--scope",
                "src/",
                "--effects",
                "local",
                "--delivery",
                "branch",
            ]
        )
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["task", "launch", task_id, "--project-id", project_id], client=t3)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_launch_reranks_with_agent_route_pick_instead_of_catalog_order(self):
        payload, _ = quota_fixture()
        self.install_quota_stub(payload)
        t3 = self.make_t3()
        launched = self.launch_one(t3)
        selection = launched["launch"]["modelSelection"]
        self.assertEqual(selection["instanceId"], "codex")
        self.assertEqual(selection["model"], "gpt-6.2-sol")

    def test_brief_plan_is_preference_not_binding_and_explicit_model_wins(self):
        payload, _ = quota_fixture(devin_percent=80)
        self.install_quota_stub(payload)
        t3 = self.make_t3()
        launched = self.launch_one(t3, goal="Use devin for this cache repair", task_id="t-quota-pref")
        selection = launched["launch"]["modelSelection"]
        self.assertEqual(selection["instanceId"], "acpRegistry_devin")
        self.assertEqual(selection["model"], "swe-2-1-medium")

        payload_down, _ = quota_fixture(devin_percent=0)
        self.install_quota_stub(payload_down)
        t3_down = self.make_t3()
        launched_down = self.launch_one(t3_down, goal="Use devin for this cache repair", task_id="t-quota-down")
        selection_down = launched_down["launch"]["modelSelection"]
        self.assertEqual(selection_down["instanceId"], "codex")

        t3_explicit = self.make_t3()
        self.launch_one(t3_explicit, goal="Prepare explicit-model test", task_id="t-quota-explicit-base")
        code, out, err = run_cli(
            [
                "task",
                "create",
                "t-explicit",
                "--owner",
                "crew-explicit",
                "--parent",
                "hub",
                "--level",
                "crew-mate",
                "--goal",
                "Repair with the named plan",
                "--done-cmd",
                "true",
                "--scope",
                "src/",
                "--effects",
                "local",
                "--delivery",
                "branch",
            ]
        )
        self.assertEqual(code, 0, err)
        project_id = list(t3_explicit.projects.keys())[0]
        code, out, err = run_cli(
            [
                "task",
                "launch",
                "t-explicit",
                "--project-id",
                project_id,
                "--model",
                "acpRegistry_devin:swe-2-1-medium",
            ],
            client=t3_explicit,
        )
        self.assertEqual(code, 0, err)
        explicit = json.loads(out)["launch"]["modelSelection"]
        self.assertEqual(explicit["instanceId"], "acpRegistry_devin")
        self.assertEqual(explicit["model"], "swe-2-1-medium")

    def test_status_lists_every_plan_with_percent_and_reset(self):
        payload, reset = quota_fixture(devin_percent=93)
        self.install_quota_stub(payload)
        code, out, err = run_cli(["status", "--offline", "--json"], client=FakeT3Client())
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertIn("plans", data)
        by_name = {row["plan"]: row for row in data["plans"]}
        self.assertEqual(set(by_name), {"claude", "devin", "codex", "agy", "grok"})
        self.assertEqual(by_name["devin"]["percent"], 93)
        self.assertAlmostEqual(by_name["devin"]["reset"], reset, places=0)

        code, out, err = run_cli(["status", "--offline"], client=FakeT3Client())
        self.assertEqual(code, 0, err)
        self.assertIn("Plans:", out)
        self.assertRegex(out, r"devin.*93%.*reset")


    def test_status_marks_stale_cached_plan_reading_but_still_shows_it(self):
        payload, reset = quota_fixture(devin_percent=93)
        devin = next(row for row in payload["providers"] if row["provider"] == "devin")
        devin["state"]["stale"] = True
        self.install_quota_stub(payload)
        t3 = self.make_t3()
        code, out, err = run_cli(["status", "--offline"], client=t3)
        self.assertEqual(code, 0, err)
        devin_line = next(line for line in out.splitlines() if line.strip().startswith("- devin:"))
        self.assertIn("93%", devin_line)
        self.assertIn("(stale)", devin_line)


if __name__ == "__main__":
    unittest.main()
