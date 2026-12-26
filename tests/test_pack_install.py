"""Setting up from the ready-built data pack: the quick start, the whole genome after it, and what happens when either can't be had.

Packs of both builds, made from the demo data, are served from 127.0.0.1 beside the demo sources.
"""

import contextlib
import io
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import test_pack, test_setup_reliability
from tests.helpers import ScriptedTerminal
from varshift import cli, quickstart, store, updates
from varshift.annotate import Annotator
from varshift.batch import annotate_vcf
from varshift.config import save_setting
from varshift.errors import OutsideSlice, SetupError, VarShiftError
from varshift.genome import FastaFile
from varshift.pipeline import background, pack
from varshift.pipeline.demo import build_demo_store
from varshift.pipeline.fetch import Stopped, Unreachable
from varshift.pipeline.manager import DataManager, _Ahead, load_catalog
from varshift.session import Session
from varshift.store import DOWNLOAD_DIR, GENOME_DIR, MANIFEST, DataStore

RELEASE = test_pack.RELEASE
QUICK = {"genome.hg19", "transcripts.hg19", "clinvar.hg19", "proteins", "civic"}
GENES = {"hgnc.txt.gz", "clingen_validity.csv.gz", "clingen_dosage.tsv.gz", "gnomad_constraint.tsv.gz", "hpo_diseases.txt.gz"}
_shared = tempfile.TemporaryDirectory()
SHARED = Path(_shared.name)
# A base the demo genome holds and the quick start doesn't, as contig, position, REF and ALT.
OUTSIDE: tuple = ()


def setUpModule():
    """One demo data folder, and a pack of each build made from it."""
    global OUTSIDE
    unittest.addModuleCleanup(_shared.cleanup)
    build_demo_store(test_pack.DEMO, SHARED / "whole")
    for build in ("hg19", "hg38"):
        test_pack.quietly(SHARED / "whole", SHARED / build, build, RELEASE, test_pack.RUN)
    OUTSIDE = _outside()


def _outside() -> tuple:
    import gzip

    for name in ("hg19.slice.fa", "hg19.slice.fa.fai"):
        (SHARED / name).write_bytes(gzip.decompress((SHARED / "hg19" / f"{name}.gz").read_bytes()))
    whole, cut = FastaFile(SHARED / "whole" / GENOME_DIR / "hg19.fa"), FastaFile(SHARED / "hg19.slice.fa", slice=True)
    try:
        for start, end in cut.windows("chr7"):
            for position in (end + 300, start - 300):
                base = whole.fetch("chr7", position, position + 1) if whole.covers("chr7", position - 200, position + 200) else ""
                # Beside a different base, so that nothing is tidied to another place.
                if base in ("A", "C", "G", "T") and not cut.covers("chr7", position, position + 1):
                    return "chr7", position + 1, base, "A" if base != "A" else "C"
    finally:
        whole.close()
        cut.close()
    raise AssertionError("the demo slice covers all of the demo genome's chr7")


class Handler(test_setup_reliability.Handler):
    """Serves files damaged or not at all when a test says so."""

    damaged: dict = {}  # file name to how many more times it is served damaged
    refused: set = set()

    def _serve(self, body):
        name = self.path.rsplit("/", 1)[-1]
        if name in self.refused:
            type(self).requests.append((self.command, self.path))
            self.send_error(503)
        elif body and self.damaged.get(name, 0):
            type(self).requests.append((self.command, self.path))
            self.damaged[name] -= 1
            data = bytearray((self.root / name).read_bytes())
            data[len(data) // 2] ^= 0xFF
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            super()._serve(body)


class WithPack(test_setup_reliability.Served):
    @classmethod
    def setUpClass(cls):
        with mock.patch.object(test_setup_reliability, "Handler", Handler):
            super().setUpClass()
        cls.handler.damaged, cls.handler.refused = {}, set()
        for build in ("hg19", "hg38"):
            for path in (SHARED / build).iterdir():
                shutil.copy(path, cls.www / path.name)
        for name, address in (("PACK_URL", f"{cls.base}/current/pack-{{build}}.json"), ("ASSET_URL", f"{cls.base}/{{release}}/{{asset}}")):
            patcher = mock.patch.object(pack, name, address)
            patcher.start()
            cls.addClassCleanup(patcher.stop)

    def setUp(self):
        super().setUp()
        self.handler.damaged.clear()
        self.handler.refused.clear()
        self.root = Path(tempfile.mkdtemp(dir=self.folder.name)).resolve()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def manager_of(self, folder: Path, **settings) -> DataManager:
        return DataManager(folder, self.catalog(), self.fetcher(**settings))

    def quick(self, builds=("hg19",)) -> DataManager:
        """A new data folder set up from the packs, with the whole genome still to come."""
        manager = self.manager_of(self.root / "data")
        packs, problems = manager.read_packs(list(builds))
        self.assertEqual(problems, {})
        manager.setup(list(builds), packs=packs)
        self.handler.requests.clear()
        return manager

    def edit_pack(self, change, build="hg19"):
        """Serve a changed pack file until the test ends."""
        path = self.www / f"pack-{build}.json"
        whole = path.read_bytes()
        self.addCleanup(path.write_bytes, whole)
        body = json.loads(whole)
        change(body)
        path.write_text(json.dumps(body), encoding="utf-8")

    def store(self, folder: Path) -> DataStore:
        opened = DataStore(folder)
        self.addCleanup(opened.close)
        return opened

    def assets_fetched(self) -> list[str]:
        return [path.rsplit("/", 1)[-1] for command, path in self.handler.requests if command == "GET" and f"/{RELEASE}/" in path]

    def sources_fetched(self) -> set[str]:
        return {path.strip("/") for command, path in self.handler.requests if command == "GET" and path.count("/") == 1}

    def assert_whole(self, manager: DataManager, build="hg19"):
        manifest = manager.load_manifest()
        self.assertNotIn("slice", manifest["files"][f"genome.{build}"])
        self.assertNotIn("file", manifest["files"][f"genome.{build}"])
        self.assertNotIn("history", manifest["files"][f"genome.{build}"], "nobody goes back to a slice")
        self.assertNotIn(f"genome.{build}", manifest.get("pack_pending", {}))
        self.assertEqual([name for name, passed, _ in manager.verify() if not passed], [])
        self.assertEqual(sorted(p.name for p in (manager.data_dir / GENOME_DIR).glob(f"{build}*")), [f"{build}.fa", f"{build}.fa.fai"])


def answer(annotator: Annotator, line: str, build="hg19"):
    try:
        return annotator.annotate_text(line, build)
    except VarShiftError as exc:
        return type(exc).__name__, str(exc)


def outside_text() -> str:
    contig, position, ref, alt = OUTSIDE
    return f"{contig}:{position}:{ref}:{alt}"


class Reading(WithPack):
    def read(self, build="hg19"):
        return pack.read_pack(self.fetcher(), build)

    def refusal(self, change) -> str:
        self.edit_pack(change)
        with self.assertRaises(SetupError) as caught:
            self.read()
        self.assertNotIsInstance(caught.exception, Unreachable)
        return str(caught.exception)

    def test_the_pack_file_as_published(self):
        self.assertEqual(self.read(), json.loads((SHARED / "hg19" / "pack-hg19.json").read_text(encoding="ascii")))

    def test_the_real_addresses_are_githubs_and_allowed_four_connections(self):
        with open(Path(pack.__file__), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn('"https://github.com/prabirsh/VarShift/releases/download/data-current/pack-{build}.json"', text)
        self.assertIn('"https://github.com/prabirsh/VarShift/releases/download/{release}/{asset}"', text)
        catalog = load_catalog()
        for host in ("github.com", "release-assets.githubusercontent.com"):
            self.assertIn(host, catalog["allowed_hosts"])
            self.assertEqual(catalog["connections"][host], 4)

    def test_another_data_layout_or_pack_format_is_refused_with_the_reason(self):
        self.assertIn("data layout 99", self.refusal(lambda p: p.update(data_schema=99)))
        self.assertIn("a newer VarShift", self.refusal(lambda p: p.update(schema=2)))

    def test_a_pack_that_can_t_be_right_is_refused(self):
        def change(key, value, name="civic"):
            return lambda p: p["files"][name].update({key: value})

        cases = {
            "another build": lambda p: p.update(build="hg38"),
            "no files": lambda p: p.update(files={}),
            "files as a list": lambda p: p.update(files=[]),
            "no whole genome": lambda p: p["files"].pop("genome.hg19"),
            "no quick-start genome": lambda p: p["files"].pop("genome.hg19.slice"),
            "an asset outside the release": change("asset", "../other.gz"),
            "a release that is an address": change("release", "../../someone/else"),
            "a size that isn't one": change("size", "big"),
            "a checksum that isn't one": change("sha256", "abc"),
            "a packed checksum that isn't one": change("sha256_gz", None),
            "an entry of another kind": change("entry", {"kind": "genome"}),
            "a genome without its index": lambda p: p["files"]["genome.hg19"].pop("index"),
            "a release with a path after it": change("release", f"{RELEASE}/../other"),
            "an asset with a path after it": change("asset", "civic.sqlite.gz/../../other.gz"),
            "a database of another build": lambda p: p["files"].update({"clinvar.hg38": {**p["files"]["clinvar.hg19"], "database": "clinvar.hg38"}}),
        }
        for label, break_it in cases.items():
            with self.subTest(label):
                self.assertIn("isn't one VarShift can use", self.refusal(break_it))
                self.doCleanups()
                self.setUp()

    def test_a_pack_that_isn_t_json_is_refused(self):
        path = self.www / "pack-hg19.json"
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.write_text("<html>Sign in</html>", encoding="utf-8")
        with self.assertRaises(SetupError) as caught:
            self.read()
        self.assertIn("isn't one VarShift can use", str(caught.exception))

    def test_a_database_this_version_doesn_t_know_is_passed_over(self):
        self.edit_pack(lambda p: p["files"].update({"splice_atlas.hg19": {**p["files"]["civic"], "database": "splice_atlas.hg19"}}))
        self.assertNotIn("splice_atlas.hg19", self.read()["files"])

    def test_none_published_and_github_not_answering_are_told_apart(self):
        with self.assertRaises(SetupError) as caught:
            self.read("hg18")
        self.assertIn("has no file at that address (HTTP 404)", str(caught.exception))
        self.assertNotIsInstance(caught.exception, Unreachable)
        self.handler.refused.add("pack-hg19.json")
        with self.assertRaises(Unreachable):
            self.read()


class QuickStart(WithPack):
    """One data folder set up from the pack, which these tests only read."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.data = Path(cls.folder.name).resolve() / "quick"
        cls.handler.requests.clear()
        manager = DataManager(cls.data, cls.catalog(cls), cls.fetcher(cls))
        cls.packs, cls.problems = manager.read_packs(["hg19"])
        cls.done = manager.setup(["hg19"], packs=cls.packs)
        cls.requests = list(cls.handler.requests)
        cls.manifest = manager.load_manifest()

    def test_the_databases_come_from_the_pack_and_the_gene_tables_from_their_sources(self):
        files = self.manifest["files"]
        self.assertEqual(set(files), QUICK | {"genes"})
        self.assertEqual({name for name, entry in files.items() if entry.get("from_pack") == RELEASE}, QUICK)
        self.assertNotIn("from_pack", files["genes"])
        self.assertEqual({item["artifact"] for item in self.done}, QUICK | {"genes"})
        fetched = {path.rsplit("/", 1)[-1] for command, path in self.requests if command == "GET"}
        self.assertEqual({name for name in fetched if name in set(test_setup_reliability.MAPPING.values())}, GENES)
        self.assertNotIn("hg19.fa.gz", fetched, "the whole genome waits")

    def test_every_original_release_is_kept(self):
        original = json.loads((SHARED / "whole" / MANIFEST).read_text(encoding="utf-8"))["files"]
        for name in QUICK:
            for key in ("source", "built_at", "policy", "kind"):
                self.assertEqual(self.manifest["files"][name][key], original[name][key], f"{name} {key}")
        versions = self.store(self.data).versions()
        whole = self.store(SHARED / "whole").versions()
        self.assertEqual({name: versions[name] for name in QUICK}, {name: whole[name] for name in QUICK})

    def test_each_file_is_checked_on_record_and_has_a_name_of_its_own(self):
        manager = self.manager_of(self.data)
        self.assertEqual([detail for _, _, detail in manager.verify()], ["ok"] * 7)
        for name in QUICK - {"genome.hg19"}:
            entry = self.manifest["files"][name]
            self.assertEqual(entry["fingerprint"], self.packs["hg19"]["files"][name]["fingerprint"])
            self.assertTrue(entry["file"].startswith(f"{name}."), entry["file"])
        self.assertIs(self.manifest["files"]["genome.hg19"]["slice"], True)

    def test_what_is_still_to_come_is_on_record_with_its_size(self):
        whole = self.packs["hg19"]["files"]["genome.hg19"]
        size = whole["size_gz"] + whole["index"]["size_gz"]
        self.assertEqual(self.manifest["pack_pending"], {"genome.hg19": {"build": "hg19", "release": RELEASE, "size": size}})

    def test_nothing_is_left_in_downloads_or_staging(self):
        for name in (DOWNLOAD_DIR, "staging"):
            self.assertEqual(list((self.data / name).iterdir()), [], name)

    def test_the_answers_are_those_of_the_whole_data(self):
        whole_folder = self.root / "whole"
        shutil.copytree(SHARED / "whole", whole_folder)
        manifest = json.loads((whole_folder / MANIFEST).read_text(encoding="utf-8"))
        manifest.update(builds=["hg19"], files={name: entry for name, entry in manifest["files"].items() if "hg38" not in name})
        (whole_folder / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
        for path in [*whole_folder.rglob("*hg38*")]:
            path.unlink()
        quick, whole = Annotator(self.store(self.data)), Annotator(self.store(whole_folder))
        lines = [line for line in (test_pack.DEMO / "variants.txt").read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
        same = 0
        for line in lines:
            given = answer(quick, line)
            if isinstance(given, tuple) and given[0] == "OutsideSlice":
                continue
            expected = answer(whole, line)
            for records in (given, expected):
                for record in records if isinstance(records, list) else ():
                    record["versions"].pop("genes", None)  # built here, so it has today's date; one dict serves every answer
            self.assertEqual(given, expected, line)
            same += 1
        self.assertGreater(same, len(lines) // 2)

    def test_running_setup_again_downloads_nothing_and_still_expects_the_genome(self):
        folder = self.root / "again"
        shutil.copytree(self.data, folder)
        manager = self.manager_of(folder)
        self.assertEqual(manager.setup(["hg19"], packs=manager.read_packs(["hg19"])[0]), [])
        self.assertEqual((self.assets_fetched(), self.sources_fetched()), ([], set()))
        self.assertEqual(manager.load_manifest()["pack_pending"], self.manifest["pack_pending"])

    def test_adding_a_build_later_leaves_the_genome_still_to_come_alone(self):
        folder = self.root / "added"
        shutil.copytree(self.data, folder)
        manager = self.manager_of(folder)
        manager.setup(["hg38"], packs=manager.read_packs(["hg38"])[0])
        manifest = manager.load_manifest()
        self.assertEqual(set(manifest["pack_pending"]), {"genome.hg19", "genome.hg38", "liftover.hg19_hg38", "liftover.hg38_hg19"})
        self.assertEqual({item["build"] for name, item in manifest["pack_pending"].items() if name != "genome.hg19"}, {"hg38"})
        self.assertNotIn("hg19.windows.fa.gz", self.sources_fetched())

    def test_setup_from_the_sources_doesn_t_take_a_slice_for_a_genome(self):
        folder = self.root / "sources"
        shutil.copytree(self.data, folder)
        manager = self.manager_of(folder)
        self.assertEqual([item["artifact"] for item in manager.setup(["hg19"])], ["genome.hg19"])
        self.assertEqual(self.sources_fetched(), {"hg19.windows.fa.gz"})
        self.assert_whole(manager)
        self.assertNotIn("pack_pending", manager.load_manifest())


class BothBuilds(WithPack):
    def test_both_packs_share_what_isn_t_of_one_build_and_the_mapping_follows(self):
        manager = self.manager_of(self.root / "data")
        packs, _ = manager.read_packs(["hg19", "hg38"])
        manager.setup(["hg19", "hg38"], packs=packs)
        fetched = self.assets_fetched()
        self.assertEqual((fetched.count("proteins.sqlite.gz"), fetched.count("civic.sqlite.gz")), (1, 1))
        manifest = manager.load_manifest()
        self.assertEqual(set(manifest["pack_pending"]), {"genome.hg19", "genome.hg38", "liftover.hg19_hg38", "liftover.hg38_hg19"})
        installed, problems = manager.finish_packs()
        self.assertEqual((set(installed), problems), (set(manifest["pack_pending"]), {}))
        self.assertNotIn("pack_pending", manager.load_manifest())
        for build in ("hg19", "hg38"):
            self.assert_whole(manager, build)

    def test_another_build_s_genome_arriving_between_two_steps_is_used(self):
        from varshift import annotate

        manager = self.quick(["hg19", "hg38"])
        annotator = Annotator(self.store(manager.data_dir))
        expected = annotator.annotate_text("chr7-140453136-A-T", "hg19")[0]["variant"]["hg38"]["key"]
        manager.finish_packs()
        real, calls = annotate.lift, []

        def lift(*args):
            calls.append(args)
            if len(calls) == 1:
                raise OutsideSlice("chr7:140753336")
            return real(*args)

        with mock.patch.object(annotate, "lift", lift):
            record = annotator.annotate_text("chr7-140453136-A-T", "hg19")[0]
        self.assertEqual((record["variant"]["hg38"]["key"], len(calls)), (expected, 2))
        self.assertNotIn("other_build_outside_quick_start", record["flags"])

    def test_a_build_with_no_pack_is_built_from_its_sources(self):
        manager = self.manager_of(self.root / "data")
        self.handler.refused.add("pack-hg38.json")
        packs, problems = manager.read_packs(["hg19", "hg38"])
        self.assertEqual((set(packs), set(problems)), ({"hg19"}, {"hg38"}))
        manager.setup(["hg19", "hg38"], packs=packs)
        files = manager.load_manifest()["files"]
        self.assertEqual({name for name, entry in files.items() if "from_pack" in entry}, QUICK)
        self.assertNotIn("slice", files["genome.hg38"])
        self.assertIn("clinvar.hg38", files)


class FallingBack(WithPack):
    def setup_with(self, damaged: dict):
        self.handler.damaged.update(damaged)
        manager = self.manager_of(self.root / "data")
        manager.setup(["hg19"], packs=manager.read_packs(["hg19"])[0])
        return manager, manager.load_manifest()

    def test_a_damaged_file_is_fetched_once_more(self):
        _, manifest = self.setup_with({"civic.sqlite.gz": 1})
        self.assertEqual(self.assets_fetched().count("civic.sqlite.gz"), 2)
        self.assertEqual(manifest["files"]["civic"]["from_pack"], RELEASE)

    def test_a_file_damaged_twice_is_built_from_its_sources_and_the_rest_still_come_from_the_pack(self):
        manager, manifest = self.setup_with({"civic.sqlite.gz": 5})
        self.assertEqual(self.assets_fetched().count("civic.sqlite.gz"), 2, "once more, and no further")
        self.assertNotIn("from_pack", manifest["files"]["civic"])
        self.assertEqual({name for name, entry in manifest["files"].items() if "from_pack" in entry}, QUICK - {"civic"})
        self.assertEqual(self.sources_fetched(), GENES | {"civic_variants.tsv.gz", "civic_evidence.tsv.gz"})
        self.assertEqual([detail for _, _, detail in manager.verify()], ["ok"] * 7)

    def test_a_file_that_unpacks_to_something_else_counts_as_damaged(self):
        self.edit_pack(lambda p: p["files"]["civic"].update(sha256="0" * 64))
        _, manifest = self.setup_with({})
        self.assertEqual(self.assets_fetched().count("civic.sqlite.gz"), 2)
        self.assertNotIn("from_pack", manifest["files"]["civic"])

    def test_clinvar_from_its_sources_brings_the_whole_genome_it_is_built_with(self):
        manager, manifest = self.setup_with({"clinvar.hg19.sqlite.gz": 5})
        self.assertNotIn("from_pack", manifest["files"]["clinvar.hg19"])
        self.assertNotIn("pack_pending", manifest)
        self.assert_whole(manager)

    def test_a_quick_start_genome_that_can_t_be_had_means_the_whole_one_now(self):
        manager, manifest = self.setup_with({"hg19.slice.fa.gz": 5})
        self.assertNotIn("from_pack", manifest["files"]["genome.hg19"])
        self.assert_whole(manager)

    def test_a_file_that_unpacks_to_more_than_listed_is_stopped_early(self):
        """A small file can unpack to fill a disk, so it is not read on past the size listed."""
        packed, target = self.root / "x.gz", self.root / "x"
        with mock.patch.object(pack.gzip, "open", return_value=mock.MagicMock()) as opened:
            opened.return_value.__enter__.return_value.read.side_effect = [b"12345", b"67890", AssertionError("it read on")]
            with self.assertRaises(SetupError) as caught:
                pack._unpack(packed, target, {"asset": "x.gz", "size": 8, "sha256": "0" * 64}, None)
        self.assertIn("other than what is listed", str(caught.exception))
        self.assertFalse(target.exists())

    def test_a_full_disk_isn_t_a_reason_to_build_from_the_sources(self):
        from varshift.pipeline.fetch import NoSpace

        real = pack.fetch

        def fetch(fetcher, item, *rest):
            if item["database"] == "civic":
                raise NoSpace("not enough disk space")
            return real(fetcher, item, *rest)

        manager = self.manager_of(self.root / "data")
        packs = manager.read_packs(["hg19"])[0]
        with mock.patch.object(pack, "fetch", fetch), self.assertRaises(SetupError) as caught:
            manager.setup(["hg19"], packs=packs)
        self.assertIn("not enough disk space", str(caught.exception))
        self.assertLessEqual(self.sources_fetched(), GENES)

    def test_a_lost_quick_start_is_put_back_and_nobody_goes_back_to_it(self):
        manager, _ = self.setup_with({})
        (manager.data_dir / GENOME_DIR / "hg19.slice.fa").unlink()
        built = manager.setup(["hg19"], packs=manager.read_packs(["hg19"])[0])
        self.assertEqual([item["artifact"] for item in built], ["genome.hg19"])
        self.assertNotIn("history", manager.load_manifest()["files"]["genome.hg19"])

    def test_a_pack_without_a_database_has_that_one_built_here(self):
        self.edit_pack(lambda p: p["files"].pop("clinvar.hg19"))
        manager, manifest = self.setup_with({})
        self.assertNotIn("from_pack", manifest["files"]["clinvar.hg19"])
        self.assertEqual(manifest["files"]["civic"]["from_pack"], RELEASE)
        self.assert_whole(manager)

    def test_a_setup_that_was_cut_off_carries_on_from_the_pack(self):
        manager = self.manager_of(self.root / "data")
        packs = manager.read_packs(["hg19"])[0]
        with mock.patch.object(manager, "_install_packed", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            manager.setup(["hg19"], packs=packs)
        arrived = {path.name for path in (manager.data_dir / DOWNLOAD_DIR).glob(f"{pack.PREFIX}__*.gz")}
        self.assertIn(f"{pack.PREFIX}__hg19.slice.fa.gz", arrived)
        self.handler.requests.clear()
        manager.setup(["hg19"], packs=packs)
        self.assertNotIn("hg19.slice.fa.gz", self.assets_fetched(), "what arrived isn't fetched again")
        self.assertEqual({name for name, entry in manager.load_manifest()["files"].items() if "from_pack" in entry}, QUICK)
        self.assertEqual(list((manager.data_dir / DOWNLOAD_DIR).iterdir()), [])

    def test_ctrl_c_waits_for_a_file_being_unpacked_before_letting_go_of_the_folder(self):
        """A stopped unpacking removes its file. After the lock is let go, that could be the file of the next setup."""
        under_way, ended, lock_there = threading.Event(), [], []
        real = pack._unpack

        def unpack(packed, target, file, stop):
            if "slice" in target.name or under_way.is_set():
                return real(packed, target, file, stop)
            under_way.set()
            stop.wait(60)
            time.sleep(0.3)  # a slow computer
            lock_there.append((manager.data_dir / ".lock").exists())
            ended.append(target.name)
            return real(packed, target, file, stop)

        def ctrl_c(*_):
            self.assertTrue(under_way.wait(60))
            raise KeyboardInterrupt

        manager = self.manager_of(self.root / "data")
        packs = manager.read_packs(["hg19"])[0]
        with mock.patch.object(pack, "_unpack", unpack), mock.patch.object(manager, "_install_packed", ctrl_c), self.assertRaises(KeyboardInterrupt):
            manager.setup(["hg19"], packs=packs)
        self.assertEqual(len(ended), 1, "setup returned while a file was still being unpacked")
        self.assertEqual(lock_there, [True], "the lock was let go while a file was still being unpacked")

    def test_one_told_to_stop_before_it_unpacks_leaves_the_file_there_alone(self):
        """It may be the next setup's by now, when the stop came during a long download."""
        file = json.loads((self.www / "pack-hg19.json").read_text(encoding="utf-8"))["files"]["civic"]
        target, stop = self.root / "civic.sqlite", threading.Event()
        target.write_bytes(b"the next setup's")
        stop.set()
        with self.assertRaises(Stopped):
            pack._unpack(self.www / file["asset"], target, file, stop)
        self.assertEqual(target.read_bytes(), b"the next setup's")

    def test_ctrl_c_doesn_t_wait_long_for_a_silent_server(self):
        answer = threading.Event()
        self.addCleanup(answer.set)
        with mock.patch("varshift.pipeline.manager.AHEAD_STOP_WAIT", 0.2), self.assertRaises(KeyboardInterrupt), _Ahead() as ahead:
            ahead.submit("x", lambda stop: answer.wait(60))
            while not ahead._futures["x"].running():
                time.sleep(0.01)
            raise KeyboardInterrupt
        self.assertEqual(ahead.busy(), {"x"}, "it was left behind, to end with the program")

    def test_too_little_room_stops_before_anything_is_changed(self):
        from varshift.pipeline import fetch

        manager = self.manager_of(self.root / "data")
        packs = manager.read_packs(["hg19"])[0]
        with mock.patch.object(fetch.shutil, "disk_usage", return_value=mock.Mock(free=1000)), self.assertRaises(fetch.NoSpace):
            manager.setup(["hg19"], packs=packs)
        self.assertEqual(self.assets_fetched(), [])
        self.assertFalse((manager.data_dir / MANIFEST).exists())


class Finishing(WithPack):
    """The whole genome, after a quick start."""

    def setUp(self):
        super().setUp()
        self.manager = self.quick()
        self.data = self.manager.data_dir

    def run_background(self) -> int:
        with mock.patch.object(background, "lower_priority"), mock.patch.object(background, "is_windows_mount", return_value=False):
            return background.run_background(self.data, self.manager)

    def events(self) -> list[dict]:
        return updates._read_events(self.data)

    def test_the_whole_genome_replaces_the_slice(self):
        self.assertEqual(self.manager.finish_packs(), (["genome.hg19"], {}))
        self.assertEqual(self.assets_fetched(), ["hg19.fa.fai.gz", "hg19.fa.gz"], "the small one first, so nothing is left to download while the genome is unpacked")
        self.assert_whole(self.manager)
        self.assertEqual(self.manager.load_manifest()["files"]["genome.hg19"]["from_pack"], RELEASE)
        self.assertEqual(self.manager.finish_packs(), ([], {}), "nothing is left to do")

    def test_the_switch_is_one_write_of_the_manifest(self):
        saved = []
        real = self.manager._save_manifest
        with mock.patch.object(self.manager, "_save_manifest", side_effect=lambda manifest: saved.append(json.loads(json.dumps(manifest))) or real(manifest)):
            self.manager.finish_packs()
        self.assertTrue(saved)
        for manifest in saved:
            self.assertEqual("slice" in manifest["files"]["genome.hg19"], "genome.hg19" in manifest.get("pack_pending", {}))

    def test_a_store_opened_before_the_switch_answers_after_it(self):
        opened = self.store(self.data)
        annotator = Annotator(opened)
        braf = answer(annotator, "BRAF V600E")
        with self.assertRaises(OutsideSlice):
            annotator.annotate_text(outside_text(), "hg19")
        self.manager.finish_packs()
        with mock.patch.object(store, "LOOK_AGAIN", 0):
            record = annotator.annotate_text(outside_text(), "hg19")[0]
        contig, position, ref, alt = OUTSIDE
        self.assertEqual(record["variant"]["hg19"]["key"], f"{contig}-{position}-{ref}-{alt}")
        self.assertFalse(opened.genome("hg19").slice)
        self.assertEqual(answer(annotator, "BRAF V600E"), braf)
        # Nothing has the slice open any more, so the next clean-up takes what this one had to leave.
        self.manager._sweep(self.manager.load_manifest())
        self.assert_whole(self.manager)

    def test_a_vcf_under_way_moves_on_to_the_whole_genome(self):
        contig, position, ref, alt = OUTSIDE
        path = self.root / "two.vcf"
        path.write_text(
            "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n" + f"{contig}\t{position}\t.\t{ref}\t{alt}\t.\t.\t.\n" * 2, encoding="utf-8"
        )
        rows = []

        def write(record, prefix):
            rows.append(record)
            if len(rows) == 1:
                self.manager.finish_packs()

        with mock.patch.object(store, "LOOK_AGAIN", 0):
            counts = annotate_vcf(Annotator(self.store(self.data)), path, mock.Mock(write=write), "hg19")
        self.assertIn("outside the quick-start genome", rows[0]["error"])
        self.assertNotIn("error", rows[1])
        self.assertEqual((counts["outside_the_quick_start"], counts["annotated"]), (1, 1))

    def test_a_store_that_never_opened_its_slice_isn_t_stopped_by_its_removal(self):
        opened = self.store(self.data)
        self.manager.finish_packs()
        self.assertFalse(opened.genome("hg19").slice)

    def test_a_session_isn_t_told_that_the_genome_is_for_next_time(self):
        opened = DataStore(self.data)
        term = ScriptedTerminal(["BRAF V600E", "", "n"])
        session = Session(lambda: opened, term, self.root, build="hg19")
        real = session._note_new_data
        with mock.patch.object(session, "_note_new_data", side_effect=lambda: self.manager.finish_packs() and real()):
            session.run()
        self.assertNotIn("next session", term.output)

    def test_the_background_run_finishes_it_and_the_next_run_says_so_once(self):
        with mock.patch.object(self.manager, "update") as update:
            self.assertEqual(self.run_background(), 0)
        update.assert_not_called()
        self.assert_whole(self.manager)
        self.assertEqual([event["kind"] for event in self.events()], ["finished"])
        manifest = self.manager.load_manifest()
        lines = updates.notice_lines(self.data, manifest)
        self.assertIn("The full hg19 genome has arrived, so every position can be annotated now.", lines)
        self.assertNotIn("The full hg19 genome has arrived, so every position can be annotated now.", updates.notice_lines(self.data, manifest))
        self.assertIn("the full hg19 genome", "\n".join(updates.event_lines(self.data)))

    def test_with_updates_off_what_became_of_the_genome_is_still_told_and_nothing_else(self):
        save_setting("updates", "off")
        updates.record_events(self.data, [{"kind": "failed", "time": "2026-12-01T10:00:00Z", "artifact": "civic", "title": "CIViC", "reason": "no answer"}])
        self.handler.refused.add("hg19.fa.gz")
        self.assertEqual(self.run_background(), 1)
        manifest = self.manager.load_manifest()
        self.assertEqual([line[:51] for line in updates.notice_lines(self.data, manifest)], ["The full hg19 genome could not be downloaded in the"])
        self.handler.refused.clear()
        self.assertEqual(self.run_background(), 0)
        told = [updates.notice_lines(self.data, self.manager.load_manifest()) for _ in range(2)]
        self.assertEqual(told, [["The full hg19 genome has arrived, so every position can be annotated now."], []])
        self.assertEqual([event["title"] for event in self.events() if not event.get("seen")], ["CIViC"], "kept for when updates are on again")

    def test_a_run_cut_short_is_told_once_and_the_next_one_finishes(self):
        self.handler.refused.add("hg19.fa.gz")
        with mock.patch.object(self.manager, "update", return_value=[]):
            self.assertEqual(self.run_background(), 1)
            self.assertEqual(self.run_background(), 1)
        manifest = self.manager.load_manifest()
        self.assertIn("genome.hg19", manifest["pack_pending"])
        self.assertIs(manifest["files"]["genome.hg19"]["slice"], True)
        self.assertEqual(self.sources_fetched(), set(), "a server that is only away for now isn't a reason to start over elsewhere")
        self.assertEqual([event["kind"] for event in self.events()], ["failed"])
        told = updates.notice_lines(self.data, manifest)
        self.assertRegex(told[0], r"^The full hg19 genome could not be downloaded in the background: .*varshift setup from=sources")
        with contextlib.closing(DataStore(self.data)) as opened:
            self.assertIn("BRAF", json.dumps(answer(Annotator(opened), "BRAF V600E")), "the quick start works on")
        self.handler.refused.clear()
        self.assertEqual(self.run_background(), 0)
        self.assert_whole(self.manager)

    def test_a_download_left_part_way_is_kept_by_other_clean_ups(self):
        partial = self.data / DOWNLOAD_DIR / f"{pack.PREFIX}__hg19.fa.gz.part"
        partial.write_bytes(b"\x1f\x8b")
        self.manager._cleanup_downloads([])
        self.assertTrue(partial.exists())
        self.manager.finish_packs()
        self.assertEqual(list((self.data / DOWNLOAD_DIR).iterdir()), [])

    def test_when_it_fails_updates_go_on_except_those_that_need_the_genome(self):
        shutil.rmtree(self.data)

        def older(p):
            for name, source in (("clinvar.hg19", "clinvar_hg19"), ("civic", "civic_variants")):
                p["files"][name]["entry"]["sources"] = {source: {"url": f"{self.base}/an-older-release", "etag": '"older"', "last_modified": ""}}

        self.edit_pack(older)
        self.assertEqual(self.quick().load_manifest()["files"]["civic"]["sources"]["civic_variants"]["etag"], '"older"')
        self.handler.refused.add("hg19.fa.gz")
        self.assertEqual(self.run_background(), 1)
        report = json.loads(max((self.data / "reports").glob("update-*.json")).read_text(encoding="utf-8"))
        actions = {item["artifact"]: (item["action"], item["detail"]) for item in report["items"]}
        self.assertEqual(actions["clinvar.hg19"][0], "held")
        self.assertIn("the full hg19 genome", actions["clinvar.hg19"][1])
        self.assertEqual(actions["civic"][0], "updated")
        self.assertNotIn("clinvar.hg19", updates.recent_failures(self.data), "waiting isn't failing")

    def test_updates_turned_off_still_get_the_genome_and_nothing_else(self):
        save_setting("updates", "off")
        self.handler.refused.add("hg19.fa.gz")
        with mock.patch.object(self.manager, "update") as update:
            self.run_background()
        update.assert_not_called()

    def test_a_genome_damaged_twice_or_no_longer_published_comes_from_its_source(self):
        for label, prepare in (
            ("damaged", lambda: self.handler.damaged.update({"hg19.fa.gz": 5})),
            ("the pack is gone", lambda: self.edit_pack(lambda p: p.update(data_schema=99))),
        ):
            with self.subTest(label):
                shutil.rmtree(self.data)
                self.quick()
                prepare()
                self.assertEqual(self.manager.finish_packs(), (["genome.hg19"], {}))
                self.assertIn("hg19.windows.fa.gz", self.sources_fetched())
                self.assertNotIn("from_pack", self.manager.load_manifest()["files"]["genome.hg19"])
                self.assert_whole(self.manager)

    def test_how_far_it_has_got_is_saved_while_it_runs_and_gone_after(self):
        seen = []
        real = quickstart.save_progress
        with mock.patch.object(quickstart, "save_progress", side_effect=lambda *a, **k: seen.append(a[1:3]) or real(*a, **k)):
            self.manager.finish_packs()
        size = self.manager.read_packs(["hg19"])[0]["hg19"]["files"]["genome.hg19"]
        self.assertTrue(seen)
        self.assertEqual({total for _, total in seen}, {size["size_gz"] + size["index"]["size_gz"]})
        self.assertFalse(quickstart.progress_path(self.data).exists())

    def test_a_run_that_failed_says_how_far_it_got_and_not_that_it_is_under_way(self):
        size = self.manager.load_manifest()["pack_pending"]["genome.hg19"]["size"]
        quickstart.save_progress(self.data, size * 49 // 100 + 1, size, 10)
        self.assertTrue(quickstart.under_way(self.data))
        self.handler.refused.add("pack-hg19.json")
        installed, problems = self.manager.finish_packs()
        self.assertEqual((installed, list(problems)), ([], ["genome.hg19"]))
        self.assertIn("HTTP 503", problems["genome.hg19"])
        self.assertIn("not here yet (49% downloaded). It carries on after your next run", quickstart.follows(self.data, self.manager.load_manifest()))

    def test_too_little_room_leaves_the_quick_start_as_it_was(self):
        from varshift.pipeline import fetch

        with mock.patch.object(fetch.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            installed, problems = self.manager.finish_packs()
        self.assertEqual(installed, [])
        self.assertIn("not enough disk space", problems["genome.hg19"])
        self.assertEqual((self.assets_fetched(), self.sources_fetched()), ([], set()))
        self.assertIn("genome.hg19", self.manager.load_manifest()["pack_pending"])

    def test_room_is_looked_for_to_unpack_it_as_well(self):
        from varshift.pipeline import fetch, manager

        item = self.manager.read_packs(["hg19"])[0]["hg19"]["files"]["genome.hg19"]
        enough = pack.packed_size(item) + pack.disk_size(item) + manager.PACK_MARGIN
        with mock.patch.object(fetch.shutil, "disk_usage", return_value=mock.Mock(free=enough - 1)):
            self.assertIn("not enough disk space", self.manager.finish_packs()[1]["genome.hg19"])
            self.assertEqual(self.assets_fetched(), [])
        with mock.patch.object(fetch.shutil, "disk_usage", return_value=mock.Mock(free=enough)):
            self.assertEqual(self.manager.finish_packs(), (["genome.hg19"], {}))

    def test_a_command_that_has_to_wait_for_the_genome_is_told_how_long(self):
        from varshift.pipeline.lock import DataLock, LockHeld

        with DataLock(self.data / ".lock"):
            with self.assertRaises(LockHeld) as caught:
                self.manager.add("hotspots")
            self.assertNotIn("genome", str(caught.exception), "it may be another setup or update")
            quickstart.save_progress(self.data, 63, 100, 0.1)
            with self.assertRaises(LockHeld) as caught:
                self.manager.add("hotspots")
        self.assertEqual(str(caught.exception), "The full genome is downloading in the background (63%, about 6 min left). This can start once that is done.")
        self.assertFalse((self.data / ".lock").exists(), "the lock is let go again")

    def test_a_second_run_at_once_gives_way(self):
        from varshift.pipeline.lock import DataLock

        with DataLock(self.data / ".lock"):
            self.assertEqual(self.run_background(), 0)
        self.assertEqual((self.assets_fetched(), self.events()), ([], []))

    def test_a_database_built_with_the_genome_says_what_it_is_waiting_for(self):
        with self.assertRaises(SetupError) as caught:
            self.manager._genome_for("hg19")
        self.assertIn("needs the full hg19 genome", str(caught.exception))


class Progress(unittest.TestCase):
    """What a quick-start genome says of the whole one."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        (self.data / DOWNLOAD_DIR).mkdir()
        self.manifest = {"files": {}, "pack_pending": {"genome.hg19": {"build": "hg19", "release": RELEASE, "size": 1000 * 1024**2}}}

    def save(self, done, ago=0.0, per_second=None):
        with mock.patch.object(quickstart.time, "time", return_value=time.time() - ago):
            quickstart.save_progress(self.data, done * 1024**2, 1000 * 1024**2, per_second and per_second * 1024**2)

    def test_a_download_under_way(self):
        self.save(630, per_second=1)
        self.assertEqual(quickstart.follows(self.data, self.manifest), "The full genome is downloading in the background (63%, about 6 min left).")
        self.save(0)
        self.assertEqual(quickstart.follows(self.data, self.manifest), "The full genome is downloading in the background (0%).")

    def test_one_that_has_downloaded_is_being_unpacked(self):
        self.save(1000, per_second=1)
        self.assertEqual(quickstart.follows(self.data, self.manifest), "The full genome has downloaded and is being unpacked.")

    def test_a_download_that_stopped(self):
        self.save(630, ago=3600, per_second=1)
        self.assertEqual(
            quickstart.follows(self.data, self.manifest),
            "The full genome is not here yet (63% downloaded). It carries on after your next run, or now with: varshift update",
        )

    def test_one_not_started_and_a_damaged_record(self):
        expected = "The full genome is not here yet. It downloads after your next run, or now with: varshift update"
        self.assertEqual(quickstart.follows(self.data, self.manifest), expected)
        for text in ("", "[]", '{"at": "noon"}', '{"at": 1, "done": null, "total": 0}'):
            quickstart.progress_path(self.data).write_text(text, encoding="utf-8")
            self.assertEqual(quickstart.follows(self.data, self.manifest), expected, text)

    def test_a_slice_with_nothing_to_follow_says_how_to_get_the_rest(self):
        self.assertEqual(quickstart.follows(self.data, {"files": {}}), "To get the full genome: varshift setup")

    def test_a_download_is_saved_every_ten_seconds_with_its_speed(self):
        clock = [0.0]
        shown = pack.Saved(self.data, 1000, clock=lambda: clock[0], ticking=False)
        with mock.patch.object(quickstart, "save_progress") as save, shown:
            step = shown.step("hg19.fa.gz", 900)
            for clock[0], done in ((1.0, 50), (5.0, 100), (11.0, 220), (15.0, 300), (22.0, 440)):
                step.advance(done)
                shown.tick()
        calls = [call.args[1:] for call in save.call_args_list]
        self.assertEqual(calls[0][:2], (50, 1000))
        self.assertEqual([call[:2] for call in calls[1:]], [(220, 1000), (440, 1000)])
        self.assertAlmostEqual(calls[2][2], 20.0)

    def test_unpacking_doesn_t_count_as_downloading(self):
        shown = pack.Saved(self.data, 1000, clock=lambda: 0.0, ticking=False)
        with mock.patch.object(quickstart, "save_progress") as save, shown:
            shown.step("hg19.fa.gz", 900).advance(300)
            shown.step("unpacking hg19.fa", 3000, unit="input").advance(500)
            shown._noted = None
            shown.tick()
        self.assertEqual(save.call_args.args[1:3], (300, 1000))


class Starting(WithPack):
    """What starts the background run that fetches the whole genome."""

    def setUp(self):
        super().setUp()
        self.data = self.root / "data"
        self.data.mkdir()
        self.write()

    def write(self, **extra):
        pending = {"genome.hg19": {"build": "hg19", "release": RELEASE, "size": 5}}
        (self.data / MANIFEST).write_text(json.dumps({"schema": 1, "builds": ["hg19"], "files": {}, "pack_pending": pending, **extra}), encoding="utf-8")

    def start(self, function=updates.update_in_background):
        with mock.patch.object(updates, "_start_detached", return_value=True) as started:
            return function(self.data), started.call_args_list

    def test_a_genome_still_to_come_starts_it_whatever_updates_says(self):
        """It is the rest of a setup, which the person agreed to, and not an update."""
        for setting in ("on", "check", "off"):
            with self.subTest(setting):
                (self.data / updates.UPDATE_STARTED_FILE).unlink(missing_ok=True)
                save_setting("updates", setting)
                result, calls = self.start()
                self.assertTrue(result)
                self.assertEqual(calls[0].args[0][-3:], ["update", "background", f"data={self.data}"])

    def test_one_that_was_cut_off_is_started_again_within_minutes_not_an_hour(self):
        self.assertTrue(self.start()[0])
        self.assertFalse(self.start()[0])
        marker = self.data / updates.UPDATE_STARTED_FILE
        past = marker.stat().st_mtime - 11 * 60
        os.utime(marker, (past, past))
        self.assertTrue(self.start()[0])

    def test_one_under_way_is_left_alone_and_can_start_again_as_soon_as_it_stops(self):
        quickstart.save_progress(self.data, 1, 5)
        self.assertFalse(self.start()[0])
        quickstart.stop_progress(self.data)
        self.assertTrue(self.start()[0], "the start that wasn't needed doesn't count as one")

    def test_one_that_can_t_start_isn_t_said_to_be_under_way(self):
        for earlier in (None, 2):
            with self.subTest(earlier=earlier), mock.patch.object(updates, "_start_detached", return_value=False):
                if earlier:
                    quickstart.save_progress(self.data, earlier, 5, at=0.0)
                self.assertFalse(updates.finish_in_background(self.data))
                self.assertFalse(quickstart.under_way(self.data))
                note = quickstart.read_progress(self.data)
                self.assertEqual(note and note["done"], earlier, "how far an earlier one got is kept")

    def test_not_for_the_demo_data(self):
        self.write(demo=True)
        self.assertFalse(self.start()[0])

    def test_right_after_setup_it_starts_at_once(self):
        self.assertTrue(self.start()[0])
        result, calls = self.start(updates.finish_in_background)
        self.assertTrue(result, "setup doesn't wait for the last start to be long ago")
        self.assertEqual(len(calls), 1)
        self.assertIn("(0%)", quickstart.follows(self.data, json.loads((self.data / MANIFEST).read_text(encoding="utf-8"))))

    def test_a_manifest_with_a_damaged_record_of_it_is_caught(self):
        self.write(pack_pending=["genome.hg19"])
        with self.assertRaises(VarShiftError) as caught:
            store.read_manifest(self.data / MANIFEST)
        self.assertIn("pack_pending", str(caught.exception))


class Commands(WithPack):
    """varshift setup, status, doctor and update, with the real manager and a local server for GitHub."""

    def setUp(self):
        super().setUp()
        self.data = self.root / "data"
        self.started = []

    def run_cli(self, *words, answers=(), tty=True):
        shown, asked, replies = io.StringIO(), [], list(answers)
        stdin = mock.Mock()
        stdin.isatty.return_value = tty

        def reply(prompt=""):
            asked.append(prompt.strip())
            return replies.pop(0)

        with (
            mock.patch.object(cli, "is_windows_mount", return_value=False),
            mock.patch("varshift.pipeline.manager.DataManager", self.manager_of),
            mock.patch.object(updates, "_start_detached", side_effect=lambda words: self.started.append(words) or True),
            mock.patch.object(cli, "_selftest", side_effect=lambda values: print("known variants passed") or 0),
            mock.patch.object(cli.sys, "stdin", stdin),
            mock.patch("builtins.input", side_effect=reply),
            contextlib.redirect_stdout(shown),
            contextlib.redirect_stderr(shown),
        ):
            code = cli.main([*words, f"data={self.data}"])
        self.assertEqual(replies, [], f"every answer is asked for; asked: {asked}")
        return code, shown.getvalue(), asked

    def sizes(self):
        files = json.loads((SHARED / "hg19" / "pack-hg19.json").read_text(encoding="ascii"))["files"].values()
        total = {part: sum(a["size_gz"] for item in files if item["part"] == part and "liftover" not in item["database"] for a in (item, item.get("index")) if a) for part in ("quick", "rest")}
        return cli._size_text(total["quick"]), cli._size_text(total["rest"])

    def from_pack(self) -> set[str]:
        return {name for name, entry in json.loads((self.data / MANIFEST).read_text(encoding="utf-8"))["files"].items() if "from_pack" in entry}

    def test_one_question_with_the_real_sizes(self):
        code, shown, asked = self.run_cli("setup", "build=hg19", answers=["", ""])
        quick, rest = self.sizes()
        self.assertEqual(code, 0, shown)
        self.assertEqual(asked[-1], f"Download ready-built hg19 data from GitHub: {quick} to start, then {rest} in the background? [Y/n]")
        self.assertEqual(self.from_pack(), QUICK)
        self.assertIn(f"Ready: you can annotate now. The rest of the genome ({rest}) is downloading in the background; varshift status shows how far it has got.", shown)
        self.assertLess(shown.index("known variants passed"), shown.index("Ready:"))
        self.assertEqual([words[-3:] for words in self.started], [["update", "background", f"data={self.data}"]])

    def test_saying_no_offers_the_original_servers_and_enter_changes_nothing(self):
        code, shown, asked = self.run_cli("setup", "build=hg19", answers=["", "n", ""])
        self.assertEqual(code, 1)
        self.assertRegex(asked[-1], r"^Build it here from the original servers instead\? yes or no: \[no\]")
        self.assertIn("about 1.7 GB", shown)
        self.assertIn("Nothing was changed", shown)
        self.assertFalse((self.data / MANIFEST).exists())
        code, shown, _ = self.run_cli("setup", "build=hg19", answers=["", "n", "yes"])
        self.assertEqual(code, 0, shown)
        self.assertEqual((self.from_pack(), self.started), (set(), []))

    def test_from_answers_the_question(self):
        code, shown, asked = self.run_cli("setup", "build=hg19", "from=sources", answers=["", "yes"])
        self.assertEqual(code, 0, shown)
        self.assertEqual(asked[-1], "Start? yes or no: [yes]")
        self.assertEqual(self.from_pack(), set())
        self.assertFalse([path for _, path in self.handler.requests if "pack-" in path], "GitHub isn't even asked")
        shutil.rmtree(self.data)
        code, shown, asked = self.run_cli("setup", "build=hg19", "from=pack", answers=[""])
        self.assertEqual(code, 0, shown)
        self.assertEqual(self.from_pack(), QUICK)

    def test_words_that_don_t_go_together(self):
        code, shown, _ = self.run_cli("setup", "build=hg19", "from=github", "yes")
        self.assertEqual(code, 1)
        self.assertIn("from= takes pack or sources, not 'github'", shown)
        code, shown, _ = self.run_cli("setup", "build=hg19", "from=pack", "rebuild", "yes")
        self.assertEqual(code, 1)
        self.assertIn("rebuild builds every database here from its sources", shown)
        self.assertFalse(self.data.exists())

    def test_scripts_get_the_pack_without_a_question(self):
        code, shown, asked = self.run_cli("setup", "build=hg19", tty=False)
        self.assertEqual((code, asked), (0, []), shown)
        self.assertEqual(self.from_pack(), QUICK)

    def test_a_pack_that_can_t_be_used_is_explained_and_the_sources_used(self):
        for label, prepare, reason in (
            ("another layout", lambda: self.edit_pack(lambda p: p.update(data_schema=99)), "data layout 99"),
            ("GitHub is down", lambda: self.handler.refused.add("pack-hg19.json"), "HTTP 503"),
        ):
            with self.subTest(label):
                shutil.rmtree(self.data, ignore_errors=True)
                prepare()
                code, shown, _ = self.run_cli("setup", "build=hg19", "yes")
                self.assertEqual(code, 0, shown)
                self.assertRegex(shown, rf"No ready-built hg19 data: .*{reason}.*\nhg19 is built here from the original servers instead\.")
                self.assertEqual((self.from_pack(), self.started), (set(), []))

    def test_an_advanced_database_built_with_the_genome_has_it_first(self):
        found = []

        def add(manager, name, options):
            found.append((name, "slice" in manager.load_manifest()["files"]["genome.hg19"]))

        with mock.patch.object(DataManager, "add", add):
            code, shown, _ = self.run_cli("setup", "build=hg19", "with=dbsnp", "yes")
        self.assertEqual((code, found), (0, [("dbsnp", False)]), shown)
        self.assertEqual(self.started, [], "nothing is left for the background")
        shutil.rmtree(self.data)
        found.clear()
        with mock.patch.object(DataManager, "add", add):
            self.run_cli("setup", "build=hg19", "with=hotspots", "yes")
        self.assertEqual(found, [("hotspots", True)], "one that doesn't need it doesn't wait for it")
        self.assertEqual(len(self.started), 1)

    def test_when_the_background_run_won_t_start_the_message_says_so(self):
        with mock.patch.object(updates, "finish_in_background", return_value=False), mock.patch.object(cli, "finish_in_background", return_value=False):
            _, shown, _ = self.run_cli("setup", "build=hg19", "yes")
        self.assertRegex(shown, r"Ready: you can annotate now\. The rest of the genome \(.*\) downloads after your next run, or now with: varshift update")

    def test_setup_again_asks_only_about_what_is_missing(self):
        self.run_cli("setup", "build=hg19", "yes")
        _, rest = self.sizes()
        code, shown, asked = self.run_cli("setup", "build=hg19", answers=["", ""])
        self.assertEqual((code, asked[-1]), (0, f"Download ready-built hg19 data from GitHub: {rest} in the background? [Y/n]"), shown)
        self.manager_of(self.data).finish_packs()
        self.handler.requests.clear()
        code, _, asked = self.run_cli("setup", "build=hg19", answers=["", ""])
        self.assertEqual((code, asked[-1]), (0, "Start? yes or no: [yes]"))
        self.assertEqual(self.handler.requests, [], "nothing is missing, so no server is asked")

    def test_what_the_pack_leaves_out_is_named_before_the_question(self):
        _, shown, _ = self.run_cli("setup", "build=hg19", answers=["", ""])
        self.assertRegex(shown, r"(?m)^  Built here .*, from the original servers$")
        self.assertRegex(shown, r"(?m)^  Disk       \S+ MB more, once everything is here$")

    def test_status_and_doctor_say_what_is_here_and_what_is_coming(self):
        self.run_cli("setup", "build=hg19", "yes")
        _, shown, _ = self.run_cli("status")
        self.assertRegex(shown, r"(?m)^Genome +hg19 quick start: genes and ClinVar positions\. The full genome is downloading in the background \(0%\)\.$")
        code, shown, _ = self.run_cli("doctor")
        self.assertRegex(shown, r"(?m)^Not yet  The full hg19 genome: only the quick start is here, which covers genes and ClinVar positions\. The full genome is downloading")
        self.manager_of(self.data).finish_packs()
        self.assertNotIn("quick start", self.run_cli("status")[1] + self.run_cli("doctor")[1])

    def test_update_by_hand_finishes_the_genome_first(self):
        self.run_cli("setup", "build=hg19", "yes")
        with mock.patch.object(DataManager, "update", return_value=[]):
            _, shown, _ = self.run_cli("update", "check")
            self.assertIn("slice", self.manager_of(self.data).load_manifest()["files"]["genome.hg19"], "a check changes nothing")
            code, shown, _ = self.run_cli("update", "yes")
        self.assertEqual(code, 0)
        self.assertIn("The full hg19 genome is here now", shown)
        self.assertNotIn("still to come", shown)
        self.assert_whole(self.manager_of(self.data))

    def test_update_by_hand_that_can_t_have_the_genome_says_why_and_fails(self):
        self.run_cli("setup", "build=hg19", "yes")
        self.handler.refused.add("pack-hg19.json")
        with mock.patch.object(DataManager, "update", return_value=[]):
            code, shown, _ = self.run_cli("update", "yes")
        self.assertEqual(code, 1)
        self.assertRegex(shown, r"The full hg19 genome is still to come: .*HTTP 503")

    def test_the_sizes_are_those_of_the_files(self):
        manager = self.manager_of(self.data)
        packs = manager.read_packs(["hg19"])[0]
        listed = packs["hg19"]["files"]
        needs = manager.pack_needs(["hg19"], packs)
        kept = [item for key, item in listed.items() if key != "genome.hg19.slice" and "liftover" not in key]
        self.assertEqual(needs.disk, sum(pack.disk_size(item) for item in kept), "the whole genome takes the slice's place")
        self.assertEqual(needs.later, pack.packed_size(listed["genome.hg19"]))
        self.assertEqual(len(needs.built_here), 1, needs.built_here)

    def test_a_variant_outside_says_how_far_the_genome_has_got(self):
        self.run_cli("setup", "build=hg19", "yes")
        quickstart.save_progress(self.data, 63, 100, 0.1)
        code, shown, _ = self.run_cli("annotate", outside_text(), "build=hg19")
        contig, position, _, _ = OUTSIDE
        self.assertEqual(code, 1)
        self.assertIn(
            f"error: {contig}:{position} is outside the quick-start genome, which covers genes and ClinVar positions. "
            "The full genome is downloading in the background (63%, about 6 min left).",
            shown,
        )

    def test_a_vcf_is_warned_about_before_it_starts_and_its_rows_don_t_go_stale(self):
        self.run_cli("setup", "build=hg19", "yes")
        contig, position, ref, alt = OUTSIDE
        path = self.root / "one.vcf"
        path.write_text(f"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n{contig}\t{position}\t.\t{ref}\t{alt}\t.\t.\t.\n", encoding="utf-8")
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        out = self.root / "one.jsonl"
        with self.assertLogs("varshift", "WARNING") as logs:
            code, shown, _ = self.run_cli("annotate", str(path), "build=hg19", f"out={out}")
        self.assertEqual(code, 0, shown)
        self.assertRegex(logs.output[0], "only the quick-start hg19 genome is here.*Positions outside genes and ClinVar.*The full genome is downloading in the background")
        self.assertIn("outside the quick start: 1", shown)
        error = json.loads(out.read_text(encoding="utf-8").splitlines()[0])["error"]
        self.assertEqual(
            error, f"{contig}:{position} is outside the quick-start genome, which covers genes and ClinVar positions; annotate it again once the full genome is here"
        )


if __name__ == "__main__":
    unittest.main()
