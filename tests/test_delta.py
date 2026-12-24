"""A weekly delta: the changes that turn one release of ClinVar into the next, and nothing else.

Four demo ClinVar builds stand in for four weekly releases. Each week changes the demo's own source
files in known ways, so every delta can be held against a database built directly from that week.
"""

import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from varshift.pipeline import builders, delta
from varshift.pipeline.demo import build_demo_store, open_build_genome
from varshift.pipeline.fetch import NoSpace
from varshift.pipeline.fingerprint import fingerprint
from varshift.pipeline.manager import sha256_of
from varshift.store import DB_DIR, GENOME_DIR, DataStore

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "demo"
_spec = importlib.util.spec_from_file_location("build_delta", ROOT / "tools" / "build_delta.py")
build_delta = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_delta)

NAME = "clinvar.hg19"
V600E, V600G, V600L, V600M = "13961", "40389", "44816", "44815"
NEW_ONE, NEW_TWO = "99000001", "99000002"


class Release:
    """One week's ClinVar files, held as rows, starting from chromosome 7 of the demo's."""

    def __init__(self):
        lines = gzip.open(DEMO / "sources" / "clinvar.hg19.vcf.gz", "rt", encoding="utf-8").read().splitlines()
        self.header = [line for line in lines if line.startswith("#")]
        self.variants = {line.split("\t")[2]: line.split("\t") for line in lines if line.startswith("7\t")}
        lines = gzip.open(DEMO / "sources" / "variant_summary.txt.gz", "rt", encoding="utf-8").read().splitlines()
        self.columns = lines[0].split("\t")
        self.names = [line.split("\t") for line in lines[1:]]

    def set_info(self, variation, key, value):
        row = self.variants[variation]
        row[7] = ";".join(f"{key}={value}" if item.startswith(f"{key}=") else item for item in row[7].split(";"))

    def name_rows(self, variation):
        at = self.columns.index("VariationID")
        return [row for row in self.names if row[at] == variation]

    def rename(self, variation, old, new):
        at = self.columns.index("Name")
        for row in self.name_rows(variation):
            assert old in row[at]
            row[at] = row[at].replace(old, new)

    def drop_names(self, variation):
        gone = self.name_rows(variation)
        self.names = [row for row in self.names if row not in gone]
        return gone

    def add_variant(self, variation):
        """A new record: a base change ClinVar doesn't have yet, at a position where it has others."""
        taken = {(row[0], row[1], row[3], row[4]) for row in self.variants.values()}
        for row in self.variants.values():
            for alt in "ACGT":
                if len(row[3]) == len(row[4]) == 1 and alt != row[3] and (row[0], row[1], row[3], alt) not in taken:
                    self.variants[variation] = [*row[:2], variation, row[3], alt, *row[5:]]
                    return

    def add_name(self, variation, name):
        at = self.columns.index("VariationID"), self.columns.index("Name")
        for row in self.name_rows(V600E):
            row = list(row)
            row[at[0]], row[at[1]] = variation, name
            self.names.append(row)

    def build(self, folder, genome):
        folder.mkdir()
        vcf, summary = folder / "clinvar.vcf.gz", folder / "summary.txt.gz"
        with gzip.open(vcf, "wt", encoding="utf-8", newline="\n", compresslevel=1) as out:
            out.write("\n".join(self.header + ["\t".join(row) for row in self.variants.values()]) + "\n")
        with gzip.open(summary, "wt", encoding="utf-8", newline="\n", compresslevel=1) as out:
            out.write("\n".join("\t".join(row) for row in [self.columns, *self.names]) + "\n")
        db = folder / "clinvar.hg19.sqlite"
        builders.build_clinvar(vcf, summary, db, "hg19", genome)
        return db


def first_week(release):
    release.set_info(V600E, "CLNSIG", "Pathogenic")
    release.kept = release.variants.pop(V600G), release.drop_names(V600G)
    release.add_variant(NEW_ONE)
    release.rename(V600L, "NM_004333.6", "NM_004333.7")


def second_week(release):
    release.set_info(V600E, "CLNDN", "Melanoma|Carcinoma_of_colon")
    release.add_name(NEW_ONE, "NM_004333.6(BRAF):c.1797A>G (p.Thr599=)")
    release.add_variant(NEW_TWO)
    release.drop_names(V600M)


def third_week(release):
    variant, names = release.kept
    release.variants[V600G] = variant
    release.names += names
    release.set_info(V600E, "CLNSIG", "Conflicting_classifications_of_pathogenicity")


def quietly(call, *args, **options):
    """Call one of the tool's functions, and return its answer with what was printed."""
    said, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(errors):
        answer = call(*args, **options)
    return answer, said.getvalue(), errors.getvalue()


_shared: tempfile.TemporaryDirectory
WEEKS: list[Path] = []
DELTAS: list[dict] = []
FILES: list[Path] = []


def setUpModule():
    """The four releases, and the three deltas between them, which every test here only reads."""
    global _shared
    _shared = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(_shared.cleanup)
    unittest.addModuleCleanup(lambda: [made.clear() for made in (WEEKS, DELTAS, FILES)])
    root = Path(_shared.name)
    build_demo_store(DEMO, root / "data")
    genome = open_build_genome(root / "data" / GENOME_DIR, "hg19")
    try:
        release = Release()
        WEEKS.append(release.build(root / "week0", genome))
        for number, change in enumerate((first_week, second_week, third_week), start=1):
            change(release)
            WEEKS.append(release.build(root / f"week{number}", genome))
    finally:
        genome.close()
    for number in range(3):
        packed = root / f"clinvar.hg19.week{number + 1}.sqlite.gz"
        facts, _, _ = quietly(build_delta.build_delta, WEEKS[number], WEEKS[number + 1], packed, NAME)
        DELTAS.append(facts)
        FILES.append(unpack(packed, root))


def unpack(packed, folder):
    target = folder / packed.name.removesuffix(".gz")
    target.write_bytes(gzip.decompress(packed.read_bytes()))
    return target


def rows(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def change(db, *statements):
    con = sqlite3.connect(db)
    try:
        for statement in statements:
            con.execute(*statement) if isinstance(statement, tuple) else con.execute(statement)
        con.commit()
    finally:
        con.close()


class Weekly(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=_shared.name))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.out = self.folder / "clinvar.hg19.new.sqlite"

    def copy(self, path, name="copy.sqlite"):
        return Path(shutil.copy(path, self.folder / name))

    def refused(self, current, deltas, expected, kind=delta.DeltaMismatch, writes=False):
        """Why a delta was refused, having left no copy and the database in use as it was."""
        before = sha256_of(current), current.stat().st_mtime_ns
        wrote = mock.Mock(side_effect=delta._copy)
        with mock.patch.object(delta, "_copy", wrote), self.assertRaises(kind) as caught:
            delta.apply_deltas(current, deltas, self.out, expected)
        self.assertEqual(wrote.called, writes, "refused before anything is written" if not writes else "tried, then given up")
        self.assertEqual([path for path in self.folder.iterdir() if path.name.startswith(self.out.name)], [], "no copy is left")
        self.assertEqual((sha256_of(current), current.stat().st_mtime_ns), before)
        return str(caught.exception)


class Applying(Weekly):
    def test_one_delta_gives_the_release_built_directly(self):
        before = sha256_of(WEEKS[0])
        for week in range(3):
            with self.subTest(week=week + 1):
                delta.apply_deltas(WEEKS[week], [FILES[week]], self.out, DELTAS[week]["to"])
                self.assertEqual(fingerprint(self.out), fingerprint(WEEKS[week + 1]))
                for table in ("clinvar", "clinvar_names"):
                    self.assertEqual(sorted(rows(self.out, f"SELECT * FROM {table}"), key=repr), sorted(rows(WEEKS[week + 1], f"SELECT * FROM {table}"), key=repr))
                self.out.unlink()
        self.assertEqual(sha256_of(WEEKS[0]), before, "the database in use is only read")

    def test_the_weeks_differ_as_intended(self):
        """So the test above can't pass on releases that are all alike."""
        found = [{row[0]: row[1] for row in rows(db, "SELECT variation_id, classification FROM clinvar")} for db in WEEKS]
        self.assertEqual([int(V600G) in week for week in found], [True, False, False, True])
        self.assertEqual([int(NEW_ONE) in week for week in found], [False, True, True, True])
        self.assertEqual([week[int(V600E)] == "Pathogenic" for week in found], [False, True, True, False])
        named = [{row[0]: row[1] for row in rows(db, "SELECT variation_id, transcript FROM clinvar_names")} for db in WEEKS]
        self.assertEqual([week[int(V600L)] for week in named], ["NM_004333.6"] + ["NM_004333.7"] * 3)
        self.assertEqual([int(V600M) in week for week in named], [True, True, False, False])
        self.assertEqual(len({fingerprint(db) for db in WEEKS}), 4)

    def test_a_chain_of_three(self):
        delta.apply_deltas(WEEKS[0], FILES, self.out, DELTAS[2]["to"])
        self.assertEqual(fingerprint(self.out), fingerprint(WEEKS[3]))

    def test_the_result_is_a_sound_database_with_every_index(self):
        delta.apply_deltas(WEEKS[0], FILES, self.out, DELTAS[2]["to"])
        self.assertEqual(rows(self.out, "PRAGMA integrity_check"), [("ok",)])
        made = "SELECT type, name, sql FROM sqlite_master ORDER BY name"
        self.assertEqual(rows(self.out, made), rows(WEEKS[3], made))

    def test_a_database_built_here_takes_the_delta_as_the_published_one_does(self):
        """Its file differs, but it holds the same: here, every name is stored in another order."""
        current = self.copy(WEEKS[0])
        change(
            current,
            "CREATE TEMP TABLE kept AS SELECT * FROM clinvar_names",
            "DELETE FROM clinvar_names",
            "INSERT INTO clinvar_names SELECT * FROM kept ORDER BY hgvs_c DESC",
        )
        self.assertNotEqual(sha256_of(current), sha256_of(WEEKS[0]))
        delta.apply_deltas(current, FILES[:1], self.out, DELTAS[0]["to"])
        self.assertEqual(fingerprint(self.out), fingerprint(WEEKS[1]))

    def test_a_copy_left_by_a_stopped_run_is_replaced(self):
        self.out.write_bytes(b"half a copy" * 1000)

        def check(*_, **__):
            self.assertFalse(self.out.exists(), "it is gone before the room is measured")

        with mock.patch.object(delta, "check_free_space", check):
            delta.apply_deltas(WEEKS[0], FILES[:1], self.out, DELTAS[0]["to"])
        self.assertEqual(fingerprint(self.out), DELTAS[0]["to"])

    def test_values_are_data_whatever_they_say(self):
        """Text that looks like SQL, quotes, a line break and letters beyond ASCII all arrive as they are."""
        new = self.copy(WEEKS[0], "new.sqlite")
        awkward = "'); DROP TABLE clinvar; /*\n\"x\" \u00e9\u0394"
        change(
            new,
            ("UPDATE clinvar SET condition = ? WHERE variation_id = ?", (awkward, int(V600E))),
            ("UPDATE clinvar_names SET hgvs_p = ? WHERE variation_id = ?", (awkward, int(V600E))),
        )
        facts, _, _ = quietly(build_delta.build_delta, WEEKS[0], new, self.folder / "week.sqlite.gz", NAME)
        delta.apply_deltas(WEEKS[0], [unpack(self.folder / "week.sqlite.gz", self.folder)], self.out, facts["to"])
        self.assertEqual(rows(self.out, "SELECT condition FROM clinvar WHERE variation_id = ?", int(V600E)), [(awkward,)])
        self.assertEqual(rows(self.out, "SELECT hgvs_p FROM clinvar_names WHERE variation_id = ?", int(V600E)), [(awkward,)])

    def test_names_listed_twice_are_counted(self):
        """The names have no key. Going from a, a, b to a, b, b is a change, though each name is in both."""
        insert = "INSERT INTO clinvar_names SELECT variation_id, ?, gene, hgvs_c, hgvs_p, protein_style FROM clinvar_names WHERE variation_id = ? LIMIT 1"
        old, new = self.copy(WEEKS[0], "old.sqlite"), self.copy(WEEKS[0], "new.sqlite")
        for db, transcripts in ((old, ("NM_1.1", "NM_1.1", "NM_2.1")), (new, ("NM_1.1", "NM_2.1", "NM_2.1"))):
            change(db, *((insert, (transcript, int(V600E))) for transcript in transcripts))
        facts, _, _ = quietly(build_delta.build_delta, old, new, self.folder / "week.sqlite.gz", NAME)
        delta.apply_deltas(old, [unpack(self.folder / "week.sqlite.gz", self.folder)], self.out, facts["to"])
        self.assertEqual(fingerprint(self.out), fingerprint(new))


class Refusing(Weekly):
    def test_a_database_the_delta_was_not_made_for(self):
        said = self.refused(WEEKS[2], FILES[:1], DELTAS[0]["to"], writes=True)
        self.assertIn(NAME, said)

    def test_one_changed_value_is_enough(self):
        current = self.copy(WEEKS[0])
        change(current, "UPDATE clinvar SET gene = 'BRCA9' WHERE variation_id = 44815")  # one the delta doesn't touch
        self.refused(current, FILES[:1], DELTAS[0]["to"], writes=True)

    def test_a_delta_with_anything_it_should_not_have(self):
        cases = {
            "an extra table": ["CREATE TABLE more(x)"],
            "an extra column": ["ALTER TABLE clinvar_add ADD COLUMN more TEXT"],
            "a renamed table": ["ALTER TABLE clinvar_del RENAME TO genes_del"],
            "a renamed column": ["ALTER TABLE clinvar_del RENAME COLUMN pos TO place"],
            "a missing table": ["DROP TABLE clinvar_names_groups"],
            "a column of another type": ["DROP TABLE clinvar_names_groups", "CREATE TABLE clinvar_names_groups(variation_id TEXT)"],
            "a view in a table's place": ["ALTER TABLE clinvar_del RENAME TO kept", "CREATE VIEW clinvar_del AS SELECT * FROM kept"],
            "a trigger": ["CREATE TRIGGER t AFTER INSERT ON clinvar_add BEGIN DELETE FROM clinvar_del; END"],
            "an index": ["CREATE INDEX i ON clinvar_add(pos)"],
        }
        for number, (what, statements) in enumerate(cases.items()):
            with self.subTest(what=what):
                changed = self.copy(FILES[0], f"changed{number}.sqlite")
                change(changed, *statements)
                self.assertIn("laid out", self.refused(WEEKS[0], [changed], DELTAS[0]["to"]))

    def test_a_delta_for_another_data_layout(self):
        other = self.copy(FILES[0], "other.sqlite")
        change(other, "UPDATE delta_meta SET value = '99' WHERE key = 'data_schema'")
        self.assertIn("layout 99", self.refused(WEEKS[0], [other], DELTAS[0]["to"]))

    def test_a_chain_that_does_not_join_up(self):
        self.refused(WEEKS[0], [FILES[0], FILES[2]], DELTAS[2]["to"])
        self.refused(WEEKS[0], [FILES[1], FILES[0]], DELTAS[0]["to"])

    def test_a_chain_that_ends_somewhere_else(self):
        self.refused(WEEKS[0], FILES[:2], DELTAS[2]["to"])

    def test_no_deltas_at_all(self):
        self.refused(WEEKS[0], [], DELTAS[0]["to"])

    def test_a_file_that_is_not_a_delta(self):
        for name, content in (("text", b"not a database\n" * 400), ("empty", b""), ("cut", FILES[0].read_bytes()[:5000])):
            with self.subTest(name=name):
                bad = self.folder / f"{name}.sqlite"
                bad.write_bytes(content)
                self.refused(WEEKS[0], [bad], DELTAS[0]["to"])
        self.refused(WEEKS[0], [self.folder / "missing.sqlite"], DELTAS[0]["to"])

    def test_a_file_that_is_not_a_delta_is_not_left_open(self):
        """Windows can't delete a file that is still open, and the caller deletes a delta it can't use."""
        opened = []
        connect = sqlite3.connect

        class Watched(sqlite3.Connection):
            closed = False

            def close(self):
                self.closed = True
                super().close()

        def watching(*args, **options):
            opened.append(connect(*args, factory=Watched, **options))
            return opened[-1]

        bad = self.folder / "text.sqlite"
        bad.write_bytes(b"not a database\n" * 400)
        with mock.patch("varshift.store.sqlite3.connect", watching), self.assertRaises(delta.DeltaMismatch):
            delta.apply_deltas(WEEKS[0], [bad], self.out, DELTAS[0]["to"])
        self.assertEqual([con.closed for con in opened], [True])

    def test_a_delta_missing_its_details(self):
        bare = self.copy(FILES[0], "bare.sqlite")
        change(bare, "DELETE FROM delta_meta WHERE key = 'from'")
        self.refused(WEEKS[0], [bare], DELTAS[0]["to"])

    def test_a_delta_damaged_inside(self):
        """The first page is whole, so it looks right until its rows are read."""
        content = bytearray(FILES[0].read_bytes())
        size = int.from_bytes(content[16:18], "big")
        content[size:] = b"\xff" * (len(content) - size)
        bad = self.folder / "damaged.sqlite"
        bad.write_bytes(content)
        with self.assertRaises(delta.DeltaMismatch):
            delta.apply_deltas(WEEKS[0], [bad], self.out, DELTAS[0]["to"])
        self.assertFalse(self.out.exists())

    def test_a_database_in_use_that_is_damaged(self):
        content = WEEKS[0].read_bytes()
        bad = self.folder / "current.sqlite"
        bad.write_bytes(content[: len(content) // 3])
        self.refused(bad, FILES[:1], DELTAS[0]["to"], writes=True)

    def test_too_little_room_for_the_copy(self):
        room = mock.Mock(free=WEEKS[0].stat().st_size)
        with mock.patch("varshift.pipeline.fetch.shutil.disk_usage", return_value=room):
            self.assertIn("not enough disk space", self.refused(WEEKS[0], FILES[:1], DELTAS[0]["to"], kind=NoSpace))

    def test_a_disk_that_fills_up_on_the_way(self):
        """The whole file would need more room still, so this isn't a reason to fetch it."""
        with mock.patch.object(delta, "_apply", side_effect=sqlite3.OperationalError("database or disk is full")):
            self.assertIn("filled up", self.refused(WEEKS[0], FILES[:1], DELTAS[0]["to"], kind=NoSpace, writes=True))
        with mock.patch.object(delta, "fingerprint", side_effect=OSError(28, "No space left on device")), self.assertRaises(OSError):
            delta.apply_deltas(WEEKS[0], FILES[:1], self.out, DELTAS[0]["to"])
        self.assertFalse(self.out.exists())

    def test_ctrl_c_leaves_no_copy(self):
        with mock.patch.object(delta, "fingerprint", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            delta.apply_deltas(WEEKS[0], FILES[:1], self.out, DELTAS[0]["to"])
        self.assertFalse(self.out.exists())

    def test_the_database_in_use_is_never_the_one_written(self):
        current = self.copy(WEEKS[0])
        before = sha256_of(current)
        for out in (current, self.folder / "." / current.name):
            with self.assertRaises(ValueError):
                delta.apply_deltas(current, FILES[:1], out, DELTAS[0]["to"])
        self.assertEqual(sha256_of(current), before)


class Building(Weekly):
    def build(self, old, new, out=None, name=NAME):
        return quietly(build_delta.build_delta, old, new, out or self.folder / "week.sqlite.gz", name)

    def not_built(self, *args, **options):
        """The reason no delta was made, having left nothing behind."""
        before = sorted(self.folder.iterdir())
        with self.assertRaises(build_delta.SetupError) as caught:
            self.build(*args, **options)
        self.assertEqual(sorted(self.folder.iterdir()), before, "nothing half made is left")
        return str(caught.exception)

    def test_only_what_changed_is_in_it(self):
        def held(sql):
            return sorted(row[0] for row in rows(FILES[0], sql))

        self.assertEqual(held("SELECT variation_id FROM clinvar_add"), [int(V600E), int(NEW_ONE)])
        self.assertEqual(rows(FILES[0], "SELECT * FROM clinvar_del"), rows(WEEKS[0], "SELECT contig, pos, ref, alt FROM clinvar WHERE variation_id = ?", int(V600G)))
        self.assertEqual(held("SELECT variation_id FROM clinvar_names_groups"), [int(V600G), int(V600L)])
        self.assertEqual(held("SELECT variation_id FROM clinvar_names_add"), [int(V600L)])

    def test_it_is_a_small_part_of_the_whole_file(self):
        whole = len(gzip.compress(WEEKS[1].read_bytes(), 6))
        self.assertLess(DELTAS[0]["size_gz"], whole / 20)

    def test_what_is_listed_of_it(self):
        packed = Path(_shared.name) / "clinvar.hg19.week1.sqlite.gz"
        content = packed.read_bytes()
        whole = gzip.decompress(content)
        self.assertEqual(
            DELTAS[0],
            {
                "asset": packed.name,
                "size": len(whole),
                "size_gz": len(content),
                "sha256": hashlib.sha256(whole).hexdigest(),
                "sha256_gz": hashlib.sha256(content).hexdigest(),
                "from": fingerprint(WEEKS[0]),
                "to": fingerprint(WEEKS[1]),
            },
        )
        self.assertEqual(
            dict(rows(FILES[0], "SELECT key, value FROM delta_meta")),
            {"name": NAME, "data_schema": "1", "from": DELTAS[0]["from"], "to": DELTAS[0]["to"]},
        )

    def test_the_tables_are_the_ones_the_builder_makes(self):
        """A column added to the ClinVar builder must be added to DELTA_TABLES too, or deltas would lose it."""
        for build in ("hg19", "hg38"):
            db = Path(_shared.name) / "data" / DB_DIR / f"clinvar.{build}.sqlite"
            tables = [name for (name,) in rows(db, "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
            self.assertEqual(sorted(tables), sorted(delta.DELTA_TABLES))
            for table, shape in delta.DELTA_TABLES.items():
                found = rows(db, "SELECT name, type, pk FROM pragma_table_info(?)", table)
                self.assertEqual([(name, kind) for name, kind, _ in found], list(shape["columns"].items()))
                self.assertEqual(tuple(name for name, _, pk in found if pk), shape.get("key", ()))

    def test_the_databases_it_is_made_from_are_only_read(self):
        before = [(sha256_of(db), db.stat().st_mtime_ns) for db in WEEKS]
        self.build(WEEKS[0], WEEKS[3])
        self.assertEqual([(sha256_of(db), db.stat().st_mtime_ns) for db in WEEKS], before)
        self.assertEqual([path.name for path in self.folder.iterdir()], ["week.sqlite.gz"], "only the delta is left")

    def test_nothing_changed(self):
        self.assertIn("hold the same", self.not_built(WEEKS[0], self.copy(WEEKS[0])))

    def test_only_clinvar_has_deltas(self):
        for name in ("transcripts.hg19", "clinvar", "clinvar.hg18", "genes"):
            with self.subTest(name=name):
                self.assertIn("ClinVar", self.not_built(WEEKS[0], WEEKS[1], name=name))

    def test_a_database_that_is_not_clinvar(self):
        genes = Path(_shared.name) / "data" / DB_DIR / "genes.sqlite"
        self.not_built(genes, WEEKS[1])
        self.not_built(WEEKS[0], genes)
        self.not_built(self.folder / "missing.sqlite", WEEKS[1])

    def test_an_output_that_is_there_already_or_misnamed(self):
        there = self.folder / "there.sqlite.gz"
        there.write_bytes(b"last week's")
        self.not_built(WEEKS[0], WEEKS[1], out=there)
        self.assertEqual(there.read_bytes(), b"last week's")
        self.not_built(WEEKS[0], WEEKS[1], out=self.folder / "week.sqlite")

    def test_one_that_would_not_work_is_never_written(self):
        """It is tried on a copy first, so a mistake in making it can't reach anyone."""
        with mock.patch.object(build_delta, "_fill_keyed", lambda *_: None):
            self.assertIn("release they should", self.not_built(WEEKS[0], WEEKS[1]))

    def test_the_command(self):
        out = self.folder / "week.sqlite.gz"
        code, said, errors = quietly(build_delta.main, [str(WEEKS[0]), str(WEEKS[1]), str(out), f"name={NAME}"])
        self.assertEqual(code, 0, errors)
        self.assertEqual(json.loads(said), DELTAS[0] | {key: json.loads(said)[key] for key in ("asset", "size", "size_gz", "sha256", "sha256_gz")})
        self.assertIn("2 variants new or changed, 1 removed; names changed for 2", errors)
        again, said, errors = quietly(build_delta.main, [str(WEEKS[0]), str(WEEKS[1]), str(out), f"name={NAME}"])
        self.assertEqual((again, said), (1, ""))
        self.assertIn("No delta was made", errors)
        for words in ([], [str(WEEKS[0])], [str(WEEKS[0]), str(WEEKS[1]), str(out)]):
            code, said, errors = quietly(build_delta.main, words)
            self.assertEqual(code, 2)
            self.assertIn("Usage", errors)


class SameContentSameAnswers(Weekly):
    """A delta leaves changed names at the end of their table. Where a row is stored must never show."""

    def test_the_lookups_do_not_depend_on_the_order_rows_are_stored_in(self):
        insert = "INSERT INTO clinvar_names SELECT variation_id, ?, gene, hgvs_c, hgvs_p, protein_style FROM clinvar_names WHERE variation_id = ? LIMIT 1"
        data = self.folder / "data"
        shutil.copytree(Path(_shared.name) / "data", data)
        db = data / DB_DIR / "clinvar.hg19.sqlite"
        # A second name for one variant, and a second variant with the same change, so that there is an order to get wrong.
        change(db, (insert, ("NM_000001.1", int(V600E))), "UPDATE clinvar_names SET protein_style = 'p.Val600Glu' WHERE variation_id = 40389")

        def answers():
            store = DataStore(data)
            try:
                return (
                    [tuple(row) for row in store.clinvar_names("hg19", int(V600E))],
                    [tuple(row) for row in store.clinvar_by_protein("hg19", "BRAF", "p.Val600Glu")],
                    store.clinvar_changes_at("hg19", "BRAF", "p.Val600"),
                )
            finally:
                store.close()

        first = answers()
        self.assertGreaterEqual(min(map(len, first)), 2)
        for order in ("rowid DESC", "hgvs_c", "hgvs_c DESC", "transcript DESC"):
            with self.subTest(order=order):
                change(
                    db,
                    f"CREATE TEMP TABLE kept AS SELECT * FROM clinvar_names ORDER BY {order}",
                    "DELETE FROM clinvar_names",
                    "INSERT INTO clinvar_names SELECT * FROM kept ORDER BY rowid",
                )
                self.assertEqual(answers(), first)


if __name__ == "__main__":
    unittest.main()
