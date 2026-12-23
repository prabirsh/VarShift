"""The quick-start genome: windows around exons and ClinVar positions, cut from the whole genome.

One rule matters most: on a slice, VarShift gives the whole genome's answer or says the bases are
outside the slice. It never gives a different answer. So the tests compare the two, change by change.
"""

import contextlib
import json
import random
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import write_fasta
from varshift.annotate import Annotator
from varshift.batch import annotate_lines, annotate_vcf
from varshift.consequence import _dup_span, _shift_three_prime, hgvs_g
from varshift.consequence import annotate as effect_on
from varshift.errors import DataError, OutsideSlice, VarShiftError
from varshift.genome import FastaFile, Genome, write_fai
from varshift.pipeline import slice as slicing
from varshift.pipeline.demo import build_demo_store
from varshift.pipeline.slice import cut_slice, slice_regions
from varshift.resolver import _apply_repeat
from varshift.store import DB_DIR, GENOME_DIR, MANIFEST, DataStore
from varshift.transcripts import Transcript
from varshift.variant import normalize

DEMO = Path(__file__).resolve().parents[1] / "demo"


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def genome(self, name, records, **options):
        genome = Genome("hg38", write_fasta(self.root, name, records), **options)
        self.addCleanup(genome.close)
        return genome

    def databases(self, transcripts, clinvar):
        """Two databases with only the columns slice_regions reads."""
        folder = Path(tempfile.mkdtemp(dir=self.root))
        paths = folder / "transcripts.sqlite", folder / "clinvar.sqlite"
        with contextlib.closing(sqlite3.connect(paths[0])) as con, con:
            con.execute("CREATE TABLE transcripts(contig TEXT, exons TEXT)")
            con.executemany("INSERT INTO transcripts VALUES(?, ?)", transcripts)
        with contextlib.closing(sqlite3.connect(paths[1])) as con, con:
            con.execute("CREATE TABLE clinvar(contig TEXT, pos INT, ref TEXT, alt TEXT, PRIMARY KEY(contig, pos, ref, alt)) WITHOUT ROWID")
            con.executemany("INSERT INTO clinvar VALUES(?, ?, ?, ?)", clinvar)
        return paths


class Regions(Folder):
    def test_every_exon_and_clinvar_position_gets_its_flank(self):
        paths = self.databases([("chr1", "10000-10100,20000-20050")], [("chr1", 40_001, "A", "G"), ("chr2", 5_001, "ACGT", "A")])
        self.assertEqual(
            slice_regions(*paths),
            {
                "chr1": [(9_800, 10_300), (19_800, 20_250), (39_900, 40_101)],
                "chr2": [(4_900, 5_104)],  # from the first base of REF to its last
            },
        )

    def test_regions_closer_than_the_gap_are_merged(self):
        # With their flanks, the second starts 999 bases after the first ends, and the third 1,000 after the second.
        paths = self.databases([("chr1", "10000-10100,11499-11500,12900-12950")], [])
        self.assertEqual(slice_regions(*paths)["chr1"], [(9_800, 11_700), (12_700, 13_150)])

    def test_a_region_inside_another_does_not_shorten_it(self):
        paths = self.databases([("chr1", "10000-19000"), ("chr1", "10500-10600")], [("chr1", 12_000, "A", "G")])
        self.assertEqual(slice_regions(*paths)["chr1"], [(9_800, 19_200)])

    def test_nothing_starts_before_the_first_base(self):
        paths = self.databases([("chr1", "50-100")], [])
        self.assertEqual(slice_regions(*paths)["chr1"], [(0, 300)])

    def test_transcripts_alone_are_enough(self):
        paths = self.databases([("chr1", "10000-10100")], [])
        self.assertEqual(slice_regions(paths[0], None), {"chr1": [(9_800, 10_300)]})

    def test_the_rcrs_of_hg19_is_left_to_the_hg38_file(self):
        """hg19 has no chrMT sequence: it is read from hg38's chrM, which every slice keeps whole."""
        paths = self.databases([("chr1", "10000-10100")], [("chrMT", 3_243, "A", "G")])
        self.assertEqual(list(slice_regions(*paths)), ["chr1"])


class Cutting(Folder):
    def setUp(self):
        super().setUp()
        rng = random.Random(3)
        self.whole = {name: "".join(rng.choices("ACGT", k=size)) for name, size in (("chr1", 5_000), ("chr2", 700), ("chrM", 400))}
        self.fasta = write_fasta(self.root, "whole.fa", self.whole, width=50)

    def test_the_windows_hold_the_whole_genomes_bases(self):
        out = self.root / "hg38.slice.fa"
        stats = cut_slice(self.fasta, {"chr1": [(100, 350), (2_000, 2_061)], "chr2": [(0, 60)]}, out)
        lines = out.read_bytes().decode("ascii").split("\n")
        headers = [line for line in lines if line.startswith(">")]
        self.assertEqual(headers, [">chr1:101-350", ">chr1:2001-2061", ">chr2:1-60", ">chrM:1-400"])
        self.assertEqual(max(len(line) for line in lines if not line.startswith(">")), 60)
        self.assertEqual(stats, {"windows": 4, "bases": 250 + 61 + 60 + 400, "bytes": out.stat().st_size})
        cut = Genome("hg38", out, slice=True)
        self.addCleanup(cut.close)
        for contig, start, end in (("chr1", 100, 350), ("chr1", 2_000, 2_061), ("chr1", 2_060, 2_061), ("chr2", 0, 60), ("chrM", 0, 400)):
            self.assertEqual(cut.fetch(contig, start, end), self.whole[contig][start:end], (contig, start, end))

    def test_the_index_reads_back_and_matches_a_fresh_one(self):
        out = self.root / "hg38.slice.fa"
        cut_slice(self.fasta, {"chr1": [(100, 350), (2_000, 2_061)]}, out)
        index = Path(f"{out}.fai")
        written = index.read_bytes()
        self.assertEqual(write_fai(out), 3)
        self.assertEqual(index.read_bytes(), written)
        file = FastaFile(out)
        self.addCleanup(file.close)
        self.assertEqual(file.windows("chr1"), [(100, 350), (2_000, 2_061)])

    def test_a_region_past_the_end_of_a_chromosome_stops_there(self):
        out = self.root / "end.fa"
        cut_slice(self.fasta, {"chr2": [(600, 900)]}, out)
        self.assertIn(b">chr2:601-700\n", out.read_bytes())

    def test_a_genome_of_windows_can_be_cut_too(self):
        """As the demo genome is: a region is kept only where the genome has bases."""
        source = write_fasta(self.root, "windows.fa", {"chr1:101-300": self.whole["chr1"][100:300], "chr1:1001-1200": self.whole["chr1"][1000:1200]})
        out = self.root / "cut.fa"
        cut_slice(source, {"chr1": [(50, 150), (280, 1_010), (4_000, 4_100)]}, out)
        cut = FastaFile(out)
        self.addCleanup(cut.close)
        self.assertEqual(cut.windows("chr1"), [(100, 150), (280, 300), (1_000, 1_010)])
        self.assertEqual(cut.fetch("chr1", 1_000, 1_010), self.whole["chr1"][1000:1010])

    def test_a_chromosome_the_genome_lacks_is_an_error(self):
        """Such as names without chr: a slice that silently left out a chromosome would look complete."""
        out = self.root / "bad.fa"
        with self.assertRaises(DataError) as caught:
            cut_slice(self.fasta, {"chr1": [(0, 10)], "7": [(0, 10)]}, out)
        self.assertIn("whole.fa has no 7", str(caught.exception))
        self.assertFalse(out.exists())


class Index(Folder):
    """The index's numbers are read one contig at a time, when first asked for."""

    def test_contigs_windows_and_names_with_colons_are_told_apart(self):
        records = {"chr2:11-14": "ACGT", "chr1": "GGCC", "HLA-A*01:01": "TTAA", "chr2:1-4": "CCCC", "HLA-A*01:02": "GATC"}
        file = FastaFile(write_fasta(self.root, "mixed.fa", records))
        self.addCleanup(file.close)
        self.assertEqual(file.contigs(), ["chr2", "chr1", "HLA-A*01:01", "HLA-A*01:02"])
        self.assertEqual(file.windows("chr2"), [(0, 4), (10, 14)], "in order, however the file has them")
        self.assertEqual([file.fetch(name, 0, 4) for name in file.contigs()], ["CCCC", "GGCC", "TTAA", "GATC"])
        for absent in ("chr3", "HLA-A*01", "HLA-A*01:03", "chr2:1-4"):
            self.assertFalse(file.has(absent), absent)
            self.assertEqual(file.windows(absent), [], absent)
        self.assertEqual(len(file.contigs()), 4, "asking for one that isn't there adds nothing")

    def test_a_damaged_line_is_found_when_the_file_opens(self):
        """Not halfway through a run, when a variant first lands on that chromosome."""
        fasta = write_fasta(self.root, "bad.fa", {"chr1": "ACGT", "chr2": "ACGT"})
        index = Path(f"{fasta}.fai")
        index.write_text(index.read_text(encoding="ascii").replace("chr2\t", "chr2 "), encoding="ascii")
        with self.assertRaises(DataError) as caught:
            FastaFile(fasta)
        self.assertIn("line 2 is not a valid .fai record", str(caught.exception))


class Reading(Folder):
    def setUp(self):
        super().setUp()
        self.bases = "ACGGT" * 40
        self.cut = self.genome("cut.fa", {"chr1:101-300": self.bases, "chr1:1001-1200": self.bases[::-1]}, slice=True)

    def test_a_position_between_two_windows_gets_the_message(self):
        with self.assertRaises(OutsideSlice) as caught:
            normalize(self.cut, "chr1", 678, "A", "G")
        # What is happening about the whole genome is added by whoever knows the data folder: see quickstart.follows.
        self.assertEqual(str(caught.exception), "chr1:678 is outside the quick-start genome, which covers genes and ClinVar positions.")

    def test_a_chromosome_with_no_window_gets_it_too(self):
        with self.assertRaises(OutsideSlice) as caught:
            normalize(self.cut, "chr5", 12_345_678, "A", "G")
        self.assertIn("chr5:12345678 is outside the quick-start genome", str(caught.exception))

    def test_a_position_past_the_chromosome_keeps_its_own_message(self):
        with self.assertRaises(VarShiftError) as caught:
            normalize(self.cut, "chr1", 999_999_999, "A", "G")
        self.assertIn("is outside the contig on hg38", str(caught.exception))

    def test_reading_never_returns_fewer_bases_than_asked_for(self):
        for start, end in ((99, 110), (290, 301), (150, 1_100), (500, 510), (1_199, 1_201)):
            with self.subTest(start=start, end=end), self.assertRaises(OutsideSlice):
                self.cut.fetch("chr1", start, end)
        self.assertEqual(self.cut.fetch("chr1", 100, 300), self.bases)

    def test_the_message_names_the_first_base_that_is_missing(self):
        with self.assertRaises(OutsideSlice) as caught:
            self.cut.fetch("chr1", 290, 320)
        self.assertIn("chr1:301 is outside", str(caught.exception))

    def test_the_ends_of_a_chromosome_are_not_the_ends_of_the_slice(self):
        """The whole genome has no bases there either, so the slice answers as it does."""
        cut = self.genome("ends.fa", {"chrM:1-20": "GATCACAGGTCTATCACCCT", "chrM:16550-16569": "GTTTAAATAAGACATCACGA"}, slice=True)
        self.assertEqual(cut.fetch("chrM", -5, 4), "GATC")
        self.assertEqual(cut.fetch("chrM", 16_565, 16_600), "ACGA")
        cut.need("chrM", 16_569, 16_570)
        with self.assertRaises(OutsideSlice):
            cut.need("chrM", 20, 21)

    def test_a_genome_that_is_not_a_slice_is_read_as_before(self):
        plain = self.genome("plain.fa", {"chr1:101-300": self.bases})
        self.assertEqual(plain.fetch("chr1", 290, 320), self.bases[190:])
        plain.need("chr1", 290, 320)
        with self.assertRaises(VarShiftError) as caught:
            normalize(plain, "chr1", 678, "A", "G")
        self.assertIn("is not covered by the installed hg38 reference", str(caught.exception))

    def test_looking_ahead_and_behind_stops_at_the_edge(self):
        self.assertEqual(self.cut.ahead("chr1", 295, 400), self.bases[195:])
        self.assertEqual(self.cut.ahead("chr1", 300, 400), "")
        self.assertEqual(self.cut.behind("chr1", 0, 105), self.bases[:5])
        self.assertEqual(self.cut.behind("chr1", 250, 1_003), self.bases[::-1][:3], "from the window that holds the end")
        self.assertEqual(self.cut.behind("chr1", 0, 100), "")

    def test_the_rcrs_from_a_sliced_hg38_is_read_the_same_way(self):
        hg38 = FastaFile(write_fasta(self.root, "hg38.slice.fa", {"chrM:1-20": "GATCACAGGTCTATCACCCT"}), slice=True)
        hg19 = Genome("hg19", write_fasta(self.root, "hg19.fa", {"chr1": "ACGT" * 10}), hg38, owns_rcrs=True)
        self.addCleanup(hg19.close)
        self.assertEqual(normalize(hg19, "chrMT", 4, "C", "T").key, "chrMT-4-C-T")
        with self.assertRaises(OutsideSlice) as caught:
            normalize(hg19, "chrMT", 3_243, "A", "G")
        self.assertIn("chrMT:3243 is outside", str(caught.exception))


class Edges(Folder):
    """A change in a repeat that runs up to a window's edge."""

    def setUp(self):
        super().setUp()
        self.sequence = "GATTACAGCT" + "CA" * 60 + "TTGACC" * 5  # the repeat is bases 11 to 130
        self.whole = self.genome("whole.fa", {"chr7": self.sequence})
        self.records = {"chr7:41-100": self.sequence[40:100]}

    def test_a_slice_says_so_and_a_demo_window_tidies_as_far_as_it_can(self):
        cut = self.genome("cut.fa", self.records, slice=True)
        demo = self.genome("demo.fa", self.records)
        for pos, ref, alt, whole, window in (
            (61, "CAC", "C", "chr7-10-TCA-T", "chr7-41-CAC-C"),  # a deletion
            (90, "A", "ACA", "chr7-10-T-TCA", "chr7-41-C-CAC"),  # an insertion
        ):
            with self.subTest(ref=ref, alt=alt):
                self.assertEqual(normalize(self.whole, "chr7", pos, ref, alt).key, whole)
                self.assertEqual(normalize(demo, "chr7", pos, ref, alt).key, window)
                with self.assertRaises(OutsideSlice) as caught:
                    normalize(cut, "chr7", pos, ref, alt)
                self.assertIn("chr7:40, which the repeat around this change runs on to, is outside the quick-start genome", str(caught.exception))

    def test_a_change_at_the_first_base_keeps_a_base_to_stand_on(self):
        """There is no base before it, so the one after it is used, as the VCF format says. ALT was left empty."""
        self.assertEqual(normalize(self.whole, "chr7", 1, "GA", "A").key, "chr7-1-GA-A")
        self.assertEqual(normalize(self.whole, "chr7", 1, "G", "CG").key, "chr7-1-G-CG")

    def test_naming_reaches_the_edge_on_the_other_side(self):
        """g. names move changes to the right, so the right-hand edge matters too."""
        records = {"chr7:1-100": self.sequence[:100]}
        cut, demo = self.genome("right.fa", records, slice=True), self.genome("right-demo.fa", records)
        variant = normalize(cut, "chr7", 61, "CAC", "C")
        self.assertEqual(variant.key, "chr7-10-TCA-T", "the left-hand side is all there")
        self.assertEqual(hgvs_g(self.whole, variant), "NC_000007.14:g.129_130del")
        self.assertEqual(hgvs_g(demo, variant), "NC_000007.14:g.99_100del")
        with self.assertRaises(OutsideSlice) as caught:
            hgvs_g(cut, variant)
        self.assertIn("chr7:101, which the repeat around this change runs on to, is outside", str(caught.exception))

    def test_moving_a_change_either_way_stops_at_the_edge(self):
        """Tidying already stops a change at the left edge; these must not depend on it having been done."""
        cut, demo = self.genome("cut.fa", self.records, slice=True), self.genome("demo.fa", self.records)
        for start, end, inserted, strand, expected in (
            (60, 62, "", 1, (98, 100, "")),
            (60, 62, "", -1, (40, 42, "")),
            (60, 60, "CA", 1, (100, 100, "CA")),
            (60, 60, "CA", -1, (40, 40, "CA")),
        ):
            with self.subTest(inserted=inserted, strand=strand):
                self.assertEqual(_shift_three_prime(demo, "chr7", start, end, inserted, strand, 0, 160), expected)
                with self.assertRaises(OutsideSlice):
                    _shift_three_prime(cut, "chr7", start, end, inserted, strand, 0, 160)
                within = _shift_three_prime(cut, "chr7", start, end, inserted, strand, 50, 90)
                self.assertEqual(within, _shift_three_prime(self.whole, "chr7", start, end, inserted, strand, 50, 90))

    def test_a_duplication_that_starts_outside_is_not_called_an_insertion(self):
        cut = self.genome("cut.fa", self.records, slice=True)
        for start, strand in ((42, 1), (98, -1)):
            with self.subTest(strand=strand):
                self.assertIsNotNone(_dup_span(self.whole, "chr7", start, "CACA", strand, 0, 160))
                with self.assertRaises(OutsideSlice):
                    _dup_span(cut, "chr7", start, "CACA", strand, 0, 160)
                self.assertIsNone(_dup_span(cut, "chr7", start, "GGGG", strand, 0, 160))

    def test_counting_a_repeats_copies_stops_at_the_edge(self):
        cut = self.genome("copies.fa", {"chr7:1-100": self.sequence[:100]}, slice=True)
        self.assertEqual(_apply_repeat(self.whole, "chr7", 10, 1, "CA", 59).key, "chr7-10-TCA-T")
        with self.assertRaises(OutsideSlice):
            _apply_repeat(cut, "chr7", 10, 1, "CA", 44)

    def test_a_long_insertion_is_settled_by_the_bases_that_are_there(self):
        """It is a duplication or not. The slice can say no when the bases it has already differ."""
        rng = random.Random(9)
        sequence = "".join(rng.choices("ACGT", k=400))
        whole = self.genome("long.fa", {"chr7": sequence})
        cut = self.genome("long-cut.fa", {"chr7:151-300": sequence[150:300]}, slice=True)
        copied, other = sequence[100:200], "".join(rng.choices("ACGT", k=100))
        base = sequence[199]
        self.assertTrue(hgvs_g(whole, normalize(whole, "chr7", 200, base, base + copied)).endswith("dup"))
        with self.assertRaises(OutsideSlice):
            hgvs_g(cut, normalize(cut, "chr7", 200, base, base + copied))
        expected = hgvs_g(whole, normalize(whole, "chr7", 200, base, base + other))
        self.assertEqual(hgvs_g(cut, normalize(cut, "chr7", 200, base, base + other)), expected)


class EveryChange(Folder):
    """Thousands of small changes in a sequence full of repeats: the same answer, or the message."""

    def answer(self, genome, pos, ref, alt, transcripts):
        variant = normalize(genome, "chr7", pos, ref, alt)
        effects = [effect_on(genome, variant, tx) for tx in transcripts]
        return variant.key, hgvs_g(genome, variant), [(e.hgvs_c, e.hgvs_p, sorted(e.terms), sorted(e.flags)) for e in effects]

    def test_a_slice_answers_as_the_whole_genome_or_says_it_cannot(self):
        rng = random.Random(17)
        sequence = ""
        while len(sequence) < 3_000:
            unit = "".join(rng.choices("ACGT", k=rng.choice((1, 1, 2, 3, 4))))
            sequence += unit * rng.choice((1, 1, 2, 6, 15))
        exons = ((700, 790), (1_100, 1_190), (1_800, 1_890))
        transcripts = [
            Transcript("NM_1.1", "ONE", "chr7", strand, exons, 720, 1_860, "protein_coding", "NP_1.1", "test") for strand in (1, -1)
        ]
        regions = {"chr7": [(start - 25, end + 25) for start, end in exons] + [(2_300, 2_360), (2_980, 3_000)]}
        whole_fa = write_fasta(self.root, "whole.fa", {"chr7": sequence}, width=60)
        cut_slice(whole_fa, regions, self.root / "cut.fa")
        whole, cut = Genome("hg38", whole_fa), Genome("hg38", self.root / "cut.fa", slice=True)
        self.addCleanup(whole.close)
        self.addCleanup(cut.close)
        same = outside = moved = 0
        inside = [pos for start, end in regions["chr7"] for pos in range(start + 1, min(end, 2_999) + 1)]
        for _ in range(6_000):
            pos = rng.choice(inside)
            ref = sequence[pos - 1 : pos - 1 + rng.choice((1, 1, 2, 3, 5))]
            kind = rng.random()
            if kind < 0.45:
                alt = ref[0]  # a deletion, or nothing
            elif kind < 0.9:
                size = rng.choice((1, 2, 3, 4, 8))
                alt = ref + (sequence[pos - 1 + len(ref) : pos - 1 + len(ref) + size] if rng.random() < 0.8 else "".join(rng.choices("ACGT", k=size)))
            else:
                alt = "".join(rng.choices("ACGT", k=len(ref)))
            if alt == ref:
                continue
            expected = self.answer(whole, pos, ref, alt, transcripts)
            try:
                got = self.answer(cut, pos, ref, alt, transcripts)
            except OutsideSlice:
                outside += 1
                continue
            self.assertEqual(got, expected, (pos, ref, alt))
            self.assertNotIn("", expected[0].split("-"), "every allele has a base")
            same += 1
            moved += expected[0].split("-")[1] != str(pos)
        # The comparison means something only if it met all three: answers, moved changes, and edges.
        self.assertGreater(same, 2_500)
        self.assertGreater(moved, 800)
        self.assertGreater(outside, 300)


class DemoSlice(unittest.TestCase):
    """A data folder whose genomes are slices, beside the same folder with the demo's genomes."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name)
        cls.full, cls.sliced = cls.root / "full", cls.root / "sliced"
        build_demo_store(DEMO, cls.full)
        cls.stats = cls.make_slice(cls.sliced)

    @classmethod
    def make_slice(cls, folder, hg38_regions=None):
        shutil.copytree(cls.full / DB_DIR, folder / DB_DIR)
        (folder / GENOME_DIR).mkdir()
        manifest = json.loads((cls.full / MANIFEST).read_text(encoding="utf-8"))
        stats = {}
        for build in ("hg19", "hg38"):
            # Flanks far smaller than the real ones, so the demo's variants sit close to the edges.
            with mock.patch.multiple(slicing, EXON_FLANK=30, CLINVAR_FLANK=25, MERGE_GAP=40):
                regions = slice_regions(folder / DB_DIR / f"transcripts.{build}.sqlite", folder / DB_DIR / f"clinvar.{build}.sqlite")
            if build == "hg38" and hg38_regions is not None:
                regions = hg38_regions
            stats[build] = cut_slice(cls.full / GENOME_DIR / f"{build}.fa", regions, folder / GENOME_DIR / f"{build}.slice.fa")
            manifest["files"][f"genome.{build}"].update(file=f"{build}.slice.fa", slice=True)
        (folder / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
        return stats

    def store(self, folder):
        store = DataStore(folder)
        self.addCleanup(store.close)
        return store

    def test_the_slice_is_smaller_and_in_many_windows(self):
        for build, stats in self.stats.items():
            whole = (self.full / GENOME_DIR / f"{build}.fa").stat().st_size
            self.assertGreater(stats["windows"], 100, build)
            self.assertLess(stats["bytes"], whole / 2, build)

    def test_every_variant_in_the_demo_lists_gets_the_same_answer(self):
        whole, cut = Annotator(self.store(self.full)), Annotator(self.store(self.sliced))
        lines = [line.strip() for name in ("variants.txt", "sample-list.txt") for line in (DEMO / name).read_text(encoding="utf-8").splitlines()]
        lines = [line for line in lines if line and not line.startswith("#")]
        self.assertGreater(len(lines), 15)

        def answers(annotator, line, build):
            try:
                return annotator.annotate_text(line, build)
            except VarShiftError as exc:
                return type(exc).__name__, str(exc)

        for line in lines:
            for build in ("hg19", "hg38"):
                with self.subTest(line=line, build=build):
                    self.assertEqual(answers(cut, line, build), answers(whole, line, build))

    def test_the_demo_vcf_gets_the_same_records(self):
        full, sliced = [], []
        for folder, records in ((self.full, full), (self.sliced, sliced)):
            writer = mock.Mock(write=lambda result, prefix, records=records: records.append(result))
            annotate_vcf(Annotator(self.store(folder)), DEMO / "demo.hg19.vcf", writer, "hg19")
        self.assertGreater(len(full), 5)
        self.assertEqual(sliced, full)

    def outside(self):
        """A substitution in an intron of BRAF, far from any exon and any ClinVar position: its place and its key."""
        cut, whole = self.store(self.sliced).genome("hg19"), self.store(self.full).genome("hg19")
        pos = next(p for p in range(140_560_000, 140_600_000) if not cut.covers("chr7", p - 60, p + 60))
        ref = whole.fetch("chr7", pos - 1, pos)
        return pos, f"chr7-{pos}-{ref}-{'A' if ref != 'A' else 'G'}"

    def test_a_name_outside_is_not_tried_on_another_transcript(self):
        """The default transcript's position is what was asked for. Another's could be inside, and a different place."""
        pos, key = self.outside()
        record = Annotator(self.store(self.full)).annotate_text(key, "hg19")[0]
        name = record["hgvs"]["c"].partition(":")[2]
        self.assertRegex(name, r"^c\.\d+[+-]\d+")
        annotator = Annotator(self.store(self.sliced))
        for text in (f"BRAF {name}", record["hgvs"]["c"], record["variant"]["hg19"]["hgvs_g"], key):
            with self.subTest(text=text), self.assertRaises(OutsideSlice) as caught:
                annotator.annotate_text(text, "hg19")
            self.assertRegex(str(caught.exception), f"^chr7:{pos} is outside the quick-start genome")

    def test_a_variant_outside_becomes_a_row_with_the_message_and_no_suggestion(self):
        annotator = Annotator(self.store(self.sliced))
        pos, key = self.outside()
        rows = []
        with self.assertLogs("varshift", "WARNING"):
            annotate_lines(annotator, [(1, key)], mock.Mock(write=rows.append), "hg19")
        self.assertEqual(rows[0]["flags"], ["not_annotated"])
        self.assertIn(f"chr7:{pos} is outside the quick-start genome", rows[0]["error"])
        self.assertNotIn("suggestions", rows[0])

    def test_the_other_build_being_outside_is_flagged_and_the_answer_kept(self):
        """The variant's own build has its bases, so only the other build's position is missing."""
        folder = self.root / "hg38-elsewhere"
        self.make_slice(folder, hg38_regions={"chr12": [(25_245_000, 25_246_000)]})
        whole, cut = Annotator(self.store(self.full)), Annotator(self.store(folder))
        full = whole.annotate_text("chr7-140453136-A-T", "hg19")[0]
        sliced = cut.annotate_text("chr7-140453136-A-T", "hg19")[0]
        self.assertEqual(full["variant"]["hg38"]["key"], "chr7-140753336-A-T")
        self.assertIsNone(sliced["variant"]["hg38"]["key"])
        self.assertIn("other_build_outside_quick_start", sliced["flags"])
        self.assertEqual(sliced["variant"]["hg19"], full["variant"]["hg19"])
        self.assertEqual(sliced["hgvs"], full["hgvs"])
        self.assertEqual(sliced["evidence"]["clinvar"], full["evidence"]["clinvar"])

    def test_the_store_opens_the_file_its_manifest_names(self):
        store = self.store(self.sliced)
        self.assertTrue(store.has_genome("hg19"))
        genome = store.genome("hg19")
        self.assertEqual(genome.path.name, "hg19.slice.fa")
        self.assertTrue(genome.slice)
        self.assertTrue(store._rcrs.slice, "hg38's file, which hg19 reads the rCRS from")
        plain = self.store(self.full).genome("hg19")
        self.assertEqual(plain.path.name, "hg19.fa")
        self.assertFalse(plain.slice)

    def test_the_mitochondrial_genome_is_whole_in_both_builds(self):
        """hg19 reads the rCRS from hg38's file, so the slice of hg38 has to hold all of it."""
        whole, cut = Annotator(self.store(self.full)), Annotator(self.store(self.sliced))
        for build in ("hg19", "hg38"):
            self.assertEqual(cut.annotate_text("NC_012920.1:m.3243A>G", build), whole.annotate_text("NC_012920.1:m.3243A>G", build))
            self.assertEqual(cut.annotate_text("NC_012920.1:m.16189T>C", build), whole.annotate_text("NC_012920.1:m.16189T>C", build))

    def test_a_slice_that_has_gone_missing_is_reported(self):
        folder = self.root / "no-genome"
        shutil.copytree(self.sliced, folder)
        shutil.rmtree(folder / GENOME_DIR)
        store = self.store(folder)
        self.assertFalse(store.has_genome("hg19"))
        with self.assertRaises(DataError) as caught:
            store.genome("hg19")
        self.assertIn("the hg19 reference is not installed", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
