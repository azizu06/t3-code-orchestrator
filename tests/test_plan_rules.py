"""Rule checker: file ownership, waits, approvals, plan limits and model choice."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import time
import unittest

from t3_orchestrator import model_table, outcomes
from t3_orchestrator import plan_capacity as capacity
from t3_orchestrator import plan_rules as rules
from t3_orchestrator import plan_seats as seats

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = model_table.load_config()


def capabilities():
    return json.loads((FIXTURES / "capabilities.json").read_text())


def models():
    return model_table.build(CONFIG, [capabilities()], (FIXTURES / "devin-models.txt").read_text())["models"]


def quota(**changes):
    rows = {
        plan: {"percent": 80, "priority": 1.0, "resets_at": "2026-12-28T00:00:00Z", "blocked": None}
        for plan in CONFIG["plans"]
    }
    for plan, change in changes.items():
        rows[plan].update(change)
    return rows


def context(**changes):
    return capacity.Context(
        CONFIG, models(), changes.pop("quota", quota()), changes.pop("history", []), Counter(), {},
        changes.pop("free", 60.0), 48.0,
    )


def piece(number, **changes):
    task = {
        "id": f"T{number}", "title": f"Piece {number}", "task": "Fix the parser bug.", "kind": "bounded-impl",
        "difficulty": "medium", "writes": [f"/repo/file{number}.py"], "after": [], "verify": "run the tests",
    }
    return {**task, **changes}


def load(*tasks):
    return rules.load_plan({"tasks": list(tasks)}, split=True)


def wait(task_id, why="needs_result", detail="the parsed output"):
    return {"id": task_id, "why": why, "detail": detail}


class OrderTests(unittest.TestCase):
    def test_two_tasks_on_one_file_run_in_sequence(self):
        tasks = load(piece(1, writes=["/repo/a.py"]), piece(2, writes=["/repo/a.py"]), piece(3))
        notes = rules.check_order(tasks)
        self.assertEqual([e["id"] for e in tasks[1]["after"]], ["T1"])
        self.assertEqual(tasks[2]["after"], [])
        self.assertIn("/repo/a.py", notes[0])

    def test_a_folder_owns_the_files_inside_it(self):
        tasks = load(piece(1, writes=["/repo/src/**"]), piece(2, writes=["/repo/src/a.py"]), piece(3, writes=["/repo/srcs"]))
        rules.check_order(tasks)
        self.assertEqual([len(t["after"]) for t in tasks], [0, 1, 0])

    def test_one_browser_tab_has_one_driver(self):
        tasks = load(piece(1, writes=[], tabs=["Inbox"]), piece(2, writes=[], tabs=["inbox"]))
        rules.check_order(tasks)
        self.assertEqual(tasks[1]["after"][0]["why"], "same_tab")

    def test_false_file_wait_is_dropped_and_real_result_wait_stays(self):
        tasks = load(piece(1), piece(2, after=[wait("T1", "same_file")]), piece(3, after=[wait("T1")]))
        rules.check_order(tasks)
        self.assertEqual([len(t["after"]) for t in tasks], [0, 0, 1])

    def test_review_wait_is_kept_only_before_a_release(self):
        merge = [{"action": "merge", "quote": "merge it"}]
        tasks = load(piece(1), piece(2, after=[wait("T1", "review_before_merge")]),
                     piece(3, after=[wait("T1", "review_before_merge")], gated=merge))
        rules.check_order(tasks)
        self.assertEqual([len(t["after"]) for t in tasks], [0, 0, 1])

    def test_existing_order_through_another_task_adds_no_second_wait(self):
        tasks = load(piece(1, writes=["/r/a"]), piece(2, after=[wait("T1")]), piece(3, writes=["/r/a"], after=[wait("T2")]))
        rules.check_order(tasks)
        self.assertEqual([e["id"] for e in tasks[2]["after"]], ["T2"])

    def test_bad_plans_are_refused(self):
        for bad in (
            {"tasks": []},
            {"tasks": [piece(1), piece(1)]},
            {"tasks": [piece(1, after=[wait("T9")])]},
            {"tasks": [piece(1, kind="hacking")]},
            {"tasks": [piece(1, runtimeMode="full-access")]},
            {"tasks": "T1"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rules.load_plan(bad, split=True)
        with self.assertRaises(ValueError):
            rules.check_order(load(piece(1, after=[wait("T2")]), piece(2, after=[wait("T1")])))
        with self.assertRaises(ValueError):
            rules.load_plan({"tasks": [piece(1)]})


class AuthorityTests(unittest.TestCase):
    def held(self, brief, **changes):
        tasks = load(piece(1, **changes))
        rules.check_authority(tasks, brief)
        return tasks[0].get("hold")

    def test_a_quote_in_the_brief_is_the_only_approval(self):
        gate = [{"action": "send", "quote": "Go ahead and send all 10 DMs"}]
        self.assertIsNone(self.held('He wrote: "Go ahead and send all 10 DMs"', gated=gate))
        self.assertIn("send", self.held("Go ahead and send all 10 DMs", gated=gate))
        self.assertIn("send", self.held("Draft the DMs.", gated=gate))

    def test_a_refusal_or_another_action_is_not_approval(self):
        self.assertIn("merge", self.held('"do not merge this"', gated=[{"action": "merge", "quote": "do not merge this"}]))
        self.assertIn("delete", self.held('"send the files"', gated=[{"action": "delete", "quote": "send the files"}]))

    def test_an_undeclared_outside_action_is_caught(self):
        self.assertIn("merge", self.held("Fix it.", task="Fix the bug and merge the pull request."))
        self.assertIsNone(self.held("Fix it.", task="Fix the bug. Do not merge the pull request."))
        self.assertIsNone(self.held("Fix it.", task="Merge the two result lists and open a pull request."))


class ChoiceTests(unittest.TestCase):
    def assigned(self, ctx, **changes):
        tasks = load(piece(1, **changes))
        rules.check(tasks, "Fix it.", ctx)
        return tasks[0]

    def test_each_plan_runs_only_its_own_vendor_and_devin_runs_any(self):
        vendors = {}
        for row in models():
            vendors.setdefault(row["plan"], set()).add(row["vendor"])
        self.assertEqual((vendors["claude"], vendors["codex"], vendors["agy"]), ({"claude"}, {"gpt"}, {"gemini"}))
        self.assertGreater(len(vendors["devin"]), 3)

    def test_desktop_and_forms_never_run_on_devin(self):
        for kind in ("computer-use", "form-fill"):
            task = self.assigned(context(), kind=kind, pick={"plan": "devin", "model": "claude-opus-5.6", "effort": "high"})
            self.assertIn(task["pick"]["plan"], ("claude", "codex"))
        blocked = quota(claude={"blocked": "quota spent"}, codex={"blocked": "quota spent"})
        self.assertIn("no plan", self.assigned(context(quota=blocked), kind="form-fill")["hold"])

    def test_fable_runs_on_devin_while_devin_has_quota(self):
        pick = {"plan": "claude", "model": "claude-fable-5.2", "effort": "high"}
        self.assertNotEqual(self.assigned(context(), difficulty="top", pick=pick)["pick"]["plan"], "claude")
        only = quota(**{plan: {"blocked": "quota spent"} for plan in ("codex", "agy", "grok", "devin")})
        self.assertEqual(self.assigned(context(quota=only), difficulty="top", pick=pick)["pick"]["model"], "claude-fable-5.2")

    def test_a_valid_planner_pick_is_kept_and_effort_is_capped(self):
        task = self.assigned(context(), difficulty="top", pick={"plan": "devin", "model": "gpt-6-3-astra-medium", "effort": "max"})
        self.assertEqual((task["pick"]["model"], task["pick"]["effort"]), ("gpt-6.3-astra", "high"))

    def test_weak_old_and_costly_models_are_replaced(self):
        for difficulty, model in (("hard", "grok-4.7"), ("medium", "claude-opus-5.5"), ("easy", "claude-opus-5.6")):
            pick = {"plan": "devin", "model": model, "effort": "low"}
            self.assertNotEqual(self.assigned(context(), difficulty=difficulty, pick=pick)["pick"]["model"], model)

    def test_reviewer_is_another_family_and_fallback_is_another_seat(self):
        for difficulty in ("easy", "medium", "hard", "top"):
            task = self.assigned(context(), difficulty=difficulty)
            self.assertNotEqual(seats.family(task["pick"]["vendor"]), seats.family(task["reviewer"]["vendor"]))
            self.assertNotEqual(task["pick"]["plan"], task["fallback"]["plan"])
        self.assertEqual(seats.family("cognition"), seats.family("kimi"))

    def test_our_failures_demote_a_model(self):
        rows = [{"id": str(n), "plan": "devin", "model": "swe-2.1", "at": time.time(), "minutes": 1, "result": r}
                for n, r in enumerate(["refused", "refused", "pass"])]
        only = quota(**{plan: {"blocked": "quota spent"} for plan in ("codex", "agy", "grok", "claude")})
        self.assertEqual(self.assigned(context(quota=only))["pick"]["model"], "swe-2.1")
        self.assertNotEqual(self.assigned(context(quota=only, history=rows))["pick"]["model"], "swe-2.1")

    def test_a_plan_with_spare_quota_keeps_its_first_piece(self):
        pick = {"plan": "codex", "model": "gpt-6.2-sol", "effort": "medium"}
        spare = quota(devin={"priority": 9.0}, codex={"priority": 0.5})
        self.assertEqual(self.assigned(context(quota=spare), pick=pick)["pick"]["plan"], "codex")
        short = quota(devin={"priority": 9.0}, codex={"priority": -1.0})
        self.assertEqual(self.assigned(context(quota=short), pick=pick)["pick"]["plan"], "devin")

    def test_work_spreads_over_plans_by_unused_quota(self):
        tasks = load(*[piece(n) for n in range(1, 9)])
        rules.check(tasks, "Fix it.", context(quota=quota(devin={"priority": 3.0})))
        used = Counter(t["pick"]["plan"] for t in tasks)
        self.assertGreaterEqual(len(used), 3)
        self.assertEqual(used.most_common(1)[0][0], "devin")
        self.assertNotIn("claude", used)


class QuotaTests(unittest.TestCase):
    def read(self, percent=50, stale=False, runway=None, ended=()):
        row = {"scope": "all_models", "effectivePercentRemaining": percent, "limitingWindowIds": ["weekly"],
               "runway": runway or {"status": "through_reset"}, "selection": {"spendPriority": 2}}
        item = {"provider": "codex", "state": {"stale": stale}, "quotaSemantics": {"effectiveAvailability": [row]},
                "windows": [{"id": "weekly", "resetsAt": "2026-12-27T00:00:00Z"}]}
        return capacity.plan_quota(CONFIG, [item], set(ended))["codex"]

    def test_spent_stale_short_and_ended_plans_are_blocked(self):
        self.assertIsNone(self.read()["blocked"])
        self.assertEqual(self.read()["resets_at"], "2026-12-27T00:00:00Z")
        self.assertEqual(self.read(percent=0)["blocked"], "quota spent")
        self.assertIn("stale", self.read(stale=True)["blocked"])
        self.assertIn("runs out", self.read(runway={"status": "projected_exhaustion", "usableRunwaySeconds": 60})["blocked"])
        self.assertIn("ended", self.read(ended={"codex"})["blocked"])
        self.assertIn("stale", capacity.plan_quota(CONFIG, [])["codex"]["blocked"])

    def test_low_memory_stops_new_workers(self):
        self.assertEqual(capacity.room(context(free=24.0))[0], 0)
        self.assertGreater(capacity.room(context(free=60.0))[0], 5)


class TableTests(unittest.TestCase):
    def test_every_spelling_of_a_model_resolves_to_one_family(self):
        for spelling, wanted in {
            "gpt-6-3-astra-medium": "gpt-6.3-astra", "claude-opus-5-6": "claude-opus-5.6", "kimi-k3-1-pro-max": "kimi-k3.1-pro",
            "swe-2-1-high": "swe-2.1", "swe-2-high": "swe-2", "deepseek-v4-1-flash-1214-high": "deepseek-v4.1-flash-1214",
            "claude-fable-5-2-high-fast": "claude-fable-5.2", "gemini-4-neon": "gemini-4-neon",
        }.items():
            self.assertEqual(model_table.slug(spelling), wanted)

    def test_paid_speed_variants_never_enter_the_table(self):
        ids = [i for row in models() for i in [row["id"], *row["cli_ids"].values()]]
        self.assertFalse([i for i in ids if model_table.SPEED.search(i)])

    def test_a_model_without_a_cited_score_has_no_tier(self):
        self.assertTrue(all(row["tier"] is None for row in models() if not row["scores"]))
        self.assertTrue(any(not row["scores"] for row in models()))

    def test_refusals_quota_stops_and_failures_are_told_apart(self):
        self.assertEqual(outcomes.classify("failed", "API error (status 403 Forbidden)"), "refused")
        self.assertEqual(outcomes.classify("failed", "You have reached your Antigravity quota"), "quota")
        self.assertEqual(outcomes.classify("failed", "exited with code 1"), "fail")


if __name__ == "__main__":
    unittest.main()
