"""The second bug hunt: the update lock, shared output names, schedule paths, damaged state, and untrusted text."""

import io
import json
import multiprocessing
import os
import shutil
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

from tests.helpers import LocalServer
from tests.test_fetch import Handler
from tests.test_integration import WithData, isolate_settings
from tests.test_robustness import HEADER, run_cli
from varshift import schedule
from varshift.errors import InputError, SetupError
from varshift.output import ReportContext, TsvSink, _guard_cell
from varshift.pipeline.fetch import Fetcher
from varshift.pipeline.lock import DataLock, LockHeld
from varshift.pipeline.manager import REPORT_DIR
from varshift.store import MANIFEST
from varshift.term import Terminal

TITLE = "\x1b]0;PWNED\x07"  # an escape sequence that retitles a terminal
CLEAR = "\x1b[2J"  # one that clears the screen
RLO = "\u202e"  # makes the text after it read right to left


def _hold(path, start_at, results):
    """For the race: wait for the common start, then try the lock and hold it briefly."""
    while time.time() < start_at:
        pass
    try:
        with DataLock(Path(path)):
            began = time.time()
            time.sleep(0.25)
            results.put(("held", began, time.time()))
    except LockHeld:
        results.put(("refused", 0.0, 0.0))
    except Exception as exc:  # noqa: BLE001 - the test reports any other failure
        results.put((f"{type(exc).__name__}: {exc}", 0.0, 0.0))


class WithFolder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)


class TheLock(WithFolder):
    def setUp(self):
        super().setUp()
        self.path = self.root / ".lock"

    def test_a_live_holder_is_respected_and_the_message_says_how_to_clear_it(self):
        self.path.write_text(str(os.getpid()))
        with self.assertRaises(LockHeld) as caught:
            with DataLock(self.path):
                pass
        self.assertIn("delete", str(caught.exception))
        self.assertIn(str(self.path), str(caught.exception))

    def test_a_dead_holder_is_replaced(self):
        self.path.write_text("999999")
        with DataLock(self.path):
            self.assertIn(str(os.getpid()), self.path.read_text())
        self.assertFalse(self.path.exists())

    def test_a_lock_still_being_written_is_respected(self):
        self.path.write_text("")
        with self.assertRaises(LockHeld):
            with DataLock(self.path):
                pass

    def test_an_empty_lock_left_long_ago_is_replaced(self):
        self.path.write_text("")
        old = time.time() - 3600
        os.utime(self.path, (old, old))
        with DataLock(self.path):
            pass

    def test_a_process_number_used_again_after_the_holder_died_is_seen_through(self):
        # This process started after the lock was written, so it can't be the process that wrote it.
        self.path.write_text(str(os.getpid()))
        old = time.time() - 2 * 86400
        os.utime(self.path, (old, old))
        with DataLock(self.path):
            pass

    def test_a_lock_from_another_system_is_left_alone(self):
        self.path.write_text(json.dumps({"pid": 999999, "system": "another computer"}))
        with self.assertRaises(LockHeld) as caught:
            with DataLock(self.path):
                pass
        self.assertIn("another computer", str(caught.exception))

    def test_only_one_of_many_starting_together_holds_it(self):
        context = multiprocessing.get_context("spawn")
        for left_behind in ("", "999999"):
            with self.subTest(left_behind=left_behind or "no lock"):
                self.path.unlink(missing_ok=True)
                if left_behind:
                    self.path.write_text(left_behind)
                    old = time.time() - 3600
                    os.utime(self.path, (old, old))
                results = context.Queue()
                start_at = time.time() + 3
                workers = [context.Process(target=_hold, args=(str(self.path), start_at, results)) for _ in range(8)]
                for worker in workers:
                    worker.start()
                outcomes = [results.get(timeout=300) for _ in workers]  # a busy computer can take a minute to start them
                for worker in workers:
                    worker.join()
                self.assertEqual([kind for kind, *_ in outcomes if kind not in ("held", "refused")], [])
                held = [(began, ended) for kind, began, ended in outcomes if kind == "held"]
                self.assertGreaterEqual(len(held), 1)
                overlapping = max(sum(1 for b, e in held if b < end and e > begin) for begin, end in held)
                self.assertEqual(overlapping, 1, outcomes)


class SharedOutputName(WithFolder):
    def context(self):
        return ReportContext(input_name="x", installed=[], versions={})

    def test_two_runs_writing_the_same_file_at_once_are_told(self):
        first = TsvSink(self.root / "results.tsv", self.context())
        with self.assertRaises(InputError) as caught:
            TsvSink(self.root / "results.tsv", self.context())
        self.assertIn("another VarShift run", str(caught.exception))
        first.close()
        self.assertTrue((self.root / "results.tsv").is_file())

    def test_a_file_left_by_a_stopped_run_is_replaced(self):
        (self.root / "results.tsv.incomplete").write_text("half a run", encoding="utf-8")
        sink = TsvSink(self.root / "results.tsv", self.context())
        sink.close()
        written = (self.root / "results.tsv").read_text(encoding="utf-8")
        self.assertNotIn("half a run", written)
        self.assertFalse((self.root / "results.tsv.incomplete").exists())

    @unittest.skipIf(os.name == "nt", "making a symbolic link needs extra rights on Windows")
    def test_a_link_planted_under_the_working_name_is_not_followed(self):
        victim = self.root / "victim.txt"
        victim.write_text("keep me", encoding="utf-8")
        (self.root / "results.tsv.incomplete").symlink_to(victim)
        TsvSink(self.root / "results.tsv", self.context()).close()
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep me")


class SchedulePaths(WithFolder):
    def data(self, name):
        folder = self.root / name
        folder.mkdir()
        (folder / MANIFEST).write_text("{}", encoding="utf-8")
        return folder

    def test_a_line_break_in_the_folder_name_is_refused(self):
        for kind in ("cron", "windows"):
            with self.subTest(kind):
                with self.assertRaises(InputError) as caught:
                    schedule.check(kind, Path("/data/two\nlines"))
                self.assertIn("line break", str(caught.exception))

    def test_a_name_task_scheduler_would_expand_is_refused(self):
        with self.assertRaises(InputError) as caught:
            schedule.check("windows", Path("C:/data/%USERNAME%"))
        self.assertIn("%USERNAME%", str(caught.exception))

    def test_a_single_percent_sign_is_fine(self):
        schedule.check("windows", self.data("100%done"))
        schedule.check("cron", self.data("50%"))

    def test_the_arguments_survive_odd_folder_names(self):
        for name in ("with space", "it's", "a&b", "na\u00efve"):
            with self.subTest(name):
                program, arguments, start_in = schedule.updater_command("windows", Path(f"C:/Users/someone/{name}"))
                text = schedule.task_xml("weekly", program, arguments, start_in, date(2026, 12, 12))
                self.assertIn(name.replace("&", "&amp;").replace("'", "'"), text)


class DamagedKeys(WithData):
    def setUp(self):
        isolate_settings(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.copy = Path(folder.name) / "data"
        shutil.copytree(self.data, self.copy)

    def damage(self, change):
        path = self.copy / MANIFEST
        manifest = json.loads(path.read_text(encoding="utf-8"))
        change(manifest)
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def commands(self):
        for command in (["status"], ["doctor"], ["doctor", "verify"], ["rollback"], ["update", "check"]):
            code, out, err = run_cli(*command, f"data={self.copy}")
            yield command[0], code, out + err

    def test_damage_the_shape_check_now_catches(self):
        cases = {
            "builds holds a number": lambda m: m.__setitem__("builds", [5]),
            "an update has no name": lambda m: m.__setitem__("updates", [{"artifacts": []}]),
            "an update's databases are text": lambda m: m.__setitem__("updates", [{"stamp": "s", "artifacts": "clinvar.hg19"}]),
            "a file record is empty": lambda m: m["files"]["clinvar.hg19"].__setitem__("files", {"x.sqlite": None}),
        }
        for name, change in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.copy)
                shutil.copytree(self.data, self.copy)
                self.damage(change)
                for command, code, said in self.commands():
                    self.assertNotIn("Traceback", said, command)
                    self.assertIn("damaged", said, command)

    def test_a_database_this_version_doesnt_know_is_listed_not_fatal(self):
        # As in a folder last updated by a newer VarShift.
        self.damage(lambda m: m["files"].__setitem__("mystery.hg19", {"kind": "mystery", "file": "mystery.hg19.sqlite"}))
        code, out, err = run_cli("status", f"data={self.copy}")
        self.assertEqual(code, 0, err)
        self.assertIn("mystery.hg19", out)
        for command in (["doctor"], ["doctor", "verify"]):
            code, out, err = run_cli(*command, f"data={self.copy}")
            self.assertNotIn("Traceback", out + err)
            self.assertIn("mystery.hg19", out)

    def test_an_entry_with_no_version_is_shown(self):
        self.damage(lambda m: m["files"]["clinvar.hg19"].__setitem__("source", {}))
        code, out, err = run_cli("status", f"data={self.copy}")
        self.assertEqual(code, 0, err)
        self.assertIn("clinvar.hg19", out)

    def test_a_damaged_change_summary_is_passed_over(self):
        good = {
            "made_at": "2026-12-02T00:00:00Z", "name": "clinvar.hg19", "date": "2026-12-02", "old": {"version": "a"},
            "new": {"version": "b", "file": "clinvar.hg19.b.sqlite"},
        }
        broken = {
            "no-new": {k: v for k, v in good.items() if k != "new"},
            "new-text": {**good, "new": "b"},
            "clinvar-text": {**good, "clinvar": "lots"},
            "count-text": {**good, "clinvar": {"added": "one", "removed": 0, "reclassified": 0, "directions": [], "genes": []}},
            "tables-list": {**good, "tables": ["x"]},
            "a-list": [good],
        }
        reports = self.copy / REPORT_DIR
        reports.mkdir()
        (reports / "changes-2026-12-02-clinvar.hg19.json").write_text(json.dumps(good), encoding="utf-8")
        for number, summary in enumerate(broken.values()):
            (reports / f"changes-2026-12-01-clinvar.hg19-{number}.json").write_text(json.dumps(summary), encoding="utf-8")
        code, out, err = run_cli("changes", f"data={self.copy}")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Traceback", out + err)
        self.assertIn("clinvar.hg19, a to b", out)


class FormulaGuard(unittest.TestCase):
    def test_a_formula_hidden_behind_a_minus_sign_is_quoted(self):
        for text in ("-2+3+cmd|' /C calc'!A0", "-1+1", "-" * 2 + "1", "-A1"):
            with self.subTest(text):
                self.assertTrue(_guard_cell(text).startswith("'"))

    def test_plain_numbers_stay_numbers(self):
        for text in ("-5", "-0.53", "-1e-5", "1e5", "-", "-.5"):
            with self.subTest(text):
                self.assertEqual(_guard_cell(text), text)

    def test_control_characters_never_reach_the_file(self):
        cell = _guard_cell(f"a{TITLE}b{CLEAR}")
        self.assertNotIn("\x1b", cell)
        self.assertNotIn("\x07", cell)


class UntrustedText(WithData):
    def setUp(self):
        isolate_settings(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def assert_clean(self, text):
        for character in ("\x1b", "\x07", "\x9b", RLO):
            self.assertNotIn(character, text)

    def test_a_query_cant_send_escape_sequences_to_the_screen(self):
        for query in (f"BRAF {TITLE}V600E", f"BRA{CLEAR}F V600E", f"BRAF V600E{RLO}", f"BRAF \x9b2JV600E"):
            for command in (["annotate", query, "build=hg19"], ["explain", query]):
                with self.subTest(command=command[0], query=query):
                    code, out, err = run_cli(*command, f"data={self.data}")
                    self.assert_clean(out + err)

    def test_a_list_file_or_vcf_cant_either(self):
        listing = self.root / "list.txt"
        listing.write_text(f"BRAF V600E\nBRAF {TITLE}V600E\nKRAS G12D{CLEAR}\n", encoding="utf-8")
        vcf = self.root / "calls.vcf"
        vcf.write_text(HEADER + f"7\t140453136\trs{TITLE}1\tA\tT\t.\tPASS\tNOTE={CLEAR}\n7\t140453136\t.\tA\t{TITLE}T\t.\tPASS\t.\n", encoding="utf-8")
        for source in (listing, vcf):
            with self.subTest(source.name):
                code, out, err = run_cli("annotate", str(source), "build=hg19", "format=tsv", f"data={self.data}")
                self.assert_clean(out + err)

    def test_typed_answers_are_cleaned(self):
        term = Terminal(interactive=True, color=False, width=80, stdin=io.StringIO(f"BRAF{CLEAR} V600E\n"), stdout=io.StringIO())
        self.assert_clean(term.ask("> "))

    def test_the_report_forbids_anything_from_outside(self):
        out = self.root / "report.html"
        code, _, err = run_cli("annotate", "BRAF V600E", "build=hg19", f"out={out}", f"data={self.data}")
        self.assertEqual(code, 0, err)
        page = out.read_text(encoding="utf-8")
        self.assertIn('http-equiv="Content-Security-Policy"', page)
        self.assertIn("default-src 'none'", page)


class PermanentHttpErrors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import http.server
        import threading

        cls.server = LocalServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.requests_seen = []
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.fetcher = Fetcher(["127.0.0.1"], retry_delay=0.01, allow_http_hosts=("127.0.0.1",))

    def test_a_missing_file_fails_at_once_and_says_so(self):
        for call in (lambda: self.fetcher.download(f"{self.base}/missing", self.root / "m", 10**6), lambda: self.fetcher.head(f"{self.base}/missing")):
            Handler.requests_seen = []
            with self.assertRaises(SetupError) as caught:
                call()
            self.assertIn("404", str(caught.exception))
            self.assertLessEqual(len([seen for seen in Handler.requests_seen if seen[1] == "/missing"]), 2, Handler.requests_seen)


if __name__ == "__main__":
    unittest.main()
