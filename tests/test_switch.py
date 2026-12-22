"""Versioned database files: the manifest names the file in use, so new data can arrive beside the old."""

import contextlib
import gzip
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import test_manager
from tests.test_integration import DEMO
from varshift import cli
from varshift.errors import DataError
from varshift.pipeline import manager as manager_module
from varshift.pipeline.demo import build_demo_store
from varshift.pipeline.fetch import Fetcher
from varshift.pipeline.manager import DataManager, sha256_of
from varshift.store import DB_DIR, MANIFEST, DataStore, db_path

VERSIONED = "clinvar.hg19.2026-11-08.sqlite"
DEMO_CLINVAR = test_manager.DEMO_SOURCES / "clinvar.hg19.vcf.gz"


def clinvar_rows(store: DataStore) -> int:
    return store._db("clinvar.hg19").execute("SELECT count(*) FROM clinvar").fetchone()[0]


class DbPath(unittest.TestCase):
    def test_the_file_the_manifest_names(self):
        self.assertEqual(db_path(Path("data"), "clinvar.hg19", {"file": VERSIONED}), Path("data") / DB_DIR / VERSIONED)

    def test_the_fixed_name_when_the_manifest_names_none(self):
        fixed = Path("data") / DB_DIR / "clinvar.hg19.sqlite"
        self.assertEqual(db_path(Path("data"), "clinvar.hg19", {"source": {}}), fixed)
        self.assertEqual(db_path(Path("data"), "clinvar.hg19", None), fixed)

    def test_only_a_database_file_name_in_the_db_folder(self):
        for named in ("../manifest.json", "../../x.sqlite", "sub/clinvar.sqlite", "sub\\clinvar.sqlite", "C:x.sqlite", ".hidden.sqlite", "clinvar.hg19.txt", ""):
            with self.subTest(named=named), self.assertRaises(DataError):
                db_path(Path("data"), "clinvar.hg19", {"file": named})


class NamedFiles(unittest.TestCase):
    """Each test works on its own copy of one demo data folder."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.built = Path(cls.folder.name) / "built"
        build_demo_store(DEMO, cls.built)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def setUp(self):
        self.data = Path(self.folder.name) / self.id().rsplit(".", 1)[-1]
        shutil.copytree(self.built, self.data)

    def rename(self, name: str, new_name: str, record: bool = True) -> Path:
        """Give a database a versioned name, and record it in the manifest with a checksum, as a build does."""
        old = self.data / DB_DIR / f"{name}.sqlite"
        new = old.with_name(new_name)
        old.rename(new)
        if record:
            manifest = json.loads((self.data / MANIFEST).read_text(encoding="utf-8"))
            manifest["files"][name]["file"] = new_name
            manifest["files"][name]["files"] = {new_name: {"size": new.stat().st_size, "sha256": sha256_of(new)}}
            (self.data / MANIFEST).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return new

    def open_store(self, **options) -> DataStore:
        store = DataStore(self.data, **options)
        self.addCleanup(store.close)
        return store

    def test_the_store_opens_the_file_the_manifest_names(self):
        self.rename("clinvar.hg19", VERSIONED)
        store = self.open_store()
        self.assertTrue(store.has("clinvar.hg19"))
        self.assertGreater(store.clinvar_count("hg19", "BRAF"), 0)

    def test_the_name_comes_from_the_manifest_not_the_folder(self):
        self.rename("clinvar.hg19", VERSIONED, record=False)
        self.assertFalse(self.open_store().has("clinvar.hg19"))

    def test_a_folder_from_before_keeps_its_fixed_names(self):
        store = self.open_store()
        self.assertTrue(store.has("clinvar.hg19"))
        self.assertGreater(store.clinvar_count("hg19", "BRAF"), 0)

    def test_an_override_still_wins(self):
        self.rename("clinvar.hg19", VERSIONED)
        store = self.open_store(overrides={"clinvar.hg19": self.data / "not-there.sqlite"})
        self.assertFalse(store.has("clinvar.hg19"))

    def test_the_paths_the_manager_checks_follow_the_manifest(self):
        self.rename("clinvar.hg19", VERSIONED)
        manager = DataManager(self.data)
        entry = manager.load_manifest()["files"]["clinvar.hg19"]
        self.assertEqual(manager._artifact_paths("clinvar.hg19", entry), [manager.data_dir / DB_DIR / VERSIONED])

    def test_verify_checks_the_named_file(self):
        self.rename("clinvar.hg19", VERSIONED)
        results = DataManager(self.data).verify()
        self.assertIn((VERSIONED, True, "ok"), results)
        self.assertNotIn("clinvar.hg19.sqlite", [name for name, _, _ in results])

    def test_doctor_finds_the_named_file(self):
        self.rename("clinvar.hg19", VERSIONED)
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            cli.main(["doctor", f"data={self.data}"])
        self.assertNotIn("missing", shown.getvalue())

    def test_coding_regions_read_the_named_transcripts(self):
        self.rename("transcripts.hg19", "transcripts.hg19.2026-11-08.sqlite")
        regions = DataManager(self.data)._regions("hg19", {}, 50)
        self.assertIsNotNone(regions)


class OnACopy(test_manager.WithServer):
    """Updates from the local test server, each test on its own copy of the installed data."""

    def setUp(self):
        self.copy = Path(self.folder.name).resolve() / f"copy-{self._testMethodName}"  # Windows may give a short name, RUNNER~1
        shutil.copytree(self.data, self.copy)
        fetcher = Fetcher(["127.0.0.1"], retry_delay=0.01, allow_http_hosts=("127.0.0.1",))
        self.manager = DataManager(self.copy, json.loads(json.dumps(self.catalog)), fetcher)

    def serve_clinvar(self, extra: int) -> None:
        """Serve a ClinVar release with `extra` more records than the demo's."""
        path = self.www / "clinvar.hg19.vcf.gz"
        self.addCleanup(shutil.copy, DEMO_CLINVAR, path)
        store = DataStore(self.data)
        try:
            genome = store.genome("hg19")
            records = []
            for number in range(extra):
                position = 140500000 + 10 * number
                ref = genome.fetch("chr7", position - 1, position)
                alt = "A" if ref != "A" else "C"
                records.append(f"7\t{position}\t{999999900 + number}\t{ref}\t{alt}\t.\t.\tALLELEID={number + 1};CLNSIG=Benign;GENEINFO=BRAF:673\n")
        finally:
            store.close()
        with gzip.open(DEMO_CLINVAR, "rt", encoding="utf-8") as handle:
            text = handle.read()
        with gzip.open(path, "wt", encoding="utf-8", newline="\n") as handle:
            handle.write(text + "".join(records))

    def update(self) -> None:
        items = {item.artifact: item for item in self.manager.update()}
        self.assertEqual(items["clinvar.hg19"].action, "updated", items["clinvar.hg19"].detail)

    def entry(self, name: str = "clinvar.hg19") -> dict:
        return self.manager.load_manifest()["files"][name]

    def rows(self) -> int:
        store = DataStore(self.copy)
        try:
            return clinvar_rows(store)
        finally:
            store.close()

    def clinvar_files(self) -> list[str]:
        return sorted(path.name for path in (self.copy / DB_DIR).glob("clinvar.hg19.*"))

    def cli(self, *words: str, answers=(), tty: bool = True) -> tuple[int, str, list[str]]:
        """Run varshift update; returns the exit code, what was printed, and each question asked."""
        shown, stdin, asked, replies = io.StringIO(), mock.Mock(), [], list(answers)
        stdin.isatty.return_value = tty

        def reply(prompt=""):
            asked.append(prompt)
            return replies.pop(0)

        # These test the question wherever the temporary folder is; refusing a Windows drive in WSL has its own test.
        with (
            mock.patch.object(cli, "is_windows_mount", return_value=False),
            mock.patch("varshift.pipeline.manager.DataManager", lambda folder: self.manager),
            mock.patch.object(cli.sys, "stdin", stdin),
            mock.patch("builtins.input", side_effect=reply),
            contextlib.redirect_stdout(shown),
        ):
            code = cli.main(["update", *words, f"data={self.copy}"])
        return code, shown.getvalue(), asked


class Switching(OnACopy):
    def test_setup_installs_databases_under_versioned_names(self):
        manifest = self.manager.load_manifest()
        clinvar = manifest["files"]["clinvar.hg19"]
        self.assertRegex(clinvar["file"], r"^clinvar\.hg19\.[A-Za-z0-9._-]+\.sqlite$")
        self.assertEqual(self.clinvar_files(), [clinvar["file"]])
        self.assertNotIn("history", clinvar)
        self.assertNotIn("file", manifest["files"]["liftover.hg19_hg38"], "the mapping is installed once and keeps its name")
        self.assertTrue((self.copy / DB_DIR / "liftover.hg19_hg38.sqlite").is_file())
        self.assertTrue((self.copy / "genome" / "hg19.fa").is_file())
        self.assertFalse((self.copy / "snapshots").exists())

    def test_new_data_arrives_beside_the_old(self):
        old, before = self.entry()["file"], self.rows()
        self.serve_clinvar(1)
        self.update()
        entry = self.entry()
        self.assertNotEqual(entry["file"], old)
        self.assertEqual([earlier["file"] for earlier in entry["history"]], [old])
        self.assertNotIn("history", entry["history"][0])
        self.assertEqual(self.clinvar_files(), sorted([old, entry["file"]]))
        self.assertEqual(self.rows(), before + 1)
        self.assertEqual([run["artifacts"] for run in self.manager.load_manifest()["updates"]], [["clinvar.hg19"]])
        self.assertTrue(all(ok for name, ok, _ in self.manager.verify() if name.startswith("clinvar.hg19")))

    def test_a_run_with_the_old_file_open_carries_on(self):
        """Moving an open file fails on Windows, so nothing in use is moved: the new file gets a new name."""
        before = self.rows()
        working, waiting = DataStore(self.copy), DataStore(self.copy)
        try:
            self.assertEqual(clinvar_rows(working), before)
            self.serve_clinvar(1)
            self.update()
            self.assertEqual(clinvar_rows(working), before, "a run keeps the version it started with")
            self.assertEqual(clinvar_rows(waiting), before, "even one that hadn't opened ClinVar yet")
            self.assertEqual(self.rows(), before + 1, "the next run gets the new one")
        finally:
            working.close()
            waiting.close()

    def test_rollback_points_back_and_moves_no_file(self):
        old, before = self.entry()["file"], self.rows()
        self.serve_clinvar(1)
        self.update()
        new = self.entry()["file"]
        kept = (self.copy / DB_DIR / old).stat()
        self.assertEqual(self.manager.rollback(), ["clinvar.hg19"])
        entry = self.entry()
        self.assertEqual(entry["file"], old)
        self.assertNotIn("history", entry)
        now = (self.copy / DB_DIR / old).stat()
        self.assertEqual((now.st_ino, now.st_mtime_ns, now.st_size), (kept.st_ino, kept.st_mtime_ns, kept.st_size))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.clinvar_files(), [old], f"{new} is cleared once nothing points to it")
        self.assertEqual(self.manager.load_manifest()["updates"], [])
        with self.assertRaises(DataError):
            self.manager.rollback()

    def test_each_rollback_goes_back_one_update(self):
        first, before = self.entry()["file"], self.rows()
        self.serve_clinvar(1)
        self.update()
        second = self.entry()["file"]
        self.serve_clinvar(2)
        self.update()
        self.assertEqual([earlier["file"] for earlier in self.entry()["history"]], [second, first])
        self.manager.rollback()
        self.assertEqual((self.entry()["file"], self.rows()), (second, before + 1))
        self.manager.rollback()
        self.assertEqual((self.entry()["file"], self.rows()), (first, before))

    def test_going_back_to_an_earlier_update_undoes_the_later_ones(self):
        first, before = self.entry()["file"], self.rows()
        self.serve_clinvar(1)
        self.update()
        self.serve_clinvar(2)
        self.update()
        runs = self.manager.load_manifest()["updates"]
        self.assertEqual(len({run["stamp"] for run in runs}), 2, "two updates in one second still get their own names")
        with self.assertRaises(DataError) as caught:
            self.manager.rollback("19990101T000000Z")
        self.assertIn(runs[0]["stamp"], str(caught.exception))
        self.assertEqual(self.manager.rollback(runs[0]["stamp"]), ["clinvar.hg19"])
        self.assertEqual((self.entry()["file"], self.rows()), (first, before))

    def test_two_earlier_versions_are_kept(self):
        first = self.entry()["file"]
        for extra in (1, 2, 3):
            self.serve_clinvar(extra)
            self.update()
        entry = self.entry()
        self.assertEqual(len(entry["history"]), 2)
        self.assertEqual(self.clinvar_files(), sorted([entry["file"], *(earlier["file"] for earlier in entry["history"])]))
        self.assertNotIn(first, self.clinvar_files())
        self.assertEqual(len(self.manager.load_manifest()["updates"]), 2)

    def test_a_file_that_cannot_be_deleted_waits_for_the_next_clean_up(self):
        first = self.entry()["file"]
        real_remove = os.remove

        def in_use(path, *args, **kwargs):
            if Path(path).name == first:
                raise PermissionError("the file is in use by another process")
            return real_remove(path, *args, **kwargs)

        with mock.patch("varshift.pipeline.manager.os.remove", side_effect=in_use):
            for extra in (1, 2, 3):
                self.serve_clinvar(extra)
                self.update()
        self.assertIn(first, self.clinvar_files())
        self.manager.update()
        self.assertNotIn(first, self.clinvar_files())

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to delete a file that is open")
    def test_on_windows_a_file_still_open_is_left_then_cleared(self):
        first, before = self.entry()["file"], self.rows()
        store = DataStore(self.copy)
        try:
            self.assertEqual(clinvar_rows(store), before)
            for extra in (1, 2, 3):
                self.serve_clinvar(extra)
                self.update()
            self.assertIn(first, self.clinvar_files())
            self.assertEqual(clinvar_rows(store), before)
        finally:
            store.close()
        self.manager.update()
        self.assertNotIn(first, self.clinvar_files())

    def test_the_clean_up_leaves_files_it_does_not_know(self):
        stranger = self.copy / DB_DIR / "my-notes.sqlite"
        stranger.write_bytes(b"not VarShift's")
        self.serve_clinvar(1)
        self.update()
        self.manager.rollback()
        self.assertTrue(stranger.is_file())

    def test_a_snapshot_from_before_still_rolls_back(self):
        """Earlier versions moved the old file into snapshots/ and named it by its fixed name."""
        current = self.entry()
        folder = self.copy / "snapshots" / "20261101T000000Z"
        folder.mkdir(parents=True)
        saved = folder / "clinvar.hg19.sqlite"
        shutil.copy(self.copy / DB_DIR / current["file"], saved)
        os.chmod(saved, 0o644)
        connection = sqlite3.connect(saved)
        connection.execute("DELETE FROM clinvar WHERE variation_id = (SELECT max(variation_id) FROM clinvar)")
        connection.commit()
        older_rows = connection.execute("SELECT count(*) FROM clinvar").fetchone()[0]
        connection.close()
        legacy = {key: value for key, value in current.items() if key not in ("file", "history")}
        legacy["files"] = {saved.name: {"size": saved.stat().st_size, "sha256": sha256_of(saved)}}
        (folder / "entries.json").write_text(json.dumps({"clinvar.hg19": legacy}), encoding="utf-8")

        self.assertEqual(self.manager.rollback(), ["clinvar.hg19"])
        self.assertNotIn("file", self.entry())
        self.assertEqual(self.rows(), older_rows)
        self.assertFalse(folder.exists())
        self.assertEqual(self.clinvar_files(), ["clinvar.hg19.sqlite"], "the newer file nothing points to is cleared")
        self.assertTrue(all(ok for name, ok, _ in self.manager.verify() if name.startswith("clinvar.hg19")))

    def test_a_rollback_that_cannot_save_changes_nothing(self):
        before = self.rows()
        self.serve_clinvar(1)
        self.update()
        new = self.entry()["file"]
        tries = []

        def in_use(source, target):
            tries.append(target)
            raise PermissionError("the file is in use by another process")

        with mock.patch("varshift.pipeline.manager.os.replace", side_effect=in_use), mock.patch("varshift.pipeline.manager.time.sleep"):
            with self.assertRaises(DataError):
                self.manager.rollback()
        self.assertEqual(len(tries), 5)
        self.assertEqual((self.entry()["file"], self.rows()), (new, before + 1))
        self.assertEqual(self.manager.rollback(), ["clinvar.hg19"], "the earlier version is still there to go back to")
        self.assertEqual(self.rows(), before)

    def test_the_manifest_is_saved_once_windows_lets_go_of_it(self):
        real_replace, tries = os.replace, []

        def busy_twice(source, target):
            tries.append(target)
            if len(tries) <= 2:
                raise PermissionError("the file is in use by another process")
            return real_replace(source, target)

        manifest = self.manager.load_manifest()
        manifest["note"] = "saved"
        with mock.patch("varshift.pipeline.manager.os.replace", side_effect=busy_twice):
            self.manager._save_manifest(manifest)
        self.assertEqual(len(tries), 3)
        self.assertEqual(self.manager.load_manifest()["note"], "saved")


class Prepared(OnACopy):
    """Updates that can change names are built ahead and switched in only when you approve them."""

    NAME = "transcripts.hg19"

    def serve_transcripts(self, release: str) -> None:
        """Serve a new RefSeq release: the same records, so the build still passes its checks."""
        path = self.www / "refseq.hg19.gff.gz"
        self.addCleanup(path.write_bytes, path.read_bytes())
        with gzip.open(test_manager.DEMO_SOURCES / "refseq.hg19.gff.gz", "rt", encoding="utf-8") as handle:
            text = handle.read()
        with gzip.open(path, "wt", encoding="utf-8", newline="\n") as handle:
            handle.write(text + f"# release {release}\n")

    def items(self, **options) -> dict:
        return {item.artifact: item for item in self.manager.update(**options)}

    def prepared(self) -> dict:
        return self.manager.load_manifest().get("prepared", {})

    def file_in_use(self, store: DataStore) -> str:
        return Path(store._db(self.NAME).execute("PRAGMA database_list").fetchone()[2]).name

    def prepare(self, release: str = "r1") -> str:
        self.serve_transcripts(release)
        item = self.items(prepare=True)[self.NAME]
        self.assertEqual(item.action, "prepared", item.detail)
        return self.prepared()[self.NAME]["file"]

    def test_a_prepared_build_changes_no_answer(self):
        current = self.entry(self.NAME)["file"]
        ready = self.prepare()
        self.assertNotEqual(ready, current)
        self.assertTrue((self.copy / DB_DIR / ready).is_file())
        self.assertEqual(self.entry(self.NAME)["file"], current)
        store = DataStore(self.copy)
        try:
            self.assertEqual(self.file_in_use(store), current)
        finally:
            store.close()
        self.assertEqual(self.manager.load_manifest().get("updates", []), [], "nothing was switched")

    def test_without_prepare_nothing_is_built(self):
        self.serve_transcripts("r1")
        self.assertEqual(self.items()[self.NAME].action, "needs_approval")
        self.assertEqual(self.prepared(), {})

    def test_a_check_reports_a_prepared_build(self):
        self.prepare()
        item = self.items(check_only=True)[self.NAME]
        self.assertEqual(item.action, "prepared")
        self.assertIn(f"varshift update approve={self.NAME}", item.detail)

    def test_approve_switches_without_building_or_asking(self):
        current, ready = self.entry(self.NAME)["file"], self.prepare()
        asked = []
        with mock.patch.object(self.manager, "_build", side_effect=AssertionError("built again")):
            item = self.items(approve=["transcripts"], confirm=lambda due: asked.append(due) or True)[self.NAME]
        self.assertEqual(item.action, "updated", item.detail)
        self.assertEqual(asked, [], "switching downloads nothing, so there is nothing to ask")
        entry = self.entry(self.NAME)
        self.assertEqual(entry["file"], ready)
        self.assertNotIn("prepared_at", entry)
        self.assertEqual([earlier["file"] for earlier in entry["history"]], [current])
        self.assertEqual(self.prepared(), {})
        self.assertEqual(self.manager.rollback(), [self.NAME])
        self.assertEqual(self.entry(self.NAME)["file"], current)

    def test_a_newer_release_is_prepared_again_not_switched(self):
        current, first = self.entry(self.NAME)["file"], self.prepare("r1")
        self.serve_transcripts("r2")
        item = self.items(approve=["transcripts"])[self.NAME]
        self.assertEqual(item.action, "prepared", item.detail)
        self.assertIn("newer release", item.detail)
        self.assertEqual(self.entry(self.NAME)["file"], current)
        second = self.prepared()[self.NAME]["file"]
        self.assertNotEqual(second, first)
        self.assertFalse((self.copy / DB_DIR / first).exists())

    def test_a_prepared_build_stays_through_other_updates(self):
        ready = self.prepare()
        self.serve_clinvar(1)
        items = self.items()
        self.assertEqual(items["clinvar.hg19"].action, "updated")
        self.assertEqual(items[self.NAME].action, "prepared")
        self.assertTrue((self.copy / DB_DIR / ready).is_file())
        self.manager.rollback()
        self.assertTrue((self.copy / DB_DIR / ready).is_file())

    def test_a_prepared_build_nobody_needs_is_dropped(self):
        ready = self.prepare()
        (self.www / "refseq.hg19.gff.gz").write_bytes((test_manager.DEMO_SOURCES / "refseq.hg19.gff.gz").read_bytes())
        self.assertEqual(self.items()[self.NAME].action, "none")
        self.assertEqual(self.prepared(), {})
        self.assertFalse((self.copy / DB_DIR / ready).exists())

    def test_update_check_shows_the_prepared_build(self):
        self.prepare()
        code, shown, asked = self.cli("check")
        self.assertEqual(code, 0, shown)
        line = next(text for text in shown.splitlines() if text.startswith(self.NAME + " "))
        self.assertIn("prepared", line)
        self.assertIn(f"varshift update approve={self.NAME}", line)
        self.assertRegex(shown, r"\n[1-9][0-9]* new, nothing changed\.")
        self.assertEqual(asked, [])

    def test_approving_at_a_terminal_switches_without_a_question(self):
        ready = self.prepare()
        code, shown, asked = self.cli("approve=transcripts")
        self.assertEqual(code, 0, shown)
        self.assertEqual(asked, [], "a switch downloads nothing, so there is nothing to ask")
        self.assertIn("the build prepared on", shown)
        self.assertEqual(self.entry(self.NAME)["file"], ready)

    def test_a_build_that_fails_its_checks_is_not_kept(self):
        self.serve_transcripts("r1")
        with mock.patch.object(self.manager, "_self_test_new", side_effect=manager_module.SetupError("self-test failed on BRAF V600E")):
            item = self.items(prepare=True)[self.NAME]
        self.assertEqual(item.action, "failed")
        self.assertEqual(self.prepared(), {})
        self.assertEqual(sorted(p.name for p in (self.copy / DB_DIR).glob(f"{self.NAME}.*")), [self.entry(self.NAME)["file"]])


class SizeAndTime(OnACopy):
    """Before a download, what it costs: the files a rebuild fetches, and how long the last build took."""

    SIZE = r"[0-9.,]+ [KMG]B"
    TIME = r"(about [0-9]+ (s|min)|under a minute)"

    def served_size(self, name: str) -> int:
        return (self.www / name).stat().st_size

    def test_the_check_names_every_file_a_rebuild_downloads(self):
        self.serve_clinvar(1)
        item = {item.artifact: item for item in self.manager.check_updates()}["clinvar.hg19"]
        self.assertEqual(item.changed, ["clinvar_hg19"])
        sizes = {"clinvar_hg19": self.served_size("clinvar.hg19.vcf.gz"), "clinvar_summary": self.served_size("variant_summary.txt.gz")}
        self.assertEqual(item.sizes, sizes, "the summary is downloaded again too, though it hasn't changed")
        self.assertEqual(item.build_seconds, self.entry()["build_seconds"])

    def test_nothing_new_costs_nothing(self):
        item = {item.artifact: item for item in self.manager.check_updates()}["clinvar.hg19"]
        self.assertEqual((item.sizes, item.build_seconds), ({}, None))

    def test_a_file_two_updates_share_is_counted_once(self):
        path = self.www / "variant_summary.txt.gz"
        self.addCleanup(path.write_bytes, path.read_bytes())
        with gzip.open(path, "ab") as handle:
            handle.write(b"")  # an empty extra gzip member: new bytes, so a new ETag, and the same text
        items = [item for item in self.manager.check_updates() if item.changed]
        self.assertEqual(sorted(item.artifact for item in items), ["clinvar.hg19", "clinvar.hg38"])
        expected = sum(self.served_size(name) for name in ("clinvar.hg19.vcf.gz", "clinvar.hg38.vcf.gz", "variant_summary.txt.gz"))
        self.assertEqual(manager_module.download_total(items), (expected, True))

    def test_the_build_time_leaves_out_the_download(self):
        """Download time depends on the connection, so the time given is for building only."""
        self.serve_clinvar(1)
        real_download, real_time, waited = self.manager.fetcher.download, manager_module.time.time, [0.0]

        def slow_download(*args, **kwargs):
            result = real_download(*args, **kwargs)
            waited[0] += 1000
            return result

        with (
            mock.patch.object(self.manager.fetcher, "download", side_effect=slow_download),
            mock.patch.object(manager_module.time, "time", side_effect=lambda: real_time() + waited[0]),
        ):
            self.update()
        self.assertEqual(waited[0], 2000, "the VCF and the summary")
        self.assertLess(self.entry()["build_seconds"], 1000)

    def test_a_declined_update_changes_nothing(self):
        self.serve_clinvar(1)
        before, offered = self.entry()["file"], []
        items = {item.artifact: item for item in self.manager.update(confirm=lambda due: offered.extend(due) or False)}
        self.assertEqual([item.artifact for item in offered], ["clinvar.hg19"])
        self.assertEqual(items["clinvar.hg19"].action, "available")
        self.assertIn("to apply: varshift update", items["clinvar.hg19"].detail)
        self.assertEqual(self.entry()["file"], before)
        self.assertEqual(self.clinvar_files(), [before])
        self.assertEqual(list((self.copy / "downloads").iterdir()), [], "nothing was downloaded")

    def test_sizes_read_as_people_say_them(self):
        for size, shown in ((900, "1 KB"), (512 * 1024, "512 KB"), (1010 * 1024, "1.0 MB"), (412 * 1024**2, "412 MB"), (int(1.4 * 1024**3), "1.4 GB")):
            with self.subTest(size=size):
                self.assertEqual(cli._size_text(size), shown)

    def test_nothing_is_asked_when_nothing_would_change(self):
        asked = []
        self.manager.update(confirm=lambda due: asked.append(due) or True)
        self.assertEqual(asked, [])

    def test_update_check_shows_size_and_time(self):
        self.serve_clinvar(1)
        code, shown, asked = self.cli("check")
        self.assertEqual((code, asked), (0, []))
        line = next(line for line in shown.splitlines() if line.startswith("clinvar.hg19 "))
        self.assertRegex(line, rf"new version +{self.SIZE}, {self.TIME} to build; to apply: varshift update$")

    def test_at_a_terminal_update_asks_first(self):
        self.serve_clinvar(1)
        before = self.entry()["file"]
        code, shown, asked = self.cli(answers=["n"])
        self.assertIn("To update: clinvar.hg19", shown)
        self.assertEqual(len(asked), 1)
        self.assertRegex(asked[0], rf"^Download {self.SIZE} and build for {self.TIME}\? \[Y/n\] $")
        self.assertIn("Nothing was changed.", shown)
        self.assertEqual(code, 1)
        self.assertEqual(self.entry()["file"], before)

        code, shown, asked = self.cli(answers=[""])
        self.assertEqual(code, 0, shown)
        self.assertNotEqual(self.entry()["file"], before, "Enter means yes")

    def test_yes_or_no_terminal_never_asks(self):
        for extra, words, tty in ((1, ("yes",), True), (2, (), False)):
            with self.subTest(words=words, tty=tty):
                self.serve_clinvar(extra)
                before = self.entry()["file"]
                code, shown, asked = self.cli(*words, tty=tty)
                self.assertEqual((code, asked), (0, []), shown)
                self.assertNotEqual(self.entry()["file"], before)


if __name__ == "__main__":
    unittest.main()
