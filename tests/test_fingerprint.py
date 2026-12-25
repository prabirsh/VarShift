"""The content fingerprint: the same rows give the same fingerprint, whatever the file looks like."""

import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from tests import test_manager
from varshift.pipeline.fetch import Fetcher
from varshift.pipeline.fingerprint import fingerprint
from varshift.pipeline.manager import DataManager
from varshift.store import MANIFEST


class Step:
    """Stands in for a progress step, and remembers what it was told."""

    def __init__(self):
        self.total = None
        self.done = 0

    def advance(self, done, total=None):
        if total is not None:
            self.total = total
        self.done = done

    def add(self, count):
        self.done += count


class Rows(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.made = 0

    def db(self, schema: str, rows: dict[str, list[tuple]], after: str = "") -> Path:
        self.made += 1
        path = self.folder / f"db{self.made}.sqlite"
        con = sqlite3.connect(path)
        try:
            con.executescript(schema)
            for table, values in rows.items():
                if values:
                    con.executemany(f"INSERT INTO {table} VALUES({','.join('?' * len(values[0]))})", values)
            con.commit()
            if after:
                con.executescript(after)
                con.commit()
        finally:
            con.close()
        return path

    GENES = "CREATE TABLE genes(symbol TEXT PRIMARY KEY, score REAL, note TEXT);"
    NAMES = "CREATE TABLE names(id INT, name TEXT);"  # no key: ordered by every column
    ROWS = {
        "genes": [("BRAF", 0.9, "kinase"), ("KRAS", None, ""), ("TP53", 1.0, "tumour suppressor")],
        "names": [(2, "b"), (1, "a"), (1, "a"), (3, None)],
    }

    def test_the_same_rows_in_another_order_give_the_same_fingerprint(self):
        first = self.db(self.GENES + self.NAMES, self.ROWS)
        backwards = self.db(self.GENES + self.NAMES, {table: rows[::-1] for table, rows in self.ROWS.items()})
        self.assertRegex(fingerprint(first), r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(fingerprint(first), fingerprint(backwards))

    def test_tables_made_in_another_order_give_the_same_fingerprint(self):
        self.assertEqual(fingerprint(self.db(self.GENES + self.NAMES, self.ROWS)), fingerprint(self.db(self.NAMES + self.GENES, self.ROWS)))

    def test_one_changed_value_gives_a_different_one(self):
        changed = {**self.ROWS, "genes": [("BRAF", 0.9, "kinase"), ("KRAS", None, ""), ("TP53", 1.0, "tumour suppressor.")]}
        self.assertNotEqual(fingerprint(self.db(self.GENES + self.NAMES, self.ROWS)), fingerprint(self.db(self.GENES + self.NAMES, changed)))

    def test_a_repeated_row_counts(self):
        once = {**self.ROWS, "names": [(2, "b"), (1, "a"), (3, None)]}
        self.assertNotEqual(fingerprint(self.db(self.GENES + self.NAMES, self.ROWS)), fingerprint(self.db(self.GENES + self.NAMES, once)))

    def test_a_value_keeps_its_type(self):
        # A column with no type keeps what it is given, so 1, "1" and 1.0 are three different values.
        schema = "CREATE TABLE t(v);"
        found = {fingerprint(self.db(schema, {"t": [(value,)]})) for value in (1, "1", 1.0, None, "None", b"1", "")}
        self.assertEqual(len(found), 7)

    def test_a_renamed_column_or_table_gives_a_different_one(self):
        plain = fingerprint(self.db("CREATE TABLE t(a INT);", {"t": [(1,)]}))
        self.assertNotEqual(plain, fingerprint(self.db("CREATE TABLE t(b INT);", {"t": [(1,)]})))
        self.assertNotEqual(plain, fingerprint(self.db("CREATE TABLE u(a INT);", {"u": [(1,)]})))
        self.assertNotEqual(plain, fingerprint(self.db("CREATE TABLE t(a TEXT);", {"t": [(1,)]})))

    def test_names_holding_quotes_and_spaces_are_quoted(self):
        odd = self.db("""CREATE TABLE "we""ird; DROP TABLE t"("a b" INT PRIMARY KEY, "c""d" TEXT); CREATE TABLE t(v);""", {})
        con = sqlite3.connect(odd)
        try:
            con.execute('''INSERT INTO "we""ird; DROP TABLE t" VALUES(1, 'x')''')
            con.execute("INSERT INTO t VALUES(2)")
            con.commit()
        finally:
            con.close()
        step = Step()
        self.assertRegex(fingerprint(odd, step), r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(step.done, 2)
        con = sqlite3.connect(odd)
        try:
            self.assertEqual(con.execute("SELECT count(*) FROM t").fetchone()[0], 1)
        finally:
            con.close()

    def test_analyze_and_a_new_index_dont_change_it(self):
        plain = fingerprint(self.db(self.GENES + self.NAMES, self.ROWS))
        tuned = self.db(self.GENES + self.NAMES, self.ROWS, after="CREATE INDEX names_name ON names(name); ANALYZE;")
        con = sqlite3.connect(tuned)
        try:
            self.assertTrue(con.execute("SELECT count(*) FROM sqlite_stat1").fetchone()[0])
        finally:
            con.close()
        self.assertEqual(plain, fingerprint(tuned))

    def test_text_beyond_ascii_is_written_the_same_everywhere(self):
        # Escaped by code point, so a Python with a newer Unicode table writes it the same way.
        schema = "CREATE TABLE t(v TEXT);"
        accented = self.db(schema, {"t": [("Sj\u00f6gren syndrome",), ("\u0378 unassigned",), ("tab\there",)]})
        self.assertEqual(fingerprint(accented), fingerprint(self.db(schema, {"t": [("tab\there",), ("\u0378 unassigned",), ("Sj\u00f6gren syndrome",)]})))
        self.assertNotEqual(fingerprint(accented), fingerprint(self.db(schema, {"t": [("Sjogren syndrome",), ("\u0378 unassigned",), ("tab\there",)]})))

    def test_it_counts_rows_on_the_step_and_changes_nothing(self):
        path = self.db(self.GENES + self.NAMES, self.ROWS)
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        step = Step()
        fingerprint(path, step)
        self.assertEqual((step.total, step.done), (7, 7))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [path.name])


class RealSetups(test_manager.WithServer):
    """Two setups from the demo sources, in two folders, as two computers would build them."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        fetcher = Fetcher(["127.0.0.1"], retry_delay=0.01, allow_http_hosts=("127.0.0.1",))
        cls.other = Path(cls.folder.name) / "other"
        DataManager(cls.other, json.loads(json.dumps(cls.catalog)), fetcher).setup(["hg19", "hg38"])

    def files(self, folder: Path) -> dict:
        return json.loads((folder / MANIFEST).read_text(encoding="utf-8"))["files"]

    def test_each_database_gets_one_and_two_setups_agree(self):
        first, second = self.files(self.data), self.files(self.other)
        databases = [name for name, entry in first.items() if entry["kind"] not in ("genome", "liftover")]
        self.assertEqual(sorted(databases), ["civic", "clinvar.hg19", "clinvar.hg38", "genes", "proteins", "transcripts.hg19", "transcripts.hg38"])
        for name in databases:
            with self.subTest(name):
                self.assertRegex(first[name]["fingerprint"], r"^sha256:[0-9a-f]{64}$")
                self.assertEqual(first[name]["fingerprint"], second[name]["fingerprint"])
                self.assertEqual(first[name]["fingerprint"], fingerprint(self.data / "db" / first[name]["file"]))

    def test_genomes_and_chain_files_get_none(self):
        for name, entry in self.files(self.data).items():
            if entry["kind"] in ("genome", "liftover"):
                self.assertNotIn("fingerprint", entry, name)

    def test_on_the_demo_data_it_takes_under_a_second(self):
        entries = self.files(self.data)
        for name, entry in entries.items():
            if "file" in entry:
                took = []
                while len(took) < 3 and min(took, default=9) >= 1.0:
                    began = time.process_time()  # this program's own work: a busy computer only makes it wait longer
                    fingerprint(self.data / "db" / entry["file"])
                    took.append(time.process_time() - began)
                self.assertLess(min(took), 1.0, name)

    def test_a_database_installed_without_one_gets_it_at_the_next_update(self):
        copy = Path(self.folder.name) / "older"
        shutil.copytree(self.data, copy)
        path = copy / MANIFEST
        manifest = json.loads(path.read_text(encoding="utf-8"))
        taken = {name: entry.pop("fingerprint") for name, entry in manifest["files"].items() if "fingerprint" in entry}
        path.write_text(json.dumps(manifest), encoding="utf-8")
        if os.name != "nt":
            for database in (copy / "db").iterdir():
                database.chmod(0o644)  # copied read-only; the copy is cleaned up with the folder
        fetcher = Fetcher(["127.0.0.1"], retry_delay=0.01, allow_http_hosts=("127.0.0.1",))
        manager = DataManager(copy, json.loads(json.dumps(self.catalog)), fetcher)
        items = manager.update()
        self.assertTrue(all(item.action == "none" for item in items), [(i.artifact, i.action, i.detail) for i in items])
        self.assertEqual({name: self.files(copy)[name].get("fingerprint") for name in taken}, taken)

    def test_a_check_adds_none(self):
        copy = Path(self.folder.name) / "checked"
        shutil.copytree(self.data, copy)
        path = copy / MANIFEST
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for entry in manifest["files"].values():
            entry.pop("fingerprint", None)
        path.write_text(json.dumps(manifest), encoding="utf-8")
        fetcher = Fetcher(["127.0.0.1"], retry_delay=0.01, allow_http_hosts=("127.0.0.1",))
        DataManager(copy, json.loads(json.dumps(self.catalog)), fetcher).update(check_only=True)
        self.assertFalse(any("fingerprint" in entry for entry in self.files(copy).values()))


if __name__ == "__main__":
    unittest.main()
