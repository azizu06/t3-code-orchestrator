"""Tests for the repeating watcher schedule on launchd, systemd and cron."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import unittest
from unittest.mock import patch

from t3_orchestrator import first_mate, scheduler
from tests.first_mate_case import FirstMateCase, run_cli
from tests.launchd_guard import launchctl_mutations, write_launchctl_stub


class ScheduleTests(FirstMateCase):
    def test_schedule_launchd_systemd_cron_doctor_and_undo(self):
        code, out, err = run_cli(["schedule", "install", "--backend", "launchd", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["mode"], "dry-run")
        self.assertFalse((self.tmp / "Library/LaunchAgents" / f"{scheduler.LAUNCHD_LABEL}.plist").exists())
        self.assertNotEqual(scheduler.launchd_label(), scheduler.LAUNCHD_LABEL)

        res = scheduler.install_schedule(interval_secs=90, backend="launchd", apply=True, load=False)
        plist_path = Path(res["path"])
        self.assertTrue(plist_path.is_file())
        parsed = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(parsed["StartInterval"], 90)
        self.assertEqual(parsed["Label"], scheduler.launchd_label())
        st = scheduler.schedule_status(backend="launchd")
        self.assertTrue(st["installed"])
        self.assertEqual(st["interval_secs"], 90)

        with patch.object(scheduler, "detect_backend", return_value="launchd"), patch.object(
            scheduler.shutil, "which", return_value=None
        ):
            code, out, err = run_cli(["init", "--undo", "--json"])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["schedule_removed"]["removed"])
        self.assertFalse(plist_path.exists())

        sres = scheduler.install_schedule(interval_secs=60, backend="systemd", apply=True, load=False)
        self.assertTrue(Path(sres["path"]).is_file())
        self.assertTrue(Path(sres["service_path"]).is_file())
        srm = scheduler.remove_schedule(backend="systemd", unload=False)
        self.assertTrue(srm["removed"])
        self.assertFalse(Path(sres["path"]).exists())

        block = scheduler._build_cron_block(120, "/bin/first-mate", self.tmp / "w.log")
        combined = "0 9 * * * /usr/local/bin/other-job\n" + block
        stripped = scheduler._strip_cron_block(combined)
        self.assertIn("/usr/local/bin/other-job", stripped)
        self.assertNotIn("t3o-first-mate-watch", stripped)

        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg/first-mate.json").write_text(
            json.dumps({"version": 1, "opt_ins": {"watcher_enabled": True}}),
            encoding="utf-8",
        )
        code, out, err = run_cli(["doctor", "--offline", "--json"])
        checks = {c["name"]: c for c in json.loads(out)["checks"]}
        self.assertEqual(checks["schedule"]["status"], "warn")
        self.assertIn("first-mate schedule install --apply", checks["schedule"]["fix"])

    def test_auto_backend_finds_and_removes_a_cron_schedule_on_a_systemd_host(self):
        cron_store = {"text": "0 9 * * * /usr/bin/true\n"}

        def fake_cron_run(cmd, **kwargs):
            if cmd[:2] == ["crontab", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, cron_store["text"], "")
            if cmd[:2] == ["crontab", "-"]:
                cron_store["text"] = kwargs.get("input", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "")

        with patch("t3_orchestrator.scheduler.sys.platform", "linux"), patch(
            "t3_orchestrator.scheduler.shutil.which",
            side_effect=lambda x: f"/usr/bin/{x}" if x in ("systemctl", "crontab") else None,
        ), patch("t3_orchestrator.scheduler.subprocess.run", side_effect=fake_cron_run):
            scheduler.install_schedule(interval_secs=60, backend="cron", apply=True)
            st = scheduler.schedule_status("auto")
            self.assertTrue(st["installed"])
            self.assertEqual(st["backend"], "cron")
            self.assertIn("cron", st["installed_backends"])
            rem = scheduler.remove_schedule("auto")
            self.assertTrue(rem["removed"])
            self.assertIn("cron", rem["removed_backends"])
            self.assertIn("/usr/bin/true", cron_store["text"])

    def test_undo_keeps_the_off_switch_when_schedule_removal_fails(self):
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)
        off_file = self.tmp / "cfg/disabled"
        off_file.write_text("paused\n", encoding="utf-8")
        with patch("t3_orchestrator.scheduler.remove_schedule", side_effect=RuntimeError("still active")):
            with self.assertRaises(RuntimeError):
                first_mate.main(["init", "--undo"])
        self.assertTrue(off_file.exists())
        off_file.unlink()

    def test_unreadable_crontab_is_never_overwritten(self):
        def failing_crontab(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "crontab: permission denied")

        with patch("t3_orchestrator.scheduler.shutil.which", return_value="/usr/bin/crontab"), patch(
            "t3_orchestrator.scheduler.subprocess.run", side_effect=failing_crontab
        ):
            with self.assertRaises(RuntimeError):
                scheduler.install_schedule(interval_secs=60, backend="cron", apply=True)

    def test_remove_raises_while_launchd_still_has_the_service_loaded(self):
        plist = self.tmp / "Library/LaunchAgents" / f"{scheduler.launchd_label()}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text("<plist/>", encoding="utf-8")

        def launchctl_still_loaded(cmd, **kwargs):
            if cmd[:2] == ["launchctl", "print"]:
                return subprocess.CompletedProcess(cmd, 0, f"\tpath = {plist}\n\tstate = running\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", "bootout failed")

        with patch("t3_orchestrator.scheduler.shutil.which", return_value="/bin/launchctl"), patch(
            "t3_orchestrator.scheduler.subprocess.run", side_effect=launchctl_still_loaded
        ):
            with self.assertRaises(RuntimeError):
                scheduler.remove_schedule(backend="launchd")

    def test_remove_raises_when_the_crontab_cannot_be_read_back(self):
        calls = {"n": 0}

        def cron_fail_verify(cmd, **kwargs):
            if cmd[:2] == ["crontab", "-l"]:
                calls["n"] += 1
                if calls["n"] == 1:
                    return subprocess.CompletedProcess(cmd, 0, f"{scheduler.CRON_BEGIN}\n* * * * * true\n{scheduler.CRON_END}\n", "")
                return subprocess.CompletedProcess(cmd, 1, "", "crontab: read error")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("t3_orchestrator.scheduler.shutil.which", return_value="/usr/bin/crontab"), patch(
            "t3_orchestrator.scheduler.subprocess.run", side_effect=cron_fail_verify
        ):
            with self.assertRaises(RuntimeError):
                scheduler.remove_schedule(backend="cron")

    def test_launchd_service_of_another_or_unknown_home_is_never_changed(self):
        nested = self.tmp / "sandbox/Library/LaunchAgents" / f"{scheduler.launchd_label()}.plist"
        for detail in ("path = /other-home/Library/LaunchAgents/x.plist", f"path = {nested}", "state = running"):
            calls: list[str] = []

            def fake_launchctl(cmd, **kwargs):
                calls.append(cmd[1])
                return subprocess.CompletedProcess(cmd, 0, f"\t{detail}\n", "")

            with self.subTest(detail=detail), patch(
                "t3_orchestrator.scheduler.shutil.which", return_value="/bin/launchctl"
            ), patch("t3_orchestrator.scheduler.subprocess.run", side_effect=fake_launchctl):
                self.assertFalse(scheduler.schedule_status("launchd")["loaded"])
                self.assertFalse(scheduler.remove_schedule("launchd")["removed"])
                with self.assertRaisesRegex(RuntimeError, "belongs to another HOME"):
                    scheduler.install_schedule(backend="launchd", apply=True)
                self.assertEqual(set(calls), {"print"})

    def test_reinstall_replaces_the_loaded_service_of_this_home(self):
        calls: list[str] = []

        def fake_launchctl(cmd, **kwargs):
            calls.append(cmd[1])
            return subprocess.CompletedProcess(cmd, 0, f"\tpath = {scheduler._launchd_plist_path()}\n", "")

        with patch("t3_orchestrator.scheduler.shutil.which", return_value="/bin/launchctl"), patch(
            "t3_orchestrator.scheduler.subprocess.run", side_effect=fake_launchctl
        ):
            self.assertTrue(scheduler.install_schedule(backend="launchd", apply=True)["loaded"])
        self.assertEqual(calls, ["print", "bootout", "bootstrap"])

    def test_live_label_is_never_changed_from_a_temporary_home(self):
        """`launchctl print` reports a plist inside this HOME here, so only the label check can stop a bootout."""
        del os.environ["T3_ORCHESTRATOR_LAUNCHD_LABEL"]
        stub_dir = self.tmp / "launchctl-stub"
        plist = self.tmp / "Library/LaunchAgents" / f"{scheduler.LAUNCHD_LABEL}.plist"
        write_launchctl_stub(stub_dir, print_stdout=f"\tpath = {plist}")
        os.environ["PATH"] = f"{stub_dir}{os.pathsep}{os.environ['PATH']}"

        with patch("t3_orchestrator.scheduler.shutil.which", return_value=str(stub_dir / "launchctl")):
            for change in (
                lambda: scheduler.remove_schedule("launchd"),
                lambda: scheduler.install_schedule(backend="launchd", apply=True),
            ):
                with contextlib.suppress(RuntimeError):
                    change()
        self.assertEqual(launchctl_mutations(stub_dir), [])


if __name__ == "__main__":
    unittest.main()
