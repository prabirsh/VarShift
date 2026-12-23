"""The ready-built data pack: what tools/build_pack.py puts in one, what it leaves out, and what it refuses."""

import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import random
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from varshift import __version__
from varshift.annotate import Annotator
from varshift.errors import SetupError, VarShiftError
from varshift.genome import FastaFile
from varshift.pipeline.demo import build_demo_store
from varshift.pipeline.fingerprint import fingerprint
from varshift.pipeline.manager import load_catalog, sha256_of
from varshift.store import DB_DIR, GENOME_DIR, MANIFEST, SCHEMA_VERSION, DataStore

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "demo"
_spec = importlib.util.spec_from_file_location("build_pack", ROOT / "tools" / "build_pack.py")
build_pack = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_pack)

RELEASE = "data-2027-01"
RUN = "https://github.com/prabirsh/VarShift/actions/runs/1"
QUICK = {"transcripts.hg19", "clinvar.hg19", "proteins", "civic", "genome.hg19.slice"}
REST = {"genome.hg19", "liftover.hg19_hg38", "liftover.hg38_hg19"}


def quietly(*args, **options):
    """Build a pack, and return it with what was printed."""
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        pack = build_pack.build_pack(*args, **options)
    return pack, said.getvalue()


_shared: tempfile.TemporaryDirectory


def setUpModule():
    """One demo data folder for every test here: a pack only reads it, and a test that changes it takes a copy."""
    global _shared
    _shared = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(_shared.cleanup)
    build_demo_store(DEMO, Path(_shared.name) / "data")


class Demo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = Path(_shared.name) / "data"
        cls.root = Path(tempfile.mkdtemp(dir=_shared.name))

    def copy_of_the_data(self, name):
        copy = self.root / name
        shutil.copytree(self.data, copy)
        self.addCleanup(shutil.rmtree, copy, ignore_errors=True)
        return copy

    def edit_manifest(self, folder, change):
        path = folder / MANIFEST
        manifest = json.loads(path.read_text(encoding="utf-8"))
        change(manifest)
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def refused(self, *args, **options):
        """The reason a pack was refused, having left nothing behind."""
        before = sorted(self.root.iterdir())
        with self.assertRaises(SetupError) as caught:
            quietly(*args, **options)
        self.assertEqual(sorted(self.root.iterdir()), before, "nothing half made is left")
        return str(caught.exception)


class Contents(Demo):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.before = {path: (path.stat().st_mtime_ns, sha256_of(path)) for path in cls.data.rglob("*") if path.is_file()}
        cls.out = cls.root / "pack"
        cls.pack, cls.said = quietly(cls.data, cls.out, "hg19", RELEASE, RUN)

    def assets(self):
        for name, item in self.pack["files"].items():
            yield name, item
            if "index" in item:
                yield f"{name} index", item["index"]

    def test_every_file_is_listed_with_its_sizes_and_checksums(self):
        listed = {item["asset"] for _, item in self.assets()}
        self.assertEqual({path.name for path in self.out.iterdir()}, listed | {"pack-hg19.json"})
        for name, item in self.assets():
            with self.subTest(name=name):
                packed = (self.out / item["asset"]).read_bytes()
                whole = gzip.decompress(packed)
                self.assertEqual((item["size_gz"], item["sha256_gz"]), (len(packed), hashlib.sha256(packed).hexdigest()))
                self.assertEqual((item["size"], item["sha256"]), (len(whole), hashlib.sha256(whole).hexdigest()))

    def test_the_pack_file_says_what_made_it(self):
        self.assertEqual(json.loads((self.out / "pack-hg19.json").read_text(encoding="ascii")), self.pack)
        for key, value in (
            ("schema", 1),
            ("data_schema", SCHEMA_VERSION),
            ("varshift_version", __version__),
            ("build", "hg19"),
            ("release", RELEASE),
            ("run_url", RUN),
            ("deltas", {}),
        ):
            self.assertEqual(self.pack[key], value, key)
        self.assertRegex(self.pack["created"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual({item["release"] for item in self.pack["files"].values()}, {RELEASE})

    def test_the_slice_starts_you_off_and_the_whole_genome_follows(self):
        parts = {part: {name for name, item in self.pack["files"].items() if item["part"] == part} for part in ("quick", "rest")}
        self.assertEqual(parts, {"quick": QUICK, "rest": REST})
        cut, whole = self.pack["files"]["genome.hg19.slice"], self.pack["files"]["genome.hg19"]
        self.assertEqual((cut["database"], whole["database"]), ("genome.hg19", "genome.hg19"))
        self.assertEqual((cut["asset"], whole["asset"]), ("hg19.slice.fa.gz", "hg19.fa.gz"))
        self.assertIs(cut["entry"]["slice"], True)
        self.assertNotIn("slice", whole["entry"])
        self.assertGreater(cut["entry"]["stats"]["windows"], 1)
        self.assertLess(cut["size"], whole["size"])

    def test_an_entry_holds_the_original_release_and_nothing_about_this_folder(self):
        manifest = json.loads((self.data / MANIFEST).read_text(encoding="utf-8"))
        for name, item in self.pack["files"].items():
            with self.subTest(name=name):
                source = manifest["files"][item["database"]]
                self.assertEqual(item["entry"]["source"], source["source"])
                self.assertEqual(item["entry"]["kind"], source["kind"])
                self.assertLessEqual(set(item["entry"]), {"policy", "kind", "built_at", "source", "sources", "stats", "build_seconds", "slice"})
        self.assertNotIn(self.root.name, json.dumps(self.pack))

    def test_databases_carry_their_content_fingerprint(self):
        for name, item in self.pack["files"].items():
            if item["entry"]["kind"] in ("genome", "liftover"):
                self.assertIsNone(item["fingerprint"], name)
            else:
                self.assertEqual(item["fingerprint"], fingerprint(self.data / DB_DIR / f"{name}.sqlite"), name)

    def test_what_is_left_out_is_said_with_the_reason(self):
        self.assertNotIn("genes", self.pack["files"])
        self.assertRegex(self.said, r"(?m)^Left out: genes, because the terms for sharing gnomAD v2\.1\.1 gene constraint aren't confirmed")

    def test_each_parts_total_is_printed(self):
        for part in ("quick", "rest"):
            total = sum(item["size_gz"] + item.get("index", {}).get("size_gz", 0) for item in self.pack["files"].values() if item["part"] == part)
            self.assertIn(f"{part}: {build_pack.size_text(total)} to download", self.said)

    def test_the_data_folder_is_only_read(self):
        self.assertEqual({path: (path.stat().st_mtime_ns, sha256_of(path)) for path in self.data.rglob("*") if path.is_file()}, self.before)

    def test_the_quick_part_alone_answers_as_the_whole_data_does(self):
        """Unpacked by hand into an empty folder, with the gene tables a setup builds from their sources."""
        folder = self.root / "installed"
        for name in (DB_DIR, GENOME_DIR):
            (folder / name).mkdir(parents=True)
        manifest = json.loads((self.data / MANIFEST).read_text(encoding="utf-8"))
        files = {"genes": manifest["files"]["genes"]}
        shutil.copy(self.data / DB_DIR / "genes.sqlite", folder / DB_DIR)
        for item in self.pack["files"].values():
            if item["part"] != "quick":
                continue
            place = folder / (GENOME_DIR if item["entry"]["kind"] == "genome" else DB_DIR)
            for asset in (item, item.get("index")):
                if asset:
                    (place / asset["asset"][:-3]).write_bytes(gzip.decompress((self.out / asset["asset"]).read_bytes()))
            files[item["database"]] = {**item["entry"], "file": item["asset"][:-3]}
        (folder / MANIFEST).write_text(json.dumps({**manifest, "builds": ["hg19"], "files": files}), encoding="utf-8")
        whole_folder = self.copy_of_the_data("hg19-only")
        for path in [*whole_folder.rglob("*hg38*")]:
            path.unlink()
        self.edit_manifest(whole_folder, lambda m: m.update(builds=["hg19"], files={k: v for k, v in m["files"].items() if "hg38" not in k}))
        whole, quick = DataStore(whole_folder), DataStore(folder)
        self.addCleanup(whole.close)
        self.addCleanup(quick.close)
        self.assertTrue(quick.genome("hg19").slice)

        def answer(store, line):
            try:
                return Annotator(store).annotate_text(line, "hg19")
            except VarShiftError as exc:
                return type(exc).__name__, str(exc)

        lines = [line.strip() for name in ("variants.txt", "sample-list.txt") for line in (DEMO / name).read_text(encoding="utf-8").splitlines()]
        lines = [line for line in lines if line and not line.startswith("#")]
        answered = 0
        for line in lines:
            with self.subTest(line=line):
                expected = answer(whole, line)
                self.assertEqual(answer(quick, line), expected)
                answered += isinstance(expected, list)
        self.assertGreater(answered, 15)

    def test_the_same_data_gives_the_same_bytes(self):
        """So a file that didn't change needn't be fetched again, and two packs from one folder can share a release."""
        again, _ = quietly(self.data, self.root / "again", "hg19", RELEASE, RUN)
        self.assertEqual(again["files"], self.pack["files"])


class Refusals(Demo):
    def pack(self, data=None, out="out", build="hg19", release=RELEASE, run_url=RUN):
        return self.refused(data or self.data, self.root / out, build, release, run_url)

    def test_a_file_github_would_refuse(self):
        """GitHub takes files under 2 GiB, so one of exactly that size is too big."""
        self.assertEqual(build_pack.MAX_FILE, 2 * 1024**3)
        pack, _ = quietly(self.data, self.root / "sizes", "hg19", RELEASE, RUN)
        largest = max(pack["files"].values(), key=lambda item: item["size_gz"])
        with mock.patch.object(build_pack, "MAX_FILE", largest["size_gz"]):
            self.assertIn(f"{largest['asset']} would be", self.pack())
        with mock.patch.object(build_pack, "MAX_FILE", largest["size_gz"] + 1):
            quietly(self.data, self.root / "fits", "hg19", RELEASE, RUN)

    def test_a_database_that_changed_since_it_was_installed(self):
        """A damaged file must not reach everyone who installs the pack."""
        data = self.copy_of_the_data("damaged")
        path = data / DB_DIR / "civic.sqlite"
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        path.write_bytes(raw)
        self.assertIn("civic.sqlite isn't the file that was installed", self.pack(data))

    def test_a_database_with_no_checksum_on_record(self):
        data = self.copy_of_the_data("unrecorded")
        self.edit_manifest(data, lambda m: m["files"]["civic"].pop("files"))
        self.assertIn("civic.sqlite isn't the file that was installed", self.pack(data))

    def test_a_database_that_isn_t_installed(self):
        data = self.copy_of_the_data("missing")
        self.edit_manifest(data, lambda m: m["files"].pop("clinvar.hg19"))
        self.assertIn("clinvar.hg19 isn't installed", self.pack(data))
        (data / DB_DIR / "transcripts.hg19.sqlite").unlink()
        self.edit_manifest(data, lambda m: m["files"].update({"clinvar.hg19": {}}))
        self.assertIn("transcripts.hg19 isn't installed", self.pack(data))

    def test_a_genome_that_is_only_a_slice(self):
        data = self.copy_of_the_data("sliced")
        self.edit_manifest(data, lambda m: m["files"]["genome.hg19"].update(slice=True))
        self.assertIn("has only the quick-start genome", self.pack(data))

    def test_data_of_another_layout(self):
        data = self.copy_of_the_data("layout")
        self.edit_manifest(data, lambda m: m.update(schema=SCHEMA_VERSION + 1))
        self.assertIn(f"layout {SCHEMA_VERSION + 1}", self.pack(data))

    def test_an_output_folder_in_use_or_inside_the_data(self):
        """Everything in the folder is uploaded, so nothing else may be in it."""
        (self.root / "used").mkdir()
        (self.root / "used" / "notes.txt").write_text("mine", encoding="utf-8")
        self.assertIn("isn't empty", self.pack(out="used"))
        self.assertEqual((self.root / "used" / "notes.txt").read_text(encoding="utf-8"), "mine")
        self.assertIn("inside the data folder", self.pack(out=self.data / "pack"))
        self.assertIn("inside the data folder", self.pack(out=self.data))
        (self.root / "file").write_text("", encoding="utf-8")
        self.assertIn("is a file", self.pack(out="file"))

    def test_words_that_can_t_be_right(self):
        self.assertIn("build", self.pack(build="hg18"))
        for release in ("", "2027-01", "data-2027-13", "data-2027-1", "data-2027-01/x"):
            self.assertIn("release", self.pack(release=release), release)
        self.assertIn("run_url", self.pack(run_url="http://example.org/run"))

    def test_an_empty_folder_is_used_and_one_build_needs_no_liftover(self):
        data = self.copy_of_the_data("one-build")
        self.edit_manifest(data, lambda m: m.update(builds=["hg19"]))
        (self.root / "empty").mkdir()
        pack, _ = quietly(data, self.root / "empty", "hg19", RELEASE, "")
        self.assertEqual(set(pack["files"]), QUICK | {"genome.hg19"})


class Sharing(Demo):
    def test_every_source_of_a_database_that_could_be_packed_says_whether_it_may_be(self):
        """A source added later isn't shared until someone has read its terms and said so here."""
        catalog = load_catalog()
        for build in ("hg19", "hg38"):
            for name in build_pack.packable(build):
                for source in catalog["artifacts"][name]["sources"]:
                    self.assertIn(catalog["sources"][source].get("redistribute"), (True, False), source)
        self.assertIs(catalog["sources"]["gnomad_constraint"]["redistribute"], False)
        self.assertIn("confirm", catalog["sources"]["gnomad_constraint"]["redistribute_note"])

    def test_a_source_that_says_nothing_is_not_shared(self):
        catalog = load_catalog()
        del catalog["sources"]["civic_evidence"]["redistribute"]
        with mock.patch.object(build_pack, "load_catalog", return_value=catalog):
            pack, said = quietly(self.data, self.root / "without-civic", "hg19", RELEASE, RUN)
        self.assertEqual({name for name, item in pack["files"].items() if item["part"] == "quick"}, QUICK - {"civic"})
        self.assertIn("Left out: civic, because the terms for sharing CIViC clinical evidence", said)

    def test_the_gene_tables_join_once_their_last_source_may_be_shared(self):
        catalog = load_catalog()
        catalog["sources"]["gnomad_constraint"]["redistribute"] = True
        with mock.patch.object(build_pack, "load_catalog", return_value=catalog):
            pack, said = quietly(self.data, self.root / "with-genes", "hg19", RELEASE, RUN)
        self.assertEqual(pack["files"]["genes"]["part"], "quick")
        self.assertNotIn("Left out", said)


class Compressing(unittest.TestCase):
    def test_a_file_in_many_pieces_unpacks_to_itself(self):
        rng = random.Random(4)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(build_pack, "PIECE", 1_000):
            for size in (0, 1, 999, 1_000, 1_001, 77_777):
                source, target = Path(folder) / "in", Path(folder) / "out.gz"
                data = bytes(rng.choices(b"ACGT\n", k=size))
                source.write_bytes(data)
                facts = build_pack.compress(source, target)
                with self.subTest(size=size):
                    with gzip.open(target) as handle:  # read as a stream, as an install does
                        self.assertEqual(handle.read(), data)
                    self.assertEqual(facts["size"], size)
                    self.assertEqual(facts["sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual(facts["sha256_gz"], sha256_of(target))


class CommandLine(Demo):
    def run_tool(self, *words):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = build_pack.main([str(word) for word in words])
        return code, out.getvalue(), err.getvalue()

    def test_a_pack_from_the_command_line(self):
        out = self.root / "from words"
        code, said, _ = self.run_tool(self.data, out, "build=hg38", f"release={RELEASE}", f"run_url={RUN}")
        self.assertEqual(code, 0, said)
        self.assertTrue((out / "pack-hg38.json").is_file())
        with contextlib.closing(FastaFile(self.data / GENOME_DIR / "hg38.fa")) as genome:
            self.assertTrue(genome.has("chrM"))
        self.assertIn("pack-hg38.json", said)

    def test_a_refusal_is_one_line_and_a_failure(self):
        code, _, said = self.run_tool(self.data, self.root / "x", "build=hg18", f"release={RELEASE}")
        self.assertEqual(code, 1)
        self.assertEqual(len(said.splitlines()), 1)

    def test_words_it_doesn_t_know_show_how_to_use_it(self):
        for words in ((), (self.data,), (self.data, "out", "biuld=hg19"), (self.data, "out", "build=hg19"), (self.data, "out", "more", "build=hg19", "release=x")):
            code, _, said = self.run_tool(*words)
            self.assertEqual(code, 2, words)
            self.assertIn("python tools/build_pack.py DATA_DIR OUT_DIR build=hg19", said)


if __name__ == "__main__":
    unittest.main()
