"""Damaged, unusual and hostile input: each case gets a plain message, never a traceback or lost work."""

import contextlib
import gzip
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_integration import DEMO, WithData, isolate_settings
from varshift import cli
from varshift.commandline import parse
from varshift.config import load_settings
from varshift.errors import DataError, InputError, ReferenceMismatch, ResolveError
from varshift.pipeline.manager import DataManager
from varshift.store import MANIFEST, DataStore
from varshift.updates import read_status
from varshift.vcf import VcfReader

HEADER = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
RECORD = "7\t140453136\t.\tA\tT\t.\tPASS\t.\n"


def run_cli(*args):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(list(args))
    return code, stdout.getvalue(), stderr.getvalue()


class WithFolder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)


class VcfFiles(WithFolder):
    def read(self, path):
        with VcfReader(path) as reader:
            return list(reader.records())

    def test_a_byte_order_mark_is_ignored(self):
        path = self.root / "bom.vcf"
        path.write_text("\ufeff" + HEADER + RECORD, encoding="utf-8")
        self.assertEqual(len(self.read(path)), 1)

    def test_a_byte_order_mark_in_a_gzip_file_is_ignored(self):
        path = self.root / "bom.vcf.gz"
        path.write_bytes(gzip.compress(("\ufeff" + HEADER + RECORD).encode("utf-8")))
        self.assertEqual(len(self.read(path)), 1)

    def test_a_cut_short_gzip_file_says_so(self):
        path = self.root / "cut.vcf.gz"
        path.write_bytes(gzip.compress((HEADER + RECORD * 2000).encode())[:-40])
        with self.assertRaises(InputError) as caught:
            self.read(path)
        self.assertIn("ends early", str(caught.exception))

    def test_a_damaged_gzip_file_says_so(self):
        path = self.root / "damaged.vcf.gz"
        path.write_bytes(b"\x1f\x8b\x08\x00" + b"\x00" * 6 + b"not compressed data " * 50)
        with self.assertRaises(InputError) as caught:
            self.read(path)
        self.assertIn("damaged", str(caught.exception))

    def test_a_position_in_unusual_digits_is_refused_plainly(self):
        path = self.root / "digits.vcf"
        path.write_text(HEADER + "7\t14\u00b2\t.\tA\tT\t.\tPASS\t.\n", encoding="utf-8")
        with self.assertRaises(InputError):
            self.read(path)

    def test_a_negative_position_is_named(self):
        path = self.root / "negative.vcf"
        path.write_text(HEADER + "7\t-5\t.\tA\tT\t.\tPASS\t.\n", encoding="utf-8")
        with self.assertRaises(InputError) as caught:
            self.read(path)
        self.assertIn("'-5'", str(caught.exception))
        self.assertIn("whole number", str(caught.exception))


GOOD_MANIFEST = {"schema": 1, "builds": ["hg19"], "files": {"clinvar.hg19": {"kind": "clinvar", "files": {}}}}


def damaged(change):
    manifest = json.loads(json.dumps(GOOD_MANIFEST))
    change(manifest)
    return json.dumps(manifest)


DAMAGED = {
    "empty": "",
    "not JSON": "{",
    "a list": "[]",
    "null": "null",
    "files as a list": json.dumps({"schema": 1, "files": []}),
    "an empty entry": damaged(lambda m: m["files"].__setitem__("clinvar.hg19", None)),
    "history as text": damaged(lambda m: m["files"]["clinvar.hg19"].__setitem__("history", "x")),
    "prepared as a list": damaged(lambda m: m.__setitem__("prepared", ["x"])),
    "rolled back as text": damaged(lambda m: m.__setitem__("rolled_back", {"clinvar.hg19": "yesterday"})),
    "updates as a table": damaged(lambda m: m.__setitem__("updates", {"a": 1})),
}


class DamagedManifest(WithFolder):
    def write(self, text):
        (self.root / MANIFEST).write_text(text, encoding="utf-8")

    def test_the_store_says_the_manifest_is_damaged(self):
        for name, text in DAMAGED.items():
            with self.subTest(name):
                self.write(text)
                with self.assertRaises(DataError) as caught:
                    DataStore(self.root)
                self.assertIn("damaged", str(caught.exception))
                self.assertIn(MANIFEST, str(caught.exception))

    def test_the_manager_says_the_same(self):
        for name, text in DAMAGED.items():
            with self.subTest(name):
                self.write(text)
                with self.assertRaises(DataError) as caught:
                    DataManager(self.root).load_manifest()
                self.assertIn("damaged", str(caught.exception))

    def test_a_good_manifest_still_loads(self):
        self.write(json.dumps(GOOD_MANIFEST))
        self.assertEqual(DataManager(self.root).load_manifest()["builds"], ["hg19"])

    def test_the_commands_say_so_without_a_traceback(self):
        isolate_settings(self)
        self.write("[]")
        for command in (["status"], ["doctor"], ["rollback"], ["update", "check"], ["annotate", "BRAF V600E"]):
            with self.subTest(command[0]):
                code, _, err = run_cli(*command, f"data={self.root}")
                self.assertEqual(code, 1)
                self.assertIn("damaged", err)


class DamagedStatusAndSettings(WithFolder):
    def test_a_status_file_that_isnt_a_table_reads_as_nothing(self):
        for text in ("[]", "null", "5", '"x"'):
            with self.subTest(text):
                (self.root / "update_status.json").write_text(text, encoding="utf-8")
                self.assertEqual(read_status(self.root), {})

    def test_status_items_that_arent_a_list_read_as_none(self):
        (self.root / "update_status.json").write_text('{"items": "x"}', encoding="utf-8")
        self.assertEqual(read_status(self.root).get("items"), [])

    def test_settings_that_arent_a_table_read_as_none(self):
        isolate_settings(self)
        target = Path(os.environ["XDG_CONFIG_HOME"]) / "varshift" / "config.json"
        target.parent.mkdir(parents=True)
        for text in ("[]", "null"):
            with self.subTest(text):
                target.write_text(text, encoding="utf-8")
                self.assertEqual(load_settings(), {})

    def test_a_setting_of_the_wrong_kind_is_ignored(self):
        isolate_settings(self)
        target = Path(os.environ["XDG_CONFIG_HOME"]) / "varshift" / "config.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({"mode": "tumour", "data_dir": 5, "updates": ["x"], "autoupdate": "weekly", "color": None}), encoding="utf-8")
        self.assertEqual(load_settings(), {"mode": "tumour"})


class Checksums(WithData):
    def test_the_demo_records_a_checksum_for_every_file(self):
        results = DataManager(self.data).verify()
        self.assertTrue(results)
        self.assertEqual([name for name, passed, _ in results if not passed], [])

    def test_a_file_with_no_checksum_says_so(self):
        manifest = json.loads((self.data / MANIFEST).read_text(encoding="utf-8"))
        for entry in manifest["files"].values():
            for recorded in entry["files"].values():
                recorded.pop("sha256", None)
        with mock.patch.object(DataManager, "load_manifest", return_value=manifest):
            details = {detail for _, _, detail in DataManager(self.data).verify()}
        self.assertEqual(details, {"no checksum was recorded for it"})


class OutputFiles(WithData):
    def setUp(self):
        isolate_settings(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_out_naming_the_input_is_refused(self):
        source = self.root / "list.txt"
        source.write_text("BRAF V600E\n", encoding="utf-8")
        code, _, err = run_cli("annotate", str(source), f"out={source}", "replace", f"data={self.data}")
        self.assertEqual(code, 1)
        self.assertIn("input", err)
        self.assertEqual(source.read_text(encoding="utf-8"), "BRAF V600E\n")

    def test_a_run_that_stops_leaves_nothing_half_written(self):
        source = self.root / "broken.vcf"
        source.write_text(HEADER + "7\t-5\t.\tA\tT\t.\tPASS\t.\n", encoding="utf-8")
        for out in ("results.tsv", "folder"):
            with self.subTest(out):
                code, _, _ = run_cli("annotate", str(source), "build=hg19", f"out={self.root / out}", f"data={self.data}")
                self.assertEqual(code, 1)
                self.assertEqual(list(self.root.rglob("*.incomplete")), [])
                self.assertFalse((self.root / out).exists())

    def test_a_file_ending_that_isnt_a_format_is_refused(self):
        for name in ("results.csv", "results.xls", "results.docx"):
            with self.subTest(name):
                code, _, err = run_cli("annotate", "BRAF V600E", "build=hg19", f"out={self.root / name}", f"data={self.data}")
                self.assertEqual(code, 1)
                self.assertIn(".tsv", err)
                self.assertFalse((self.root / name).exists())

    def test_an_existing_folder_with_a_dot_is_still_a_folder(self):
        folder = self.root / "run.csv"
        folder.mkdir()
        code, _, _ = run_cli("annotate", "BRAF V600E", "build=hg19", f"out={folder}", f"data={self.data}")
        self.assertEqual(code, 0)
        self.assertTrue((folder / "report.html").is_file())

    def test_a_bad_workers_value_stops_before_any_output(self):
        code, out, err = run_cli("annotate", str(DEMO / "demo.hg19.vcf"), "workers=abc", "format=tsv", f"data={self.data}")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("workers", err)


class CommandLine(unittest.TestCase):
    def test_an_option_given_twice_with_different_values_is_refused(self):
        with self.assertRaises(InputError) as caught:
            parse(["annotate", "BRAF V600E", "build=hg19", "build=hg38"])
        self.assertIn("build", str(caught.exception))

    def test_the_same_value_twice_is_fine(self):
        self.assertEqual(parse(["annotate", "BRAF V600E", "build=hg19", "build=hg19"]).get("build"), "hg19")

    def test_a_suggestion_has_no_doubled_punctuation(self):
        with self.assertRaises(InputError) as caught:
            parse(["annotate", "BRAF V600E", "colour=never"])
        self.assertIn("did you mean color?", str(caught.exception))
        self.assertNotIn("?.", str(caught.exception))


class MinusStrand(WithData):
    def test_a_wrong_base_is_named_on_the_transcript_strand(self):
        # BRAF reads on the minus strand: c.-5 is A on the transcript, while the genome there shows T.
        with self.assertRaises((ResolveError, ReferenceMismatch, InputError)) as caught:
            self.annotator.annotate_text("BRAF c.-5T>A", "hg19")
        said = " ".join([str(caught.exception), *getattr(caught.exception, "tried", [])])
        self.assertIn("has A at c.-5, not T", said)


if __name__ == "__main__":
    unittest.main()
