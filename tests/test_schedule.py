"""The optional schedule: the exact commands for each system, run through a fake runner. Nothing is registered."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from unittest import mock

from varshift import cli, schedule
from varshift.config import load_settings, save_setting
from varshift.errors import InputError, SetupError
from varshift.store import MANIFEST

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
PACKAGE_ROOT = str(Path(schedule.__file__).resolve().parents[1])


class Runner:
    """Stands in for subprocess.run: records each command, and answers from a script."""

    def __init__(self, answers=None, crontab=None):
        self.commands = []
        self.answers = answers or {}
        self.crontab = crontab  # None: no crontab yet
        self.task_files = []

    def __call__(self, command, input_text=None):
        self.commands.append(command)
        if command[0] == "crontab" and command[1:] == ["-l"]:
            if self.crontab is None:
                return subprocess.CompletedProcess(command, 1, "", "no crontab for me\n")
            return subprocess.CompletedProcess(command, 0, self.crontab, "")
        if command[0] == "crontab" and command[1:] == ["-"]:
            self.crontab = input_text
            return subprocess.CompletedProcess(command, 0, "", "")
        if "/XML" in command:
            # The file exists only while schtasks reads it.
            path = Path(self.local_path(command[command.index("/XML") + 1]))
            self.task_files.append((path, path.read_bytes()))
        code, out, err = self.answers.get(command[1], (0, "", ""))
        return subprocess.CompletedProcess(command, code, out, err)

    local_path = staticmethod(lambda text: text)


class WithFolder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.data = self.root / "my data"
        self.data.mkdir()
        (self.data / MANIFEST).write_text(json.dumps({"files": {}}), encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Said outright: the temporary folder is on a Windows drive when the tests run in WSL.
        drive = mock.patch.object(schedule, "is_windows_mount", return_value=False)
        drive.start()
        self.addCleanup(drive.stop)


class Plans(unittest.TestCase):
    def test_windows(self):
        self.assertEqual(
            schedule.plan("windows", "weekly", task_file="C:\\data\\task.xml"),
            [["schtasks.exe", "/Create", "/TN", "VarShift data update", "/XML", "C:\\data\\task.xml", "/F"]],
        )
        self.assertEqual(schedule.plan("windows", "daily", task_file="t.xml")[0][:5], ["schtasks.exe", "/Create", "/TN", "VarShift data update", "/XML"])
        self.assertEqual(
            schedule.plan("windows", "off"),
            [["schtasks.exe", "/Query", "/TN", "VarShift data update"], ["schtasks.exe", "/Delete", "/TN", "VarShift data update", "/F"]],
        )

    def test_wsl_has_a_task_of_its_own(self):
        with mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}):
            self.assertEqual(schedule.task_name("wsl"), "VarShift data update (WSL Ubuntu)")
            self.assertEqual(schedule.plan("wsl", "off")[1], ["schtasks.exe", "/Delete", "/TN", "VarShift data update (WSL Ubuntu)", "/F"])

    def test_cron(self):
        for frequency in ("weekly", "daily", "off"):
            self.assertEqual(schedule.plan("cron", frequency), [["crontab", "-l"], ["crontab", "-"]])

    def test_only_two_programs_can_be_started(self):
        self.assertEqual(schedule.PROGRAMS, ("schtasks.exe", "crontab"))
        with mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}):
            for kind in ("windows", "wsl", "cron"):
                for frequency in ("weekly", "daily", "off"):
                    for command in schedule.plan(kind, frequency, task_file="t.xml"):
                        self.assertIn(command[0], schedule.PROGRAMS)
        with self.assertRaises(ValueError), mock.patch.object(schedule.subprocess, "run") as run:
            schedule.run_program(["sh", "-c", "true"])
        run.assert_not_called()


class WhatRuns(unittest.TestCase):
    def test_windows_runs_pythonw_beside_python_with_no_window(self):
        with tempfile.TemporaryDirectory() as folder:
            python = Path(folder) / "python.exe"
            python.write_bytes(b"")
            (Path(folder) / "pythonw.exe").write_bytes(b"")
            with mock.patch.object(schedule.sys, "executable", str(python)):
                program, arguments, start_in = schedule.updater_command("windows", Path("C:/Users/me/varshift data"))
            self.assertEqual(program, str(Path(folder) / "pythonw.exe"))
            (Path(folder) / "pythonw.exe").unlink()
            with mock.patch.object(schedule.sys, "executable", str(python)):
                self.assertEqual(schedule.updater_command("windows", Path("C:/d"))[0], str(python), "python.exe when there is no pythonw.exe")
        self.assertEqual(arguments, ["-m", "varshift", "update", "background", f"data={Path('C:/Users/me/varshift data')}"])
        self.assertEqual(start_in, PACKAGE_ROOT)

    def test_wsl_runs_this_python_in_this_distribution(self):
        with mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu 24.04"}), mock.patch.object(schedule.sys, "executable", "/usr/bin/python3"):
            program, arguments, start_in = schedule.updater_command("wsl", Path("/home/me/varshift-data"))
        self.assertEqual(program, "wsl.exe")
        self.assertEqual(
            arguments,
            ["-d", "Ubuntu 24.04", "--cd", PACKAGE_ROOT, "-e", "/usr/bin/python3", "-m", "varshift", "update", "background", f"data={Path('/home/me/varshift-data')}"],
        )
        self.assertIsNone(start_in)

    def test_the_task_xml(self):
        text = schedule.task_xml("weekly", "C:\\Python\\pythonw.exe", ["-m", "varshift", "update", "background", "data=C:\\my data"], "C:\\src", date(2026, 12, 6))
        self.assertTrue(text.startswith('<?xml version="1.0" encoding="UTF-16"?>'))
        task = ET.fromstring(text.split("?>", 1)[1])
        self.assertEqual(task.find("t:Settings/t:StartWhenAvailable", NS).text, "true")
        self.assertEqual(task.find("t:Settings/t:MultipleInstancesPolicy", NS).text, "IgnoreNew")
        self.assertEqual(task.find("t:Principals/t:Principal/t:RunLevel", NS).text, "LeastPrivilege")
        self.assertEqual(task.find("t:Principals/t:Principal/t:LogonType", NS).text, "InteractiveToken")
        trigger = task.find("t:Triggers/t:CalendarTrigger", NS)
        self.assertEqual(trigger.find("t:StartBoundary", NS).text, "2026-12-06T12:00:00")
        self.assertIsNotNone(trigger.find("t:ScheduleByWeek/t:DaysOfWeek/t:Monday", NS))
        self.assertEqual(trigger.find("t:ScheduleByWeek/t:WeeksInterval", NS).text, "1")
        action = task.find("t:Actions/t:Exec", NS)
        self.assertEqual(action.find("t:Command", NS).text, "C:\\Python\\pythonw.exe")
        self.assertEqual(action.find("t:Arguments", NS).text, '-m varshift update background "data=C:\\my data"')
        self.assertEqual(action.find("t:WorkingDirectory", NS).text, "C:\\src")
        daily = ET.fromstring(schedule.task_xml("daily", "wsl.exe", ["-e", "x"], None, date(2026, 12, 6)).split("?>", 1)[1])
        self.assertEqual(daily.find("t:Triggers/t:CalendarTrigger/t:ScheduleByDay/t:DaysInterval", NS).text, "1")
        self.assertIsNone(daily.find("t:Actions/t:Exec/t:WorkingDirectory", NS))

    def test_the_crontab_line_quotes_every_path(self):
        line = schedule.cron_line("weekly", "/opt/my python/bin/python3", ["-m", "varshift", "update", "background", "data=/home/me/var shift 100%"], "/home/me/Var Shift/src")
        self.assertEqual(
            line,
            "0 12 * * 1 cd '/home/me/Var Shift/src' && '/opt/my python/bin/python3' -m varshift update background 'data=/home/me/var shift 100\\%' "
            ">/dev/null 2>&1 # VarShift data update",
        )
        self.assertTrue(schedule.cron_line("daily", "/usr/bin/python3", ["-m", "varshift"], "/src").startswith("0 12 * * * cd /src && "))


class Registering(WithFolder):
    def test_cron_adds_one_line_and_keeps_the_rest(self):
        runner = Runner(crontab="MAILTO=me\n0 1 * * * backup\n0 12 * * 3 old varshift line # VarShift data update\n")
        words = schedule.register(self.data, "weekly", run=runner, kind="cron")
        lines = runner.crontab.splitlines()
        self.assertEqual(lines[:2], ["MAILTO=me", "0 1 * * * backup"])
        self.assertEqual(len(lines), 3, "the old VarShift line is replaced, not added to")
        self.assertTrue(lines[2].startswith("0 12 * * 1 cd "))
        self.assertIn(f"data={self.data.resolve()}", lines[2])
        self.assertIn("every Monday at 12:00", words)
        self.assertIn("missed", words)
        self.assertEqual(load_settings()["autoupdate"], {"frequency": "weekly", "data": str(self.data.resolve())})

    def test_cron_with_no_crontab_yet(self):
        runner = Runner()
        schedule.register(self.data, "daily", run=runner, kind="cron")
        self.assertEqual(runner.crontab.count("# VarShift data update"), 1)
        self.assertTrue(runner.crontab.endswith("\n"))

    def test_windows_writes_utf16_xml_and_removes_it(self):
        runner = Runner()
        words = schedule.register(self.data, "weekly", run=runner, kind="windows")
        self.assertEqual(runner.commands[0][:5], ["schtasks.exe", "/Create", "/TN", "VarShift data update", "/XML"])
        path, raw = runner.task_files[0]
        self.assertEqual(path.parent, self.data.resolve())
        self.assertTrue(raw.startswith(b"\xff\xfe"), "UTF-16 with its byte order mark, as schtasks requires")
        self.assertIn("StartWhenAvailable", raw.decode("utf-16"))
        self.assertFalse(path.exists())
        self.assertIn("Task Scheduler", words)
        self.assertIn("as soon as possible after a missed start", words)

    @unittest.skipIf(os.name == "nt", "a Linux path seen from Windows; runs in WSL")
    def test_wsl_hands_schtasks_a_windows_path(self):
        runner = Runner()
        # schtasks reads the file through the \\wsl$ share; here that is mapped back to the folder.
        runner.local_path = lambda text: text.replace("\\\\wsl$\\Ubuntu", "", 1).replace("\\", "/")
        with mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}):
            words = schedule.register(self.data, "weekly", run=runner, kind="wsl")
        task_file = runner.commands[0][5]
        self.assertTrue(task_file.startswith("\\\\wsl$\\Ubuntu\\"), task_file)
        self.assertNotIn("/", task_file)
        self.assertEqual(runner.commands[0][3], "VarShift data update (WSL Ubuntu)")
        self.assertIn("wsl.exe", runner.task_files[0][1].decode("utf-16"))
        self.assertIn("console window", words)

    def test_wsl_refuses_a_windows_drive(self):
        with mock.patch.object(schedule, "is_windows_mount", return_value=True):
            with self.assertRaises(InputError) as caught:
                schedule.check("wsl", Path("/mnt/i/varshift-data"))
        self.assertIn("from PowerShell", str(caught.exception))
        self.assertIn("varshift config autoupdate=weekly", str(caught.exception))

    def test_a_folder_with_no_data_is_refused(self):
        with self.assertRaises(InputError) as caught:
            schedule.check("cron", self.root / "empty")
        self.assertIn("varshift setup", str(caught.exception))

    def test_a_failure_is_reported(self):
        runner = Runner(answers={"/Create": (1, "", "ERROR: Access is denied.\n")})
        with self.assertRaises(SetupError) as caught:
            schedule.register(self.data, "weekly", run=runner, kind="windows")
        self.assertIn("Access is denied", str(caught.exception))
        self.assertNotIn("autoupdate", load_settings(), "nothing is saved when nothing was registered")
        self.assertEqual(list(self.data.glob("*.xml")), [])

    def test_a_missing_program_is_explained(self):
        def missing(command, input_text=None):
            raise FileNotFoundError(command[0])

        with self.assertRaises(SetupError) as caught:
            schedule.register(self.data, "weekly", run=missing, kind="cron")
        self.assertIn("crontab", str(caught.exception))


class Removing(WithFolder):
    def test_cron_removes_only_its_line(self):
        runner = Runner(crontab="0 1 * * * backup\n0 12 * * 1 cd /src && python3 -m varshift # VarShift data update\n")
        save_setting("autoupdate", {"frequency": "weekly", "data": "/d"})
        self.assertIn("Removed", schedule.remove(run=runner, kind="cron"))
        self.assertEqual(runner.crontab, "0 1 * * * backup\n")
        self.assertNotIn("autoupdate", load_settings())

    def test_windows_deletes_the_task_when_it_is_there(self):
        runner = Runner()
        self.assertIn("Removed", schedule.remove(run=runner, kind="windows"))
        self.assertEqual([command[1] for command in runner.commands], ["/Query", "/Delete"])

    def test_nothing_to_remove(self):
        runner = Runner(answers={"/Query": (1, "", "ERROR: The system cannot find the file specified.\n")})
        self.assertEqual(schedule.remove(run=runner, kind="windows"), "No VarShift schedule was registered.")
        self.assertEqual([command[1] for command in runner.commands], ["/Query"])
        self.assertEqual(schedule.remove(run=Runner(crontab="0 1 * * * backup\n"), kind="cron"), "No VarShift schedule was registered.")


class Describing(WithFolder):
    def test_nothing_saved_asks_nothing(self):
        runner = Runner()
        self.assertIsNone(schedule.describe(self.data, run=runner, kind="windows"))
        self.assertEqual(runner.commands, [])

    def test_a_registered_task(self):
        save_setting("autoupdate", {"frequency": "weekly", "data": str(self.data.resolve())})
        self.assertEqual(schedule.describe(self.data, run=Runner(), kind="windows"), "weekly, every Monday at 12:00, in Task Scheduler")

    def test_a_task_removed_by_hand(self):
        save_setting("autoupdate", {"frequency": "daily", "data": str(self.data.resolve())})
        runner = Runner(answers={"/Query": (1, "", "ERROR: not found\n")})
        text = schedule.describe(self.data, run=runner, kind="windows")
        self.assertIn("no longer", text)
        self.assertIn("varshift config autoupdate=daily", text)

    def test_cron_reads_its_line(self):
        save_setting("autoupdate", {"frequency": "weekly", "data": "/other/folder"})
        runner = Runner(crontab="0 12 * * * cd /src && python3 -m varshift # VarShift data update\n")
        self.assertEqual(schedule.describe(self.data, run=runner, kind="cron"), "daily, every day at 12:00, in your crontab, for /other/folder")

    def test_the_last_update_run_comes_from_the_reports(self):
        self.assertIsNone(schedule.last_update_run(self.data))
        reports = self.data / "reports"
        reports.mkdir()
        for name in ("update-20261201T090000Z.json", "update-20261205T101500Z.json", "setup-20261206T080000Z.json"):
            (reports / name).write_text("{}", encoding="utf-8")
        self.assertRegex(schedule.last_update_run(self.data), r"^2026-12-0[56] \d\d:\d\d$")


class FromTheCommands(WithFolder):
    def run_cli(self, *words):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(words))
        return code, out.getvalue(), err.getvalue()

    def test_config_autoupdate_weekly_registers(self):
        with mock.patch.object(schedule, "register", return_value="Registered it.") as register:
            code, out, err = self.run_cli("config", "autoupdate=weekly", f"data={self.data}")
        self.assertEqual(code, 0, err)
        register.assert_called_once_with(self.data.resolve(), "weekly")
        self.assertIn("Registered it.", out)

    def test_config_autoupdate_off_removes(self):
        with mock.patch.object(schedule, "remove", return_value="Removed it.") as remove:
            code, out, _ = self.run_cli("config", "autoupdate=off")
        self.assertEqual(code, 0)
        remove.assert_called_once_with()
        self.assertIn("Removed it.", out)

    def test_a_bad_value_changes_nothing(self):
        with mock.patch.object(schedule, "register") as register:
            code, _, err = self.run_cli("config", "autoupdate=hourly", "mode=tumour")
        self.assertEqual(code, 1)
        self.assertIn("autoupdate must be weekly, daily or off", err)
        register.assert_not_called()
        self.assertNotIn("mode", load_settings())

    def test_a_refusal_comes_before_any_setting_is_saved(self):
        with mock.patch.object(schedule, "register") as register:
            code, _, err = self.run_cli("config", "autoupdate=weekly", "mode=tumour", f"data={self.root / 'empty'}")
        self.assertEqual(code, 1)
        self.assertIn("varshift setup", err)
        register.assert_not_called()
        self.assertNotIn("mode", load_settings())

    def test_config_shows_the_schedule(self):
        save_setting("autoupdate", {"frequency": "daily", "data": "/d"})
        code, out, _ = self.run_cli("config")
        self.assertRegex(out, r"Schedule\s+daily")
        save_setting("autoupdate", None)
        self.assertRegex(self.run_cli("config")[1], r"Schedule\s+off")

    def test_status_shows_the_schedule_and_the_last_run(self):
        with mock.patch.object(schedule, "describe", return_value="weekly, every Monday at 12:00, in Task Scheduler"), mock.patch.object(schedule, "last_update_run", return_value="2026-12-06 11:12"):
            line = schedule.status_line(self.data)
        self.assertEqual(line, "Schedule      weekly, every Monday at 12:00, in Task Scheduler; last update run 2026-12-06 11:12")
        with mock.patch.object(schedule, "describe", return_value=None), mock.patch.object(schedule, "last_update_run", return_value=None):
            self.assertEqual(schedule.status_line(self.data), "Schedule      none; to add one: varshift config autoupdate=weekly")

    def test_status_prints_it(self):
        with mock.patch.object(schedule, "status_line", return_value="Schedule      none") as line, mock.patch.object(cli, "DataStore") as store:
            store.return_value.manifest = {"files": {}}
            code, out, _ = self.run_cli("status", f"data={self.data}")
        self.assertEqual(code, 0)
        self.assertIn("Schedule      none", out)
        line.assert_called_once_with(self.data.resolve())


if __name__ == "__main__":
    unittest.main()
