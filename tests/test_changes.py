"""What changed in an update: counts for every database, reclassified ClinVar variants, and transcript changes."""

import contextlib
import csv
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import test_switch
from tests.test_integration import DEMO
from varshift import cli
from varshift.pipeline import changes
from varshift.pipeline.demo import build_demo_store
from varshift.store import DB_DIR

DATE = "2026-12-05"
PLP, VUS, BLB = "Pathogenic or Likely pathogenic", "VUS", "Benign or Likely benign"
KEY = "contig = ? AND pos = ? AND ref = ? AND alt = ?"


class GroupOf(unittest.TestCase):
    def test_clinvar_terms_fall_into_five_groups(self):
        expected = {
            "Pathogenic": PLP,
            "Likely_pathogenic": PLP,
            "Pathogenic/Likely_pathogenic": PLP,
            "Likely_pathogenic,_low_penetrance": PLP,
            "Uncertain_significance": VUS,
            "Benign": BLB,
            "Benign/Likely_benign": BLB,
            "Conflicting_classifications_of_pathogenicity": "Conflicting",
            "Conflicting_interpretations_of_pathogenicity": "Conflicting",
            "drug_response": "Other",
            "not_provided": "Other",
            "": "Other",
            None: "Other",
        }
        for term, group in expected.items():
            with self.subTest(term=term):
                self.assertEqual(changes.group_of(term), group)
        self.assertEqual(set(expected.values()), set(changes.GROUPS))


class OnTwoBuilds(unittest.TestCase):
    """Each test compares the demo database with a copy of it changed in known ways."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.built = Path(cls.folder.name) / "built"
        build_demo_store(DEMO, cls.built)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def setUp(self):
        self.work = Path(self.folder.name) / self._testMethodName
        self.reports = self.work / "reports"
        self.reports.mkdir(parents=True)

    def two_copies(self, name: str) -> tuple[Path, Path]:
        old, new = self.work / f"{name}.old.sqlite", self.work / f"{name}.new.sqlite"
        for target in (old, new):
            shutil.copyfile(self.built / DB_DIR / f"{name}.sqlite", target)
            target.chmod(0o644)
        return old, new

    def change(self, path: Path, *statements: tuple) -> None:
        con = sqlite3.connect(path)
        try:
            for sql, *args in statements:
                con.execute(sql, args)
            con.commit()
        finally:
            con.close()

    def rows(self, path: Path, sql: str, *args) -> list[tuple]:
        con = sqlite3.connect(path)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()


class ClinVarChanges(OnTwoBuilds):
    NAME = "clinvar.hg19"

    def setUp(self):
        super().setUp()
        self.old, self.new = self.two_copies(self.NAME)
        pick = "SELECT contig, pos, ref, alt, gene, variation_id FROM clinvar WHERE classification = ? AND gene {} ? ORDER BY pos LIMIT ?"
        self.gene = self.rows(self.old, "SELECT gene FROM clinvar WHERE classification = 'Uncertain_significance' AND gene IS NOT NULL GROUP BY gene HAVING count(*) >= 2 ORDER BY count(*) DESC, gene LIMIT 1")[0][0]
        self.to_pathogenic = self.rows(self.old, pick.format("="), "Uncertain_significance", self.gene, 2)
        self.to_vus = self.rows(self.old, pick.format("!="), "Benign", self.gene, 1)
        within = self.rows(self.old, pick.format("!="), "Pathogenic", self.gene, 1)
        removed, kept = self.rows(self.old, pick.format("!="), "Likely_benign", self.gene, 2)
        self.removed = removed
        self.change(
            self.new,
            *[("UPDATE clinvar SET classification = 'Pathogenic', review_status = 'reviewed_by_expert_panel' WHERE " + KEY, *row[:4]) for row in self.to_pathogenic],
            *[("UPDATE clinvar SET classification = 'Uncertain_significance' WHERE " + KEY, *row[:4]) for row in self.to_vus],
            # Within one group, and a review status alone: neither is a reclassification.
            *[("UPDATE clinvar SET classification = 'Likely_pathogenic' WHERE " + KEY, *row[:4]) for row in within],
            ("UPDATE clinvar SET review_status = 'practice_guideline' WHERE " + KEY, *kept[:4]),
            ("DELETE FROM clinvar WHERE " + KEY, *removed[:4]),
            ("INSERT INTO clinvar(contig, pos, ref, alt, variation_id, classification, gene) VALUES('chr7', 1, 'A', 'G', 999999901, 'Pathogenic', 'BRAF')",),
        )
        self.summary = changes.compare(self.NAME, self.old, self.new, self.reports, DATE, ("2026-10-25", "2026-11-08"))

    def test_counts_by_direction(self):
        clinvar = self.summary["clinvar"]
        self.assertEqual((clinvar["added"], clinvar["removed"], clinvar["reclassified"]), (1, 1, 3))
        directions = {(d["from"], d["to"]): d["count"] for d in clinvar["directions"]}
        self.assertEqual(directions, {(VUS, PLP): 2, (BLB, VUS): 1})
        self.assertEqual(clinvar["directions"][0], {"from": VUS, "to": PLP, "count": 2}, "the biggest change comes first")

    def test_the_genes_with_most_changes(self):
        genes = self.summary["clinvar"]["genes"]
        self.assertEqual(genes[0], {"gene": self.gene, "count": 2})
        self.assertLessEqual(len(genes), changes.TOP_GENES)
        self.assertIn({"gene": self.to_vus[0][4], "count": 1}, genes)

    def test_every_reclassified_variant_is_listed(self):
        path = self.reports / f"changes-{DATE}-{self.NAME}.tsv"
        self.assertEqual(self.summary["clinvar"]["list"], path.name)
        with open(path, encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
        self.assertEqual(list(rows[0]), list(changes.LIST_COLUMNS))
        self.assertEqual(len(rows), 3)
        listed = {row["variant"]: row for row in rows}
        contig, pos, ref, alt, gene, variation_id = self.to_pathogenic[0]
        row = listed[f"{contig}:{pos} {ref}>{alt}"]
        self.assertEqual(row["gene"], gene)
        self.assertEqual((row["old_classification"], row["new_classification"]), ("Uncertain significance", "Pathogenic"))
        self.assertEqual(row["new_review_status"], "reviewed by expert panel")
        self.assertEqual(row["clinvar_link"], f"https://www.ncbi.nlm.nih.gov/clinvar/variation/{variation_id}/")

    def test_records_gained_and_lost_per_table(self):
        tables = self.summary["tables"]
        self.assertEqual(tables["clinvar"]["old"], tables["clinvar"]["new"], "one added and one removed")
        self.assertIn("clinvar_names", tables)

    def test_the_summary_is_saved(self):
        path = self.reports / f"changes-{DATE}-{self.NAME}.json"
        self.assertEqual(self.summary["saved_as"], path.name)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), self.summary)
        self.assertEqual((self.summary["old"]["version"], self.summary["new"]["version"]), ("2026-10-25", "2026-11-08"))
        self.assertEqual(self.summary["new"]["file"], self.new.name)

    def test_a_second_comparison_the_same_day_keeps_the_first(self):
        again = changes.compare(self.NAME, self.old, self.new, self.reports, DATE, ("2026-10-25", "2026-11-08"))
        self.assertEqual(again["saved_as"], f"changes-{DATE}-{self.NAME}-2.json")
        self.assertEqual(again["clinvar"]["list"], f"changes-{DATE}-{self.NAME}-2.tsv")
        self.assertTrue((self.reports / f"changes-{DATE}-{self.NAME}.json").is_file())
        self.assertEqual([s["saved_as"] for s in changes.latest_summaries(self.reports)], [again["saved_as"], self.summary["saved_as"]])

    def test_the_files_compared_are_left_as_they_were(self):
        before = [path.read_bytes() for path in (self.old, self.new)]
        changes.compare(self.NAME, self.old, self.new, self.reports, DATE)
        self.assertEqual([path.read_bytes() for path in (self.old, self.new)], before)


class TranscriptChanges(OnTwoBuilds):
    NAME = "transcripts.hg19"

    def test_added_removed_new_versions_and_mane_select(self):
        old, new = self.two_copies(self.NAME)
        gene = self.rows(old, "SELECT gene FROM transcripts GROUP BY gene HAVING sum(mane = 'MANE Select') >= 1 AND count(DISTINCT base) >= 2 ORDER BY gene LIMIT 1")[0][0]
        other = self.rows(old, "SELECT min(base) FROM transcripts WHERE gene = ? AND mane != 'MANE Select'", gene)[0][0]
        plain = [base for (base,) in self.rows(old, "SELECT DISTINCT base FROM transcripts WHERE mane = '' AND gene != ? ORDER BY base LIMIT 2", gene)]
        self.change(
            new,
            ("UPDATE transcripts SET mane = '', mane_accession = '' WHERE gene = ? AND mane = 'MANE Select'", gene),
            ("UPDATE transcripts SET mane = 'MANE Select', mane_accession = accession WHERE base = ?", other),
            ("UPDATE transcripts SET version = version + 1, accession = base || '.' || (version + 1) WHERE base = ?", plain[0]),
            ("DELETE FROM transcripts WHERE base = ?", plain[1]),
            ("INSERT INTO transcripts(accession, base, version, gene, mane) VALUES('NM_999999.1', 'NM_999999', 1, 'NEWGENE', '')",),
        )
        summary = changes.compare(self.NAME, old, new, self.reports, DATE)
        transcripts = summary["transcripts"]
        self.assertEqual((transcripts["added"], transcripts["removed"], transcripts["new_versions"]), (1, 1, 1))
        self.assertEqual(transcripts["mane_genes"], [gene])
        self.assertFalse((self.reports / f"changes-{DATE}-{self.NAME}.tsv").exists(), "only ClinVar gets a list")


class OtherDatabases(OnTwoBuilds):
    def test_rows_per_table(self):
        old, new = self.two_copies("genes")
        self.change(new, ("DELETE FROM aliases WHERE rowid IN (SELECT rowid FROM aliases LIMIT 3)",))
        summary = changes.compare("genes", old, new, self.reports, DATE)
        self.assertEqual(summary["tables"]["aliases"]["new"], summary["tables"]["aliases"]["old"] - 3)
        self.assertEqual(summary["tables"]["genes"]["new"], summary["tables"]["genes"]["old"])
        self.assertNotIn("clinvar", summary)
        self.assertNotIn("transcripts", summary)

    def test_a_table_name_that_is_not_a_plain_word_is_not_counted(self):
        old, new = self.two_copies("genes")
        self.change(new, ('CREATE TABLE "aliases; DROP TABLE genes"(a)',), ('CREATE TABLE "Mixed"(a)',))
        summary = changes.compare("genes", old, new, self.reports, DATE)
        self.assertEqual(set(summary["tables"]), {"genes", "aliases", "clingen_validity", "clingen_dosage", "constraint_metrics", "gene_diseases"})

    def test_no_summaries_yet(self):
        self.assertEqual(changes.latest_summaries(self.reports), [])
        self.assertEqual(changes.latest_summaries(self.work / "not-there"), [])

    def test_an_unreadable_summary_is_passed_over(self):
        (self.reports / f"changes-{DATE}-genes.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(changes.latest_summaries(self.reports), [])


class DuringAnUpdate(test_switch.OnACopy):
    """An update compares the new build with the one in use, before switching to it."""

    def changes_shown(self) -> tuple[int, str]:
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            code = cli.main(["changes", f"data={self.copy}"])
        return code, shown.getvalue()

    def test_an_update_saves_what_changed(self):
        self.serve_clinvar(1)
        self.update()
        entry = self.entry()
        summary = json.loads((self.copy / "reports" / entry["changes"]).read_text(encoding="utf-8"))
        self.assertEqual(summary["name"], "clinvar.hg19")
        self.assertEqual(summary["clinvar"]["added"], 1)
        self.assertEqual(summary["new"]["file"], entry["file"])
        self.assertEqual(summary["old"]["file"], entry["history"][0]["file"])

    def test_varshift_changes_shows_it(self):
        self.serve_clinvar(1)
        self.update()
        code, shown = self.changes_shown()
        self.assertEqual(code, 0, shown)
        self.assertIn("clinvar.hg19", shown)
        self.assertIn("1 added, 0 removed, 0 reclassified", shown)
        self.assertIn("(in use)", shown)
        self.manager.rollback()
        shown = self.changes_shown()[1]
        self.assertIn("(not in use)", shown)
        self.assertNotIn("(in use)", shown)

    def test_a_prepared_build_says_what_it_would_change(self):
        test_switch.Prepared.serve_transcripts(self, "r1")
        item = {item.artifact: item for item in self.manager.update(prepare=True)}["transcripts.hg19"]
        self.assertEqual(item.action, "prepared", item.detail)
        code, shown = self.changes_shown()
        self.assertEqual(code, 0, shown)
        self.assertIn("(ready to switch: varshift update approve=transcripts.hg19)", shown)
        self.assertIn("Transcripts: 0 added, 0 removed, 0 given a new version", shown)
        self.assertIn("MANE Select: no changes", shown)

    def test_a_comparison_that_fails_never_stops_the_update(self):
        self.serve_clinvar(1)
        with mock.patch.object(changes, "compare", side_effect=sqlite3.DatabaseError("disk image is malformed")):
            self.update()
        self.assertNotIn("changes", self.entry())

    def test_nothing_recorded_yet(self):
        code, shown = self.changes_shown()
        self.assertEqual(code, 0)
        self.assertIn("No changes recorded yet", shown)


if __name__ == "__main__":
    unittest.main()
