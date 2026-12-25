"""Plan runs: planner failure, early quota return, launch rounds, review, retry and replan."""
from __future__ import annotations

from collections import Counter
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from t3_orchestrator import outcomes, plan_cli, plan_run, planner, route
from tests.test_plan_rules import CONFIG, context, piece, quota, wait

EXAMPLES = Path(__file__).resolve().parents[1] / "examples/config"
BRIEF = "Three jobs for the parser repo.\n1. Fix the parser.\n2. Fix the printer.\n3. Join both and open a pull request.\n"
SEAT = {"plan": "devin", "model": "swe-2.1", "effort": "medium"}


def full(task):
    return {"tabs": [], "needs": [], "gated": [], "check": "direct", "minutes": 10, "pick": SEAT,
            "fallback": {**SEAT, "plan": "codex", "model": "gpt-6.2-sol"},
            "reviewer": {**SEAT, "model": "gpt-6.2-sol"}, **task}


def reply(*tasks):
    return lambda *_: ("Here is the plan:\n" + json.dumps({"tasks": [full(t) for t in tasks]}), {})


THREE = reply(piece(1), piece(2), piece(3, writes=[], after=[wait("T1"), wait("T2")]))


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("routing.json", "dispatch-rules.json"):
            shutil.copy(EXAMPLES / name, self.root / name)
        env = {"T3_ORCHESTRATOR_CONFIG_DIR": tmp.name, "T3_ORCHESTRATOR_STATE_DIR": str(self.root / "state"),
               "T3CODE_HOME": str(self.root / "t3")}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def create(self, caller=THREE, ctx=None, brief=BRIEF, **options):
        return plan_run.create(brief, tmp_dir(), "bounded-impl", "medium", context=ctx or context(), caller=caller, **options)

    def names(self, calls):
        return [call["task"] for call in calls]

    def test_ready_pieces_launch_together_and_the_rest_follow(self):
        run = self.create()
        calls, waits = plan_run.launch_ready(run, context())
        self.assertEqual(sorted(self.names(calls)), ["T1", "T2"])
        self.assertIn("needs_result T1", waits["T3"])
        self.assertEqual(plan_run.launch_ready(run, context())[0], [])
        plan_run.finish(run, "T1", "pass", "", context())
        self.assertEqual(plan_run.launch_ready(run, context())[0], [])
        plan_run.finish(run, "T2", "pass", "", context())
        self.assertEqual(self.names(plan_run.launch_ready(run, context())[0]), ["T3"])

    def test_launch_call_names_the_model_effort_and_a_stable_request(self):
        run = self.create()
        call = plan_run.launch_ready(run, context())[0][0]
        self.assertEqual(call["tool"], "delegate_task")
        self.assertEqual(call["arguments"]["target"]["options"], {"thought_level": "medium"})
        self.assertEqual(call["arguments"]["clientRequestId"], f"{run['id']}:T1:work:1")
        self.assertIn(BRIEF.strip(), call["arguments"]["task"])
        self.assertNotIn("runtimeMode", call["arguments"])

    def test_planner_down_bad_json_and_timeout_fall_back_to_agent_route(self):
        def down(*_):
            raise OSError("no planner")

        ranked = [("codex", "gpt-6.2-sol", 80, 1.0, "medium")]
        for caller in (down, lambda *_: ("{not json", {}), lambda *_: ('{"tasks": [{"id": "T1"}]}', {})):
            with self.subTest(caller=caller), patch.object(route, "pick", return_value=("medium", ranked, [])):
                run = self.create(caller)
                self.assertEqual((run["source"], len(run["tasks"])), ("agent-route", 1))
                call = plan_run.launch_ready(run, context())[0][0]
                self.assertEqual((call["plan"], call["model"]), ("codex", "gpt-6.2-sol"))
        ticks = iter([0, 0, 500, 500, 500])
        with self.assertRaises(planner.PlannerDown):
            planner.plan(BRIEF, context(), tmp_dir(), caller=down, clock=lambda: next(ticks))

    def test_no_model_catalog_still_reaches_agent_route(self):
        ctx = context()
        ctx.models = []
        ranked = [("devin_claude", "claude-opus-5-6-medium", 80, 1.0, "high")]
        with patch.object(route, "pick", return_value=("hard", ranked, [])):
            for brief in (BRIEF, "Rename foo to bar."):
                run = self.create(ctx=ctx, brief=brief)
                target = plan_run.launch_ready(run, ctx)[0][0]["arguments"]["target"]
                self.assertEqual((run["source"], target["model"]), ("agent-route", "claude-opus-5-6-medium"))

    def test_a_short_brief_that_sends_something_is_held(self):
        run = self.create(brief="Send the email to the recruiter now.")
        self.assertIn("send", run["tasks"][0]["hold"])

    def test_results_of_planned_pieces_are_not_imported_twice(self):
        self.assertTrue(outcomes.OWN_RUN.search("node:delegate-task%3A20261225-1-ab%3AT1%3Awork%3A1"))
        self.assertTrue(outcomes.OWN_RUN.search("node:delegate-task%253A1-ab%253AT1%253Areview%253A2"))
        self.assertFalse(outcomes.OWN_RUN.search("node:delegate-task%3Aquota-review-20261225"))

    def test_fallback_with_no_quota_launches_nothing(self):
        with patch.object(route, "pick", return_value=("medium", [], [("codex", "gpt-6.2-sol", "quota spent")])):
            run = self.create(lambda *_: ("", {}))
        self.assertEqual(run["tasks"], [])
        self.assertIn("quota spent", run["notes"][-1])

    def test_an_empty_plan_moves_work_and_an_early_return_brings_it_back(self):
        run = self.create()
        spent = quota(devin={"blocked": "quota spent"})
        calls, _ = plan_run.launch_ready(run, context(quota=spent))
        self.assertTrue(calls)
        self.assertNotIn("devin", {call["plan"] for call in calls})
        run = self.create()
        nothing = quota(**{plan: {"blocked": "quota spent"} for plan in CONFIG["plans"]})
        calls, waits = plan_run.launch_ready(run, context(quota=nothing))
        self.assertEqual(calls, [])
        self.assertIn("next reset 2026-12-28", waits["T1"])
        self.assertEqual({c["plan"] for c in plan_run.launch_ready(run, context())[0]}, {"devin"})

    def test_two_pieces_on_one_file_never_run_together(self):
        run = self.create(split={"tasks": [piece(1, writes=["/r/a"], check="direct"), piece(2, writes=["/r/a"])]})
        self.assertEqual(self.names(plan_run.launch_ready(run, context())[0]), ["T1"])
        plan_run.finish(run, "T1", "pass", "", context())
        self.assertEqual(self.names(plan_run.launch_ready(run, context())[0]), ["T2"])

    def test_another_run_holding_a_file_blocks_only_that_piece(self):
        ctx = context()
        ctx.busy = {"other T4": {"writes": ["/repo/file1.py"], "tabs": []}}
        calls, waits = plan_run.launch_ready(self.create(), ctx)
        self.assertEqual(self.names(calls), ["T2"])
        self.assertIn("other T4", waits["T1"])

    def test_low_memory_and_full_slots_hold_launches(self):
        calls, waits = plan_run.launch_ready(self.create(), context(free=20.0))
        self.assertEqual(calls, [])
        self.assertIn("needs 25%", waits["T1"])
        ctx = context()
        ctx.live = Counter({plan: settings["slots"] for plan, settings in CONFIG["plans"].items()})
        calls, waits = plan_run.launch_ready(self.create(), ctx)
        self.assertEqual(calls, [])
        self.assertIn("no free slot", waits["T1"])

    def test_hard_work_is_reviewed_by_another_family_before_release(self):
        merge = piece(2, writes=[], after=[wait("T1", "review_before_merge")], gated=[{"action": "merge", "quote": "merge it when green"}])
        run = self.create(reply(piece(1, difficulty="hard", pick={**SEAT, "model": "claude-opus-5.6"}), merge), brief=BRIEF + '"merge it when green"')
        plan_run.launch_ready(run, context())
        plan_run.finish(run, "T1", "pass", "", context())
        calls, waits = plan_run.launch_ready(run, context())
        self.assertEqual(self.names(calls), ["T1 review"])
        self.assertNotIn("claude", calls[0]["model"])
        self.assertIn("T2", waits)
        plan_run.finish(run, "T1 review", "fail", "line 3 is wrong", context())
        again = plan_run.launch_ready(run, context())[0]
        self.assertIn("line 3 is wrong", again[0]["arguments"]["task"])
        plan_run.finish(run, "T1", "pass", "", context())
        plan_run.launch_ready(run, context())
        plan_run.finish(run, "T1 review", "pass", "", context())
        self.assertEqual(self.names(plan_run.launch_ready(run, context())[0]), ["T2"])

    def test_a_refusal_is_logged_and_retried_on_another_model(self):
        run = self.create()
        first = plan_run.launch_ready(run, context())[0][0]
        plan_run.finish(run, "T1", "refused", "403", context())
        second = plan_run.launch_ready(run, context())[0][0]
        self.assertNotEqual((first["plan"], first["model"]), (second["plan"], second["model"]))
        self.assertEqual(outcomes.read()[0]["result"], "refused")
        for _ in range(2):
            plan_run.finish(run, "T1", "fail", "still broken", context())
            plan_run.launch_ready(run, context())
        self.assertEqual(run["tasks"][0]["status"], "held")

    def test_a_bigger_piece_is_split_once_inside_its_own_files(self):
        run = self.create()
        plan_run.launch_ready(run, context())
        parts = reply(piece(1, writes=["/repo/file1.py"]), piece(2, writes=["/etc/hosts"]))
        plan_run.finish(run, "T1", "bigger", "two bugs", context(), parts)
        by_id = {t["id"]: t for t in run["tasks"]}
        self.assertEqual(set(by_id), {"T2", "T3", "T4", "T5"})
        self.assertEqual({e["id"] for e in by_id["T3"]["after"]}, {"T2", "T4", "T5"})
        self.assertIn("outside", by_id["T5"]["hold"])
        plan_run.launch_ready(run, context())
        plan_run.finish(run, "T4", "bigger", "more", context(), parts)
        self.assertEqual(by_id["T4"]["status"], "held")

    def test_short_jobs_and_sender_splits_never_call_the_planner(self):
        def never(*_):
            raise AssertionError("planner was called")

        self.assertEqual(self.create(never, brief="Rename foo to bar in the parser.")["source"], "single")
        run = self.create(never, split={"tasks": [piece(1), piece(2)]})
        self.assertEqual((run["source"], len(plan_run.waves(run)[0])), ("sender", 2))
        self.assertTrue(all(t["pick"] and t["reviewer"] for t in run["tasks"]))

    def test_a_split_that_saves_no_time_becomes_one_piece(self):
        chain = self.create(reply(piece(1), piece(2, after=[wait("T1")])))
        self.assertEqual(len(chain["tasks"]), 1)
        self.assertEqual(chain["tasks"][0]["writes"], ["/repo/file1.py", "/repo/file2.py"])
        self.assertEqual(len(self.create(reply(piece(1, minutes=2), piece(2, minutes=2)))["tasks"]), 2)

    def test_a_held_action_opens_only_with_words_that_allow_it(self):
        run = self.create(reply(piece(1, gated=[{"action": "delete", "quote": ""}]), piece(2)))
        self.assertEqual(self.names(plan_run.launch_ready(run, context())[0]), ["T2"])
        for quote in ("do not delete them", "looks fine"):
            with self.assertRaises(ValueError):
                plan_run.approve(run, "T1", "delete", quote)
        plan_run.approve(run, "T1", "delete", "yes, delete those two folders")
        call = plan_run.launch_ready(run, context())[0][0]
        self.assertIn("yes, delete those two folders", call["arguments"]["task"])

    def test_each_subscription_cli_is_called_without_tools(self):
        plan = json.dumps({"tasks": [full(piece(1))]})
        says = {
            "codex": f"cat > /dev/null; while [ \"$1\" != -o ]; do shift; done; echo '{plan}' > \"$2\"",
            "claude": "cat > /dev/null; echo '" + json.dumps({"result": plan, "usage": {"input_tokens": 9, "output_tokens": 2}}) + "'",
            "devin": f"cp \"$XDG_CONFIG_HOME/devin/config.json\" {self.root}/seen.json; echo '{plan}'",
        }
        for name, script in says.items():
            tool = self.root / "bin" / name
            tool.parent.mkdir(exist_ok=True)
            tool.write_text(f"#!/bin/sh\necho \"$@\" > {self.root}/{name}.args\n{script}\n")
            tool.chmod(0o755)
            config = {**CONFIG, "devin_planner_dir": str(self.root),
                      "planners": [seat for seat in CONFIG["planners"] if seat["plan"] == name]}
            ctx = context()
            ctx.config = config
            with self.subTest(name=name), patch.dict(os.environ, {"T3_ORCHESTRATOR_BIN_DIR": str(self.root / "bin")}):
                tasks, info = planner.plan(BRIEF, ctx, str(self.root))
                self.assertEqual((len(tasks), info["plan"], info["failures"]), (1, name, []))
        self.assertIn("exec", json.loads((self.root / "seen.json").read_text())["permissions"]["deny"])
        self.assertIn("read-only", (self.root / "codex.args").read_text())
        self.assertIn("--tools", (self.root / "claude.args").read_text())

    def test_repo_files_skips_text_that_only_looks_like_a_path(self):
        text = "Merge ~5/6 PRs, see ~nobody-here and /no/such/place/x.py"
        self.assertEqual(planner.repo_files(text, str(self.root)), "")

    def test_a_long_brief_is_refused_and_pause_stops_launches(self):
        with self.assertRaises(ValueError):
            self.create(brief="x " * 9000)
        run = self.create()
        (self.root / "disabled").touch()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(plan_cli.main(["next", run["id"]]), 2)
        self.assertIn("paused", errors.getvalue())


def tmp_dir():
    return tempfile.gettempdir()


if __name__ == "__main__":
    unittest.main()
