"""The demo's opening: three names for one variant, worked out rather than written in."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tests.test_integration import WithData
from varshift.answer import decide
from varshift.errors import DataError
from varshift.pipeline.demo import THREE_NAMES, moment_lines, open_hint, run_demo
from varshift.store import DataStore


def placed(hg19, hg38=None):
    """A record with only the positions moment_lines reads."""
    return {"variant": {"hg19": {"key": hg19}, "hg38": {"key": hg38}}}


class Lines(unittest.TestCase):
    def test_three_names_that_agree(self):
        lines = moment_lines([(name, label, placed("chr7-1-A-T", "chr7-2-A-T")) for name, label in THREE_NAMES])
        self.assertEqual(lines[0], "Three names people use for one variant:")
        self.assertEqual(lines[1:4], [
            "  BRAF V600E              as a paper writes it",
            "  NM_004333.6:c.1799T>A   as a lab report writes it",
            "  chr7-140453136-A-T      as gnomAD writes it",
        ])
        self.assertEqual(lines[-1], "All three are one variant: chr7-1-A-T (hg19), chr7-2-A-T (hg38)")

    def test_names_that_disagree_are_each_shown(self):
        keys = ["chr7-1-A-T", "chr7-1-A-T", "chr7-9-A-T"]
        text = "\n".join(moment_lines([(name, label, placed(key)) for (name, label), key in zip(THREE_NAMES, keys)]))
        self.assertNotIn("All three are one variant", text)
        self.assertIn("These names gave different variants:", text)
        self.assertIn("chr7-140453136-A-T      chr7-9-A-T (hg19)", text)
        self.assertEqual(text.count("chr7-1-A-T (hg19)"), 2)

    def test_a_name_that_gave_nothing_says_so(self):
        found = [(name, label, placed("chr7-1-A-T")) for name, label in THREE_NAMES[:2]]
        found.append((*THREE_NAMES[2], None))
        text = "\n".join(moment_lines(found))
        self.assertIn("These names gave different variants:", text)
        self.assertIn("chr7-140453136-A-T      not placed", text)


class OnTheDemoData(WithData):
    def test_the_three_names_really_are_one_variant(self):
        places = set()
        for name, _ in THREE_NAMES:
            best = decide(self.annotator.annotate_text(name, "hg19")).best
            places.add((best["variant"]["hg19"]["key"], best["variant"]["hg38"]["key"]))
        self.assertEqual(places, {("chr7-140453136-A-T", "chr7-140753336-A-T")})


class TheDemo(unittest.TestCase):
    def test_the_demo_opens_with_the_three_names(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = run_demo(None, Path(folder.name) / "demo_output")
        text = printed.getvalue()
        self.assertEqual(code, 0, text)
        self.assertLess(text.index("Three names people use for one variant:"), text.index("Known variants"))
        self.assertIn("All three are one variant: chr7-140453136-A-T (hg19), chr7-140753336-A-T (hg38)\n\nBRAF V600E  ->", text)
        self.assertEqual(text.count("BRAF V600E  ->"), 1, "the card is shown once")
        self.assertNotIn("One result on the screen", text)
        self.assertRegex(text, r"\n  Data +ClinVar [^\n]*\(demo data\)\n")
        self.assertLess(text.index("BRAF V600E  ->"), text.index("Known variants"))
        self.assertIn("Demo finished. To open the folder: ", text)


class NoDataYet(unittest.TestCase):
    def test_the_message_offers_the_demo_as_well_as_setup(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with self.assertRaises(DataError) as caught:
            DataStore(Path(folder.name))
        message = str(caught.exception)
        self.assertIn("varshift setup", message)
        self.assertIn("varshift demo", message, "a newcomer can try it before an hour of downloading")


class OpeningTheFiles(unittest.TestCase):
    def test_each_system_gets_its_own_command(self):
        folder = Path("demo_output")
        self.assertEqual(open_hint(folder, "windows"), "explorer demo_output")
        self.assertEqual(open_hint(folder, "wsl"), "explorer.exe demo_output")
        self.assertEqual(open_hint(folder, "mac"), "open demo_output")
        self.assertEqual(open_hint(folder, "linux"), "xdg-open demo_output")

    def test_a_folder_under_this_one_is_named_from_here(self):
        self.assertEqual(open_hint(Path.cwd() / "demo_output", "linux"), "xdg-open demo_output")

    def test_spaces_are_quoted(self):
        self.assertEqual(open_hint(Path("my results"), "windows"), 'explorer "my results"')

    def test_wsl_gives_explorer_a_windows_path_for_a_folder_elsewhere(self):
        elsewhere = Path("/") / "elsewhere" / "demo_output"
        self.assertEqual(open_hint(elsewhere, "wsl"), "explorer.exe \"$(wslpath -w '/elsewhere/demo_output')\"")


if __name__ == "__main__":
    unittest.main()
