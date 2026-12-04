"""Versioned database files: the manifest names the file in use, so new data can arrive beside the old."""

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.test_integration import DEMO
from varshift import cli
from varshift.errors import DataError
from varshift.pipeline.demo import build_demo_store
from varshift.pipeline.manager import DataManager, _sha256
from varshift.store import DB_DIR, MANIFEST, DataStore, db_path

VERSIONED = "clinvar.hg19.2026-11-08.sqlite"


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
            manifest["files"][name]["files"] = {new_name: {"size": new.stat().st_size, "sha256": _sha256(new)}}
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


if __name__ == "__main__":
    unittest.main()
