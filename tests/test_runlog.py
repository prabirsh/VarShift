"""A log file for every setup, update and add, the message that points to it, and doctor's Updates section."""

import contextlib
import io
import json
import logging
import os
import platform
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests import test_switch
from varshift import __version__, cli, updates
from varshift.annotate import Annotator
from varshift.errors import SetupError
from varshift.pipeline import background, runlog
from varshift.pipeline.fetch import NoSpace, Unreachable
from varshift.pipeline.lock import DataLock, LockHeld, system_name
from varshift.store import DataStore

log = logging.getLogger("varshift.data")


class Quiet(unittest.TestCase):
    """Logging on, as in a real run, but with nothing printed while the tests run."""

    def setUp(self):
        # The classes that serve test data turn logging off for their run; it goes back as it was.
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)
        self.screen = Collect()
        patcher = mock.patch.object(logging.root, "handlers", [self.screen])
        patcher.start()
        self.addCleanup(patcher.stop)


class Collect(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def text(self) -> str:
        return "\n".join(self.format(record) + (f"\n{record.exc_info}" if record.exc_info else "") for record in self.records)


def logs(folder: Path) -> list[Path]:
    return sorted((folder / "reports").glob("*.log"))


class TheLogFile(Quiet):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name) / "data"

    def test_it_says_what_ran_where_and_records_each_step(self):
        with runlog.run_log(self.data, "update") as path:
            log.info("checking 3 sources")
        self.assertEqual(path.parent, self.data / "reports")
        self.assertRegex(path.name, r"^update-\d{8}T\d{6}Z\.log$")
        text = path.read_text(encoding="utf-8")
        shown = str(self.data).replace(str(Path.home()), "~")
        for expected in (f"VarShift {__version__} update", f"Python {platform.python_version()}", f"System {platform.platform()}", f"Data folder {shown}", "Times are this computer's, UTC", "checking 3 sources"):
            self.assertIn(expected, text)
        self.assertNotIn(platform.node(), text, "no computer name: logs are sent with reports")

    def test_the_home_folder_is_written_as_a_tilde(self):
        # Tracebacks name files under it, such as Python's own, and it holds the user's name.
        with runlog.run_log(self.data, "update") as path:
            log.info("reading %s", Path.home() / "AppData" / "x.json")
        text = path.read_text(encoding="utf-8")
        self.assertIn(f"reading {Path('~') / 'AppData' / 'x.json'}", text)
        self.assertNotIn(str(Path.home()), text)

    def test_a_run_that_fails_keeps_the_traceback_in_the_file_and_off_the_screen(self):
        with self.assertRaises(SetupError) as caught, runlog.run_log(self.data, "add") as path:
            raise SetupError("http://127.0.0.1/x answered HTTP 503")
        self.assertEqual(caught.exception.log_path, path)
        text = path.read_text(encoding="utf-8")
        self.assertIn("Traceback (most recent call last)", text)
        self.assertIn("answered HTTP 503", text)
        self.assertNotIn("Traceback", self.screen.text())

    def test_trace_writes_to_the_open_log_only(self):
        with runlog.run_log(self.data, "setup") as path:
            try:
                raise KeyError("pfam")
            except KeyError as exc:
                runlog.trace("proteins failed", exc)
        self.assertIn("proteins failed", path.read_text(encoding="utf-8"))
        self.assertIn("KeyError: 'pfam'", path.read_text(encoding="utf-8"))
        self.assertEqual(self.screen.records, [])
        runlog.trace("no log is open", KeyError("x"))  # does nothing, and doesn't fail

    def test_two_runs_in_one_second_keep_two_logs(self):
        with runlog.run_log(self.data, "update") as first, runlog.run_log(self.data, "update") as second:
            pass
        self.assertNotEqual(first, second)
        self.assertEqual(len(logs(self.data)), 2)

    def test_the_21st_log_removes_the_oldest(self):
        reports = self.data / "reports"
        reports.mkdir(parents=True)
        now = time.time()
        for number in range(runlog.KEEP_LOGS):
            path = reports / f"update-202612{number + 1:02d}T090000Z.log"
            path.write_text("old\n", encoding="utf-8")
            os.utime(path, (now - 86400 * (30 - number),) * 2)
        with runlog.run_log(self.data, "update") as newest:
            pass
        kept = logs(self.data)
        self.assertEqual(len(kept), runlog.KEEP_LOGS)
        self.assertIn(newest, kept)
        self.assertNotIn(reports / "update-20261201T090000Z.log", kept)
        self.assertIn(reports / "update-20261202T090000Z.log", kept)

    def test_a_folder_that_cant_hold_a_log_doesnt_stop_the_run(self):
        self.data.mkdir(parents=True)
        (self.data / "reports").write_text("a file where the folder should be", encoding="utf-8")
        with runlog.run_log(self.data, "update") as path:
            log.info("still running")
        self.assertIsNone(path)


class TheMessage(unittest.TestCase):
    def _said(self, exc: BaseException) -> str:
        exc.log_path = Path("reports") / "update-20261218T090000Z.log"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cli._report(exc)
        return err.getvalue()

    def test_each_kind_of_failure_gets_its_next_step_and_ends_with_the_log(self):
        cases = {
            Unreachable("cannot reach https://ftp.ncbi.nlm.nih.gov/x"): "Check the internet connection",
            NoSpace("not enough disk space in /data"): "Free some space",
            SetupError("the reference was refused"): "please report it",
        }
        for exc, step in cases.items():
            with self.subTest(type(exc).__name__):
                said = self._said(exc)
                self.assertIn(step, said)
                self.assertTrue(said.rstrip().endswith(str(Path("reports") / "update-20261218T090000Z.log")), said)

    def test_a_held_lock_and_a_damaged_folder_keep_the_advice_they_give(self):
        for exc in (LockHeld("another setup or update is running in this data folder"), cli.DataError("manifest.json is damaged; rename it")):
            with self.subTest(type(exc).__name__):
                said = self._said(exc)
                self.assertNotIn("Check the internet", said)
                self.assertNotIn("please report it", said)
                self.assertTrue(said.rstrip().endswith("update-20261218T090000Z.log"))

    def test_a_command_with_no_log_says_nothing_more(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cli._report(cli.InputError("build must be hg19, hg38 or both"))
        self.assertEqual(err.getvalue(), "error: build must be hg19, hg38 or both\n")


class AFailedUpdate(Quiet, test_switch.OnACopy):
    """An update on a copy of the installed demo data, with the CIViC server gone."""

    def setUp(self):
        Quiet.setUp(self)
        test_switch.OnACopy.setUp(self)
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.copy / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gone = f"{self.base}/gone/civic_variants.tsv.gz"
        self.manager.catalog["sources"]["civic_variants"]["url"] = self.gone

    def cli(self, *words) -> tuple[int, str]:
        out = io.StringIO()
        with (
            mock.patch("varshift.pipeline.manager.DataManager", lambda data_dir: self.manager),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            # The temporary folder is on a Windows drive when the tests run in WSL; update is told it's fine.
            code = cli.main([*words, f"data={self.copy}", *(["windowsdrive"] if words[0] == "update" else [])])
        return code, out.getvalue()

    def background(self) -> int:
        with mock.patch.object(background, "lower_priority"), mock.patch.object(background, "is_windows_mount", return_value=False):
            return background.run_background(self.copy, self.manager)

    def test_the_log_names_the_source_its_answer_and_the_traceback_and_the_message_ends_with_it(self):
        code, said = self.cli("update", "yes")
        self.assertEqual(code, 1)
        [path] = logs(self.copy)
        self.assertRegex(path.name, r"^update-")
        self.assertTrue(said.rstrip().endswith(str(path)), said)
        text = path.read_text(encoding="utf-8")
        self.assertIn("CIViC variant summaries", text)
        self.assertIn(self.gone, text)
        self.assertIn("HTTP 404", text)
        self.assertIn("Traceback (most recent call last)", text)

    def test_an_update_check_changes_nothing_and_keeps_no_log(self):
        self.cli("update", "check")
        self.assertEqual(logs(self.copy), [])

    def test_the_background_updater_writes_its_log_too_and_its_event_names_it(self):
        self.assertEqual(self.background(), 1)
        [path] = logs(self.copy)
        self.assertRegex(path.name, r"^background-")
        self.assertIn("CIViC variant summaries", path.read_text(encoding="utf-8"))
        [failed] = [event for event in updates._read_events(self.copy) if event["kind"] == "failed"]
        self.assertEqual(failed["log"], str(path))

    def test_no_log_holds_a_variant(self):
        store = DataStore(self.copy)
        try:
            [record, *_] = Annotator(store).annotate_text("BRAF V600E", "hg19")
        finally:
            store.close()
        self.cli("update", "yes")
        self.background()
        text = "".join(path.read_text(encoding="utf-8") for path in logs(self.copy))
        for word in ("V600E", "1799T>A", "140453136", record["variant"]["hg19"]["key"]):
            self.assertNotIn(word, text)

    def test_doctor_shows_the_updates_section(self):
        self.background()
        updates.write_status(self.copy, [{"artifact": "clinvar.hg19", "title": "ClinVar", "policy": "auto"}])
        since = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        (self.copy / ".lock").write_text(json.dumps({"pid": os.getpid(), "system": system_name(), "since": since}), encoding="utf-8")
        [path] = logs(self.copy)
        code, said = self.cli("doctor")
        lines = said.splitlines()
        section = lines[lines.index("Updates") :]
        text = "\n".join(section)
        self.assertRegex(text, r"Last check\s+\d{4}-\d\d-\d\d \d\d:\d\d, 1 new version waiting")
        self.assertRegex(text, r"Last run\s+\d{4}-\d\d-\d\d \d\d:\d\d, .*1 failed")
        self.assertRegex(text, r"Last failure\s+\d{4}-\d\d-\d\d \d\d:\d\d, CIViC: ")
        self.assertIn(f"Log: {path}", text)
        self.assertRegex(text, r"Schedule\s+none")
        self.assertIn(f"Lock          held by process {os.getpid()} on {system_name()}, since {since}", text)

    def test_the_last_run_names_its_own_log_not_the_newest(self):
        self.cli("update", "yes")
        [update_log] = logs(self.copy)
        os.utime(update_log, (time.time() - 60,) * 2)
        # A background start that stops before updating keeps a newer log but writes no update report.
        with mock.patch.object(background, "lower_priority"), mock.patch.object(background, "is_windows_mount", return_value=True):
            self.assertEqual(background.run_background(self.copy, self.manager), 1)
        self.assertEqual(len(logs(self.copy)), 2)
        code, said = self.cli("doctor")
        [last_run] = [line for line in said.splitlines() if line.strip().startswith("Last run")]
        self.assertTrue(last_run.endswith(f"Log: {update_log}"), last_run)

    def test_doctor_with_no_updates_yet_says_so(self):
        code, said = self.cli("doctor")
        lines = said.splitlines()
        text = "\n".join(lines[lines.index("Updates") :])
        self.assertRegex(text, r"Last check\s+not run yet")
        self.assertRegex(text, r"Last run\s+none yet")
        self.assertRegex(text, r"Last failure\s+none in the last 30 days")
        self.assertRegex(text, r"Lock\s+free")


class Holder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.lock = Path(temporary.name) / ".lock"

    def test_no_lock_file_means_no_holder(self):
        self.assertIsNone(DataLock.holder(self.lock))

    def test_a_running_holder_is_named_and_one_that_ended_is_marked(self):
        with DataLock(self.lock):
            holder = DataLock.holder(self.lock)
            self.assertEqual((holder["pid"], holder["active"]), (os.getpid(), True))
        self.lock.write_text(json.dumps({"pid": 2**22 + 12345, "system": system_name(), "since": "2026-12-01 09:00 UTC"}), encoding="utf-8")
        self.assertFalse(DataLock.holder(self.lock)["active"])


if __name__ == "__main__":
    unittest.main()
