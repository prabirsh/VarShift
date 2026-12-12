"""The background updater: started after a run, at low priority, and never in the way of your data."""

import contextlib
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests import test_manager, test_switch
from tests.helpers import ScriptedTerminal
from tests.test_integration import WithData
from varshift import cli, updates
from varshift.config import save_setting
from varshift.errors import SetupError
from varshift.pipeline import background, updatecheck
from varshift.session import Session
from varshift.store import MANIFEST, DataStore

Usage = namedtuple("Usage", "total used free")


def stamp(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class OwnSettings(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)


class Starting(OwnSettings):
    """update_in_background starts the updater only when something is due, and returns at once."""

    def setUp(self):
        super().setUp()
        self.data = self.root / "data"
        self.data.mkdir()
        self.manifest = {"files": {"clinvar.hg19": {}, "transcripts.hg19": {}}}
        self.write_manifest()
        self.waiting("clinvar.hg19")

    def write_manifest(self, **extra):
        (self.data / MANIFEST).write_text(json.dumps({**self.manifest, **extra}), encoding="utf-8")

    def waiting(self, *names, **flags):
        """Save what the last check found: these databases have a new release, with the check's flags."""
        items = [{"artifact": name, "title": name, "policy": "approval" if name.startswith("transcripts") else "auto", **flags} for name in names]
        (self.data / updates.STATUS_FILE).write_text(json.dumps({"checked_at": stamp(1), "items": items}), encoding="utf-8")

    def start(self):
        with mock.patch.object(updates.subprocess, "Popen") as started:
            result = updates.update_in_background(self.data)
        return result, started

    def test_the_command_it_starts(self):
        result, started = self.start()
        self.assertTrue(result)
        arguments, options = started.call_args.args[0], started.call_args.kwargs
        self.assertEqual(arguments, [sys.executable, "-m", "varshift", "update", "background", f"data={self.data}"])
        self.assertEqual(options["env"]["PYTHONPATH"], str(Path(updates.__file__).resolve().parents[1]))
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["stdout"], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(options["creationflags"], subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW)
        else:
            self.assertTrue(options["start_new_session"])

    def test_once_an_hour_at_most(self):
        self.assertTrue(self.start()[0])
        self.assertFalse(self.start()[0])
        marker = self.data / updates.UPDATE_STARTED_FILE
        past = marker.stat().st_mtime - 2 * 3600
        os.utime(marker, (past, past))
        self.assertTrue(self.start()[0])

    def test_only_when_updates_are_on(self):
        for setting in ("check", "off"):
            with self.subTest(setting=setting):
                save_setting("updates", setting)
                result, started = self.start()
                self.assertFalse(result)
                started.assert_not_called()
        save_setting("updates", "on")
        self.assertTrue(self.start()[0])

    def test_not_for_nothing_new(self):
        self.waiting()
        self.assertFalse(self.start()[0])

    def test_not_for_the_demo_data_or_no_data(self):
        self.write_manifest(demo=True)
        self.assertFalse(self.start()[0])
        (self.data / MANIFEST).unlink()
        self.assertFalse(self.start()[0])

    def test_not_for_a_build_already_prepared(self):
        self.waiting("transcripts.hg19", ready=True)
        self.assertFalse(self.start()[0])

    def test_not_for_a_release_you_rolled_back(self):
        self.waiting("clinvar.hg19", undone=True)
        self.assertFalse(self.start()[0])

    def test_not_within_a_day_of_a_failure(self):
        updates.record_events(self.data, [{"kind": "failed", "time": stamp(2), "artifact": "clinvar.hg19", "title": "ClinVar", "reason": "timed out"}])
        self.assertFalse(self.start()[0])
        updates.record_events(self.data, [])
        events = json.loads((self.data / updates.EVENTS_FILE).read_text(encoding="utf-8"))
        events["events"][0]["time"] = stamp(25)
        (self.data / updates.EVENTS_FILE).write_text(json.dumps(events), encoding="utf-8")
        self.assertTrue(self.start()[0])

    def test_a_failure_to_start_is_quiet(self):
        with mock.patch.object(updates.subprocess, "Popen", side_effect=OSError):
            self.assertFalse(updates.update_in_background(self.data))


class Settings(OwnSettings):
    def config(self, *words):
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
            code = cli.main(["config", *words])
        return code, shown.getvalue()

    def test_updates_on_check_or_off(self):
        code, shown = self.config("updates=check")
        self.assertEqual(code, 0, shown)
        self.assertRegex(shown, r"Updates\s+check")
        code, shown = self.config("updates=weekly")
        self.assertEqual(code, 1)
        self.assertIn("updates must be on, check or off", shown)


class Priority(unittest.TestCase):
    def test_windows_asks_for_background_mode_and_a_lower_class(self):
        kernel32 = mock.Mock()
        kernel32.GetCurrentProcess.return_value = -1
        kernel32.SetPriorityClass.return_value = 1
        with mock.patch.object(background, "_kernel32", return_value=kernel32):
            self.assertEqual(background.lower_priority(windows=True), "background")
        self.assertEqual(
            kernel32.SetPriorityClass.call_args_list,
            [mock.call(-1, background.PROCESS_MODE_BACKGROUND_BEGIN), mock.call(-1, background.BELOW_NORMAL_PRIORITY_CLASS)],
        )

    def test_windows_falls_back_to_below_normal(self):
        kernel32 = mock.Mock()
        kernel32.GetCurrentProcess.return_value = -1
        kernel32.SetPriorityClass.side_effect = [0, 1]
        with mock.patch.object(background, "_kernel32", return_value=kernel32):
            self.assertEqual(background.lower_priority(windows=True), "below normal")
        self.assertEqual(kernel32.SetPriorityClass.call_args.args, (-1, background.BELOW_NORMAL_PRIORITY_CLASS))

    def test_elsewhere_nice(self):
        with mock.patch.object(background.os, "nice", create=True) as nice:
            self.assertEqual(background.lower_priority(windows=False), "nice")
        nice.assert_called_once_with(19)
        with mock.patch.object(background.os, "nice", create=True, side_effect=OSError):
            self.assertEqual(background.lower_priority(windows=False), "unchanged")


class Running(test_switch.OnACopy):
    """run_background on a copy of the installed data, with sources from the local test server."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.copy / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handler.get_requests.clear()

    def run_it(self, windows_drive: bool = False) -> int:
        # Said outright, since the temporary folder is itself on a Windows drive when the tests run in WSL.
        with mock.patch.object(background, "lower_priority"), mock.patch.object(background, "is_windows_mount", return_value=windows_drive):
            return background.run_background(self.copy, self.manager)

    def events(self) -> list[dict]:
        return updates._read_events(self.copy)

    def clinvar_gets(self) -> int:
        return sum(path.endswith("clinvar.hg19.vcf.gz") for path in self.handler.get_requests)

    def serve_reclassified(self, count: int = 3) -> list[tuple[str, int, str, str]]:
        """Serve a ClinVar release in which `count` installed single-base VUS records became Pathogenic."""
        path = self.www / "clinvar.hg19.vcf.gz"
        self.addCleanup(shutil.copy, test_switch.DEMO_CLINVAR, path)
        store = DataStore(self.copy)
        changed, lines = [], []
        try:
            with gzip.open(test_switch.DEMO_CLINVAR, "rt", encoding="utf-8") as handle:
                for line in handle:
                    fields = line.split("\t")
                    if len(changed) < count and not line.startswith("#") and len(fields[3]) == len(fields[4]) == 1 and "CLNSIG=Uncertain_significance;" in line:
                        key = (f"chr{fields[0]}", int(fields[1]), fields[3], fields[4])
                        if self.classification(store, key) == "Uncertain_significance":
                            line = line.replace("CLNSIG=Uncertain_significance;", "CLNSIG=Pathogenic;")
                            changed.append(key)
                    lines.append(line)
        finally:
            store.close()
        self.assertEqual(len(changed), count)
        with gzip.open(path, "wt", encoding="utf-8", newline="\n") as handle:
            handle.writelines(lines)
        return changed

    @staticmethod
    def classification(store: DataStore, key: tuple) -> str | None:
        query = "SELECT classification FROM clinvar WHERE contig = ? AND pos = ? AND ref = ? AND alt = ?"
        row = store._db("clinvar.hg19").execute(query, key).fetchone()
        return row[0] if row else None

    def test_an_automatic_update_is_switched_in_and_told(self):
        before = self.entry()["file"]
        self.serve_clinvar(1)
        self.assertEqual(self.run_it(), 0)
        self.assertNotEqual(self.entry()["file"], before)
        self.assertEqual([event["kind"] for event in self.events()], ["switched"])
        lines = updates.notice_lines(self.copy, self.manager.load_manifest())
        self.assertTrue(lines[0].startswith("Updated in the background on "), lines)

    def test_end_to_end_while_an_annotation_has_the_old_file_open(self):
        changed = self.serve_reclassified()
        open_store = DataStore(self.copy)
        self.addCleanup(open_store.close)
        self.assertEqual(self.classification(open_store, changed[0]), "Uncertain_significance")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.classification(open_store, changed[0]), "Uncertain_significance", "a run already going finishes on the old file")
        new_store = DataStore(self.copy)
        self.addCleanup(new_store.close)
        self.assertEqual(self.classification(new_store, changed[0]), "Pathogenic")
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            cli.main(["changes", f"data={self.copy}"])
        self.assertIn(f"{len(changed)} VUS to Pathogenic or Likely pathogenic", shown.getvalue())
        self.assertIn(f"{len(changed)} variants reclassified", updates.notice_lines(self.copy, self.manager.load_manifest())[0])

    def test_an_approval_update_is_prepared_not_switched(self):
        current = self.entry("transcripts.hg19")["file"]
        test_switch.Prepared.serve_transcripts(self, "r1")
        self.run_it()
        self.assertEqual(self.entry("transcripts.hg19")["file"], current)
        self.assertIn("transcripts.hg19", self.manager.load_manifest()["prepared"])
        self.assertEqual([event["kind"] for event in self.events()], ["prepared"])

    def test_a_held_lock_means_a_quick_return(self):
        self.serve_clinvar(1)
        (self.copy / ".lock").write_text(str(os.getpid()), encoding="utf-8")
        self.addCleanup((self.copy / ".lock").unlink, missing_ok=True)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.handler.get_requests, [])
        self.assertEqual(self.events(), [])

    def test_a_windows_drive_seen_from_wsl_is_refused_once(self):
        self.serve_clinvar(1)
        self.assertEqual(self.run_it(windows_drive=True), 1)
        self.run_it(windows_drive=True)
        self.assertEqual(self.handler.get_requests, [])
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(
            updates.notice_lines(self.copy, self.manager.load_manifest())[0],
            "The background update of your databases failed: the data folder is on a Windows drive, where building from WSL is slow "
            "and can run out of memory. Update from PowerShell instead, which uses the same folder: varshift update",
        )

    def test_short_of_space_it_stops_and_says_so_once(self):
        before = self.entry()["file"]
        self.serve_clinvar(1)
        with mock.patch.object(background.shutil, "disk_usage", return_value=Usage(10**9, 10**9 - 1000, 1000)):
            self.run_it()
            self.run_it()
        self.assertEqual(self.clinvar_gets(), 0)
        self.assertEqual(self.entry()["file"], before)
        self.assertEqual(len(self.events()), 1)
        self.assertRegex(self.events()[0]["reason"], r"^not enough free space: it needs about [0-9.,]+ [KMG]B, and [0-9.,]+ [KMG]B is free$")
        self.run_it()
        self.assertNotEqual(self.entry()["file"], before, "with room again, the next start goes ahead")

    def test_a_failure_waits_a_day(self):
        self.serve_clinvar(1)
        with mock.patch.object(self.manager, "_self_test_new", side_effect=SetupError("self-test failed on BRAF V600E")):
            self.assertEqual(self.run_it(), 1)
        self.assertEqual([(e["kind"], e["reason"]) for e in self.events()], [("failed", "self-test failed on BRAF V600E")])
        with mock.patch.object(self.manager, "_build", side_effect=AssertionError("tried again within a day")):
            self.run_it()
        self.assertEqual(len(self.events()), 1)
        events = json.loads((self.copy / updates.EVENTS_FILE).read_text(encoding="utf-8"))
        events["events"][0]["time"] = stamp(25)
        (self.copy / updates.EVENTS_FILE).write_text(json.dumps(events), encoding="utf-8")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.events()[-1]["kind"], "switched")

    def test_stopped_before_the_switch_then_the_next_run_finishes(self):
        before = (self.copy / MANIFEST).read_bytes()
        self.serve_clinvar(1)
        with mock.patch.object(self.manager, "_self_test_new", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_it()
        self.assertEqual((self.copy / MANIFEST).read_bytes(), before, "the current data is untouched")
        self.assertFalse((self.copy / ".lock").exists())
        downloads = self.clinvar_gets()
        self.assertEqual(downloads, 1)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.clinvar_gets(), downloads, "the finished download is used again")
        self.assertEqual(self.events()[-1]["kind"], "switched")

    def test_a_release_you_rolled_back_is_not_applied_again_in_the_background(self):
        before = self.entry()["file"]
        self.serve_clinvar(1)
        self.run_it()
        self.manager.rollback()
        self.assertEqual(self.entry()["file"], before)
        self.run_it()
        self.assertEqual(self.entry()["file"], before)
        items = {item.artifact: item for item in self.manager.update(check_only=True)}
        self.assertEqual(items["clinvar.hg19"].action, "available", "varshift update check still lists it")
        self.manager.update()
        self.assertNotEqual(self.entry()["file"], before, "varshift update applies it again, as before")
        self.assertNotIn("rolled_back", self.manager.load_manifest())

    def test_after_a_rollback_the_check_starts_nothing_for_that_release(self):
        self.serve_clinvar(1)
        self.run_it()
        self.manager.rollback()
        with mock.patch.object(updatecheck, "load_catalog", return_value=self.manager.catalog), mock.patch.object(updatecheck, "Fetcher", lambda hosts, **options: self.manager.fetcher):
            self.assertEqual(updatecheck.run(self.copy), 0)
        clinvar = next(item for item in updates.read_status(self.copy)["items"] if item["artifact"] == "clinvar.hg19")
        self.assertTrue(clinvar["undone"])
        with mock.patch.object(updates.subprocess, "Popen") as started:
            self.assertFalse(updates.update_in_background(self.copy))
        started.assert_not_called()

    def test_what_the_run_found_is_saved_for_the_notice(self):
        test_switch.Prepared.serve_transcripts(self, "r1")
        self.serve_clinvar(1)
        self.run_it()
        waiting = {item["artifact"]: item for item in updates.read_status(self.copy)["items"]}
        self.assertNotIn("clinvar.hg19", waiting, "switched in, so nothing waits")
        self.assertTrue(waiting["transcripts.hg19"]["ready"])
        with mock.patch.object(updates.subprocess, "Popen") as started:
            self.assertFalse(updates.update_in_background(self.copy), "a prepared build needs you, not another run")
        started.assert_not_called()

    def test_a_newer_release_after_a_rollback_is_applied(self):
        before = self.entry()["file"]
        self.serve_clinvar(1)
        self.run_it()
        self.manager.rollback()
        self.serve_clinvar(2)
        self.run_it()
        self.assertNotEqual(self.entry()["file"], before)


class FromTheCommands(test_switch.OnACopy):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.copy / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_annotate_starts_it_after_the_run(self):
        # The daily check is stopped too: this copy isn't demo data, so it would start a real check process.
        with mock.patch.object(cli, "update_in_background") as start, \
                mock.patch.object(cli, "check_in_background", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["annotate", "BRAF V600E", "build=hg19", f"data={self.copy}"]), 0)
        start.assert_called_once_with(self.copy.resolve())

    def test_update_background_runs_the_updater(self):
        with mock.patch.object(background, "run_background", return_value=0) as run:
            self.assertEqual(cli.main(["update", "background", f"data={self.copy}"]), 0)
        run.assert_called_once_with(self.copy.resolve())


class GuidedStart(WithData):
    def test_new_data_from_the_background_is_mentioned_once(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        data = Path(folder.name) / "data"
        shutil.copytree(self.data, data)
        manifest_path = data / MANIFEST

        def switch_in_the_background():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"]["clinvar.hg19"]["source"]["version"] = "2026-11-08"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        class Terminal(ScriptedTerminal):
            def ask(self, prompt):
                if self.position == 1:
                    switch_in_the_background()
                return super().ask(prompt)

        term = Terminal(answers=["BRAF V600E", "KRAS G12D", "TP53 R175H", "", "n"])
        Session(lambda: DataStore(data), term, Path(folder.name), build="hg19").run()
        message = "New data was installed in the background; it will be used from your next session."
        self.assertEqual(term.output.count(message), 1)

    def test_a_save_that_switches_nothing_is_not_mentioned(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        data = Path(folder.name) / "data"
        shutil.copytree(self.data, data)
        manifest = json.loads((data / MANIFEST).read_text(encoding="utf-8"))
        manifest["updated"] = stamp(0)
        manifest["prepared"] = {"transcripts.hg19": {"file": "transcripts.hg19.2026-11-26.sqlite"}}
        (data / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
        term = ScriptedTerminal(answers=["BRAF V600E", "", "n"])
        Session(lambda: DataStore(data), term, Path(folder.name), build="hg19").run()
        self.assertNotIn("New data was installed", term.output)


if __name__ == "__main__":
    unittest.main()
