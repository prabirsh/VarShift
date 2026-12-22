"""Task 7's speed changes give the same answers as before.

Each cache in store.py can be turned off by a module setting. A VCF made from the demo data, with
records in genes, between genes, far from any transcript, in ClinVar and with several alleles, is
annotated with every change on and then with each turned off: the TSV and JSON Lines files must match
byte for byte. translate is checked against the loop it replaced.
"""

import gzip
import itertools
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from varshift import store as store_module
from varshift.annotate import Annotator
from varshift.batch import annotate_vcf, vcf_columns
from varshift.consequence import UPSTREAM_DISTANCE
from varshift.inputs import clean_text
from varshift.output import _FORMULA_START, _PLAIN_NUMBER, JsonLinesSink, ReportContext, TsvSink, _guard_cell
from varshift.pipeline.demo import build_demo_store
from varshift.sequence import CODON_TABLE, translate
from varshift.store import GENOME_DIR, DataStore, bins_for_range

DEMO = Path(__file__).resolve().parents[1] / "demo"
SWITCHES = ("CACHE_TRANSCRIPT_BINS", "CACHE_GENE_ROWS", "CACHE_GENOME_CHECK")
GENE_TABLES = ("clingen_validity", "clingen_dosage", "constraint_metrics", "gene_diseases")


def translate_by_loop(cds: str, to_stop: bool = True) -> str:
    """The loop translate used before Task 7, kept here as the answer key."""
    protein = []
    for i in range(0, len(cds) - 2, 3):
        aa = CODON_TABLE.get(cds[i : i + 3], "X")
        protein.append(aa)
        if to_stop and aa == "*":
            break
    return "".join(protein)


class Translation(unittest.TestCase):
    def assertSameAsLoop(self, cds):
        for to_stop in (True, False):
            self.assertEqual(translate(cds, to_stop), translate_by_loop(cds, to_stop), (cds[:40], len(cds), to_stop))

    def test_every_short_sequence_matches_the_loop(self):
        for length in range(8):
            for letters in itertools.product("ACGTN", repeat=length):
                self.assertSameAsLoop("".join(letters))

    def test_long_sequences_match_wherever_the_stop_falls(self):
        rng = random.Random(7)
        sense = [codon for codon, aa in CODON_TABLE.items() if aa != "*"]
        # Around the edges of the blocks translate works in, and well past them.
        for codons_before in (0, 1, 63, 64, 65, 191, 192, 193, 447, 448, 449, 959, 960, 961, 3000):
            for tail in ("", "A", "AC"):
                before = "".join(rng.choice(sense) for _ in range(codons_before))
                after = "".join(rng.choice(sense) for _ in range(40))
                for stop in ("TAA", "TAG", "TGA"):
                    self.assertSameAsLoop(before + stop + after + tail)

    def test_a_sequence_with_no_stop_matches_at_every_length(self):
        rng = random.Random(11)
        sense = "".join(rng.choice([c for c, aa in CODON_TABLE.items() if aa != "*"]) for _ in range(700))
        for length in range(0, len(sense), 5):
            self.assertSameAsLoop(sense[:length])

    def test_letters_outside_the_code_read_as_x(self):
        for cds in ("ATGNNNTAA", "atgGCTtaa", "ATGRYMKTAA", "ATG-CTTAA", "ATG\u00c5CTTAA", "NNN", "TA", ""):
            self.assertSameAsLoop(cds)


def guard_cell_before(value) -> str:
    """The TSV cell guard as it was before Task 7, kept here as the answer key."""
    if value is None:
        return ""
    text = clean_text(str(value)).replace("\t", " ").replace("\n", " ")
    if text.startswith(_FORMULA_START) or (text.startswith("-") and text != "-" and not _PLAIN_NUMBER.fullmatch(text)):
        return "'" + text
    return text


class CellGuard(unittest.TestCase):
    def test_every_character_alone_and_in_text_matches(self):
        for code in range(0x3000):
            for text in (chr(code), f"a{chr(code)}b", f"{chr(code)}1", f"-{chr(code)}"):
                self.assertEqual(_guard_cell(text), guard_cell_before(text), hex(code))

    def test_values_a_row_holds_match(self):
        values = [
            None, "", 0, 7, -7, 2.5, -0.25, 1e-07, True, "-", "-5", "-1e5", "-1+1", "- x", "=cmd", "+1", "@x", "-" * 2,
            "BRAF", "NM_004333.6:c.1799T>A", "https://www.ncbi.nlm.nih.gov/clinvar/variation/13961/",
            "a\tb", "a\nb", "a\r\nb", "a\rb", "\r=1", "\t=1", "x\x00y", "\x7f", "\x85", "\u200eA", "\u202eevil",
            "caf\u00e9", "\u00b5", "Ter\u2026", "\ufffd",
        ]
        rng = random.Random(5)
        pool = "AZaz09 -=+@.;:,()[]_/\t\n\r\x00\x1f\x7f\x85\u00e9\u200e\u202e\u2066"
        values += ["".join(rng.choice(pool) for _ in range(rng.randint(0, 12))) for _ in range(20000)]
        for value in values:
            self.assertEqual(_guard_cell(value), guard_cell_before(value), repr(value))


def _windows() -> list[tuple[str, int, int]]:
    """The stretches of hg19 the demo genome holds, from its FASTA headers (>chr1:115241090-115265392)."""
    found = []
    with gzip.open(DEMO / "sources" / "hg19.windows.fa.gz", "rt", encoding="ascii") as handle:
        for line in handle:
            if line.startswith(">") and ":" in line:  # >chrM is whole, and has no transcripts modelled
                contig, span = line[1:].strip().split(":")
                first, last = span.split("-")
                found.append((contig, int(first), int(last)))
    return found


def _write_mixed_vcf(data: Path, path: Path) -> dict:
    """SNVs every 1,499 bases across each demo window, some indels and two-allele lines, and every 40th ClinVar record."""
    store = DataStore(data)
    try:
        genome = store.genome("hg19")
        lines, kinds = set(), {"far": 0, "two_alleles": 0, "indels": 0, "clinvar": 0}
        for contig, first, last in _windows():
            for number, pos in enumerate(range(first + 20, last - 20, 1499)):
                ref = genome.fetch(contig, pos - 1, pos)
                if ref not in ("A", "C", "G", "T"):
                    continue
                others = [base for base in "ACGT" if base != ref]
                if number % 13 == 5:
                    deleted = genome.fetch(contig, pos - 1, pos + 2)
                    if set(deleted) <= set("ACGT"):
                        lines.add((contig, pos, deleted, ref))
                        lines.add((contig, pos, ref, ref + "GA"))
                        kinds["indels"] += 2
                    continue
                alt = ",".join(others[:2]) if number % 10 == 3 else others[number % 3]
                kinds["two_alleles"] += "," in alt
                lines.add((contig, pos, ref, alt))
                if not store.transcripts_at("hg19", contig, pos - 1, pos, flank=UPSTREAM_DISTANCE):
                    kinds["far"] += 1
        for row in store._db("clinvar.hg19").execute("SELECT contig, pos, ref, alt FROM clinvar WHERE variation_id % 40 = 0"):
            if set(row["ref"] + row["alt"]) <= set("ACGT"):
                lines.add((row["contig"], row["pos"], row["ref"], row["alt"]))
                kinds["clinvar"] += 1
    finally:
        store.close()
    with open(path, "w", encoding="utf-8", newline="\n") as out:
        out.write("##fileformat=VCFv4.2\n##reference=hg19\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tTEST\n")
        for contig, pos, ref, alt in sorted(lines, key=lambda line: (line[0], line[1], line[2], line[3])):
            out.write(f"{contig}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT\t0/1\n")
        for line in (DEMO / "demo.hg19.vcf").read_text(encoding="utf-8").splitlines():
            if not line.startswith("#"):
                out.write(line + "\n")
    return kinds


class WithDemo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.data = cls.root / "data"
        build_demo_store(DEMO, cls.data)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()


class _Both:
    def __init__(self, sinks):
        self.sinks = sinks

    def write(self, record, prefix=None):
        for sink in self.sinks:
            sink.write(record, prefix)


class SameAnswers(WithDemo):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.vcf = cls.root / "mixed.hg19.vcf"
        cls.kinds = _write_mixed_vcf(cls.data, cls.vcf)
        cls.baseline = cls._annotate("all-on", **dict.fromkeys(SWITCHES, True))

    @classmethod
    def _annotate(cls, name: str, **switches) -> tuple[bytes, bytes]:
        """One run with the switches given, written as TSV and as JSON Lines."""
        with mock.patch.multiple(store_module, **switches):
            store = DataStore(cls.data)
            try:
                context = ReportContext(input_name="mixed", prefix=vcf_columns(cls.vcf), installed=store.installed(), versions=store.versions())
                paths = (cls.root / f"{name}.tsv", cls.root / f"{name}.jsonl")
                sinks = [TsvSink(paths[0], context, replace=True), JsonLinesSink(paths[1], context, replace=True)]
                annotate_vcf(Annotator(store), cls.vcf, _Both(sinks), "hg19")
                for sink in sinks:
                    sink.close()
            finally:
                store.close()
        return paths[0].read_bytes(), paths[1].read_bytes()

    def test_the_vcf_has_every_kind_of_record(self):
        self.assertGreater(self.kinds["far"], 5, self.kinds)
        self.assertGreater(self.kinds["two_alleles"], 5, self.kinds)
        self.assertGreater(self.kinds["indels"], 5, self.kinds)
        self.assertGreater(self.kinds["clinvar"], 100, self.kinds)
        records = [json.loads(line) for line in self.baseline[1].decode("utf-8").splitlines()]
        effects = [record.get("effect", {}).get("type") for record in records]
        self.assertGreater(effects.count("intergenic_variant"), 5)
        self.assertGreater(sum(1 for r in records if r.get("evidence", {}).get("clinvar", {}).get("status") == "found"), 100)
        self.assertGreater(sum(1 for r in records if "split_from_multiallelic" in r.get("flags", [])), 5)
        self.assertGreater(len(records), 800)

    def test_each_change_turned_off_gives_the_same_files(self):
        for switch in SWITCHES:
            with self.subTest(switch=switch):
                tsv, jsonl = self._annotate(f"{switch}-off", **{switch: False})
                self.assertEqual(tsv, self.baseline[0])
                self.assertEqual(jsonl, self.baseline[1])

    def test_all_changes_turned_off_give_the_same_files(self):
        tsv, jsonl = self._annotate("all-off", **dict.fromkeys(SWITCHES, False))
        self.assertEqual(tsv, self.baseline[0])
        self.assertEqual(jsonl, self.baseline[1])


def _keys(transcripts) -> list[tuple[str, str, int]]:
    return [(tx.accession, tx.contig, tx.tx_low) for tx in transcripts]


class TranscriptBins(WithDemo):
    def setUp(self):
        self.kept = DataStore(self.data)
        self.plain = DataStore(self.data)
        self.addCleanup(self.kept.close)
        self.addCleanup(self.plain.close)

    def both(self, contig, start, end, flank=UPSTREAM_DISTANCE, source="RefSeq", check_kept=True):
        with mock.patch.object(store_module, "CACHE_TRANSCRIPT_BINS", False):
            plain = _keys(self.plain.transcripts_at("hg19", contig, start, end, flank=flank, source=source))
        # Asked enough times in a row, the last answer comes from kept bins, as for neighbouring records.
        for _ in range(store_module._NEIGHBOURS_BEFORE_KEEPING + 1):
            kept = _keys(self.kept.transcripts_at("hg19", contig, start, end, flank=flank, source=source))
            self.assertEqual(kept, plain, (contig, start, end, flank, source))
        low = max(start - flank, 0)
        if check_kept and len(bins_for_range(low, max(end + flank, low + 1))) <= store_module._BINS_PER_QUERY:
            self.assertIn(("hg19", contig, (low >> 17) + 585), self.kept._bins)
        return kept

    def test_every_position_across_each_window_agrees(self):
        for contig, first, last in _windows():
            for pos in range(first - 6000, last + 6000, 97):
                self.both(contig, pos - 1, pos)
                self.both(contig, pos - 1, pos + 30, flank=0, source=None)

    def test_the_edges_of_the_5000_base_distance(self):
        braf = [tx for tx in self.plain.transcripts_for_gene("hg19", "BRAF") if tx.source == "RefSeq"][0]
        low, high = braf.tx_low, braf.tx_high
        key = (braf.accession, braf.contig, braf.tx_low)
        for start, near in ((low - 5001, False), (low - 5000, True), (high + 4999, True), (high + 5000, False)):
            with self.subTest(start=start):
                self.assertEqual(key in self.both(braf.contig, start, start + 1), near)

    def test_positions_either_side_of_a_bin_edge_agree(self):
        edge = 1072 << 17  # 140,509,184: inside BRAF on hg19, so long transcripts sit in a larger bin
        for start in range(edge - UPSTREAM_DISTANCE - 3, edge + UPSTREAM_DISTANCE + 3, 1000):
            self.both("chr7", start, start + 1)
        for start in (edge - 1, edge, edge + 1):
            self.both("chr7", start, start + 1, flank=0)

    def test_a_long_span_agrees(self):
        self.assertTrue(self.both("chr7", 138_000_000, 142_000_000, flank=0))

    def test_a_sparse_list_reads_no_whole_bins(self):
        for contig, first, last in _windows():
            self.both(contig, first, first + 1)  # enough times in a row that this one is kept
        self.kept._bins.clear()
        for contig, first, last in _windows():
            for _ in range(store_module._NEIGHBOURS_BEFORE_KEEPING):  # a short run in one 128 kb bin keeps nothing
                self.kept.transcripts_at("hg19", contig, last, last + 1, flank=UPSTREAM_DISTANCE)
        self.assertEqual(self.kept._bins, {})

    def test_the_kept_bins_are_bounded(self):
        with mock.patch.object(store_module, "_BINS_KEPT", 4):
            for contig, first, last in _windows():
                for pos in range(first, last, 5000):
                    self.both(contig, pos - 1, pos, check_kept=False)  # a query of 5 or 6 bins fills 4 and starts again
                    self.assertLessEqual(len(self.kept._bins), 4)


def _values(found):
    if found is None:
        return None
    if isinstance(found, list):
        return [tuple(row) for row in found]
    return tuple(found)


class GeneRows(WithDemo):
    def test_answers_match_with_the_cache_off(self):
        kept, plain = DataStore(self.data), DataStore(self.data)
        self.addCleanup(kept.close)
        self.addCleanup(plain.close)
        for symbol in ("BRAF", "TP53", "BRCA1", "KRAS", "NOT_A_GENE", ""):
            for _ in range(2):  # the second time is answered from memory
                answers = []
                for store, on in ((kept, True), (plain, False)):
                    with mock.patch.object(store_module, "CACHE_GENE_ROWS", on):
                        protein = store.uniprot_for_gene(symbol)
                        answers.append(
                            [_values(store.gene_info(symbol)), _values(protein)]
                            + [_values(store.gene_rows(table, symbol)) for table in GENE_TABLES]
                            + [_values(store.uniprot_pfam(protein["accession"])) if protein else None]
                        )
                self.assertEqual(answers[0], answers[1], symbol)
        self.assertTrue(answers[0][0] is None)

    def test_a_returned_list_can_be_changed_without_changing_the_next_answer(self):
        store = DataStore(self.data)
        self.addCleanup(store.close)
        first = store.gene_rows("gene_diseases", "BRCA1")
        self.assertTrue(first)
        first.clear()
        self.assertTrue(store.gene_rows("gene_diseases", "BRCA1"))

    def test_an_unknown_gene_table_is_still_refused(self):
        store = DataStore(self.data)
        self.addCleanup(store.close)
        for _ in range(2):
            with self.assertRaises(ValueError):
                store.gene_rows("sqlite_master", "BRCA1")


class GenomeCheck(WithDemo):
    def _count_checks(self, build: str, times: int) -> int:
        original = Path.is_file
        checked = []

        def counting(path):
            checked.append(path.name)
            return original(path)

        store = DataStore(self.data)
        self.addCleanup(store.close)
        with mock.patch.object(Path, "is_file", counting):
            answers = {store.has_genome(build) for _ in range(times)}
        self.assertEqual(answers, {False})
        return checked.count(f"{build}.fa")

    def test_a_missing_genome_is_looked_for_once(self):
        self.assertEqual(self._count_checks("hg17", 5), 1)

    def test_with_the_cache_off_it_is_looked_for_each_time(self):
        with mock.patch.object(store_module, "CACHE_GENOME_CHECK", False):
            self.assertEqual(self._count_checks("hg17", 5), 5)

    def test_a_store_opened_after_the_genome_arrives_sees_it(self):
        store = DataStore(self.data)
        self.addCleanup(store.close)
        self.assertFalse(store.has_genome("hg17"))
        arrived = self.data / GENOME_DIR / "hg17.fa"
        arrived.write_text(">chr1\nACGT\n", encoding="ascii")
        self.addCleanup(arrived.unlink)
        # A store's view of the data is fixed when it opens, like the databases it found missing.
        self.assertFalse(store.has_genome("hg17"))
        later = DataStore(self.data)
        self.addCleanup(later.close)
        self.assertTrue(later.has_genome("hg17"))


if __name__ == "__main__":
    unittest.main()
