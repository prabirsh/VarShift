"""The story people meet first: the words, the picture, the pages. These tests keep them honest."""

import json
import re
import unittest
import xml.etree.ElementTree as ElementTree
import zipfile
from pathlib import Path

from tests.test_integration import WithData
from varshift import __version__
from varshift.output import ReportContext, columns

ROOT = Path(__file__).resolve().parents[1]
SVG = "{http://www.w3.org/2000/svg}"
PICTURE = ROOT / "docs" / "assets" / "three-names-one-answer.svg"
THREE_NAMES = ("BRAF V600E", "NM_004333.6:c.1799T>A", "chr7-140453136-A-T")
README = ROOT / "README.md"
WHY = ROOT / "docs" / "why-varshift.md"
INDEX = ROOT / "docs" / "index.html"
HEADLINE = (
    "Three tools gave you three names for one variant? VarShift gives one answer, says why, "
    "and shows which database release said so, offline, on plain Python."
)
DESIGN = ROOT / "docs" / "design-choices.md"
# Things we agreed never to say: they are untrue, or claim more than anyone has checked.
BANNED = ("nothing to install", "replaces vep", "clinical-grade", "validated for diagnosis", "ai-free")
CHECKED = "November 2026"
SAMPLE = ROOT / "docs" / "sample"
SAMPLE_NOTICE = "Sample data: 12 genes of public data, not from a patient."
REBUILD = "the sample is out of date: run python tools/build_sample.py"


def section(text: str, heading: str) -> list[str]:
    """The lines under one heading, up to the next heading of the same level or higher."""
    lines = text.splitlines()
    start = lines.index(heading) + 1
    level = len(heading) - len(heading.lstrip("#"))
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("#") and len(lines[i]) - len(lines[i].lstrip("#")) <= level), len(lines))
    return lines[start:end]


class Words(unittest.TestCase):
    """The pages people read first say only what is true and checked."""

    def pages(self):
        return [README, WHY, INDEX]

    def test_no_banned_phrase(self):
        for page in self.pages():
            text = page.read_text(encoding="utf-8").lower()
            for phrase in BANNED:
                self.assertNotIn(phrase, text, f"{page.name} says {phrase!r}")

    def test_unique_only_with_a_date_and_a_source(self):
        for page in self.pages():
            for line in page.read_text(encoding="utf-8").splitlines():
                if "unique" in line.lower():
                    self.assertEqual(page, WHY, f"{page.name} says 'unique': {line}")
                    self.assertIn(CHECKED, line, line)
                    self.assertIn("](http", line, line)


class Readme(unittest.TestCase):
    """The first screen on GitHub: the headline, the picture, and somewhere to go next."""

    def setUp(self):
        self.text = README.read_text(encoding="utf-8")

    def test_the_headline_comes_first_and_doesnt_lean_on_ai(self):
        top = [line.replace("**", "").strip() for line in self.text.splitlines()[:15]]
        self.assertIn(HEADLINE, top)
        self.assertNotIn("AI", HEADLINE)

    def test_it_shows_the_three_names_picture(self):
        self.assertIn("](docs/assets/three-names-one-answer.svg)", self.text)
        self.assertNotIn("how-varshift-helps.svg", self.text)

    def test_it_says_where_to_go_next(self):
        self.assertIn("](https://prabirsh.github.io/VarShift/sample/report.html)", self.text)
        self.assertIn("](#quick-start)", self.text)
        self.assertIn("](docs/why-varshift.md)", self.text)
        for label in ("If you run pipelines", "If you review patients' variants", "If you're learning or on a budget"):
            self.assertIn(label, self.text)


class WhyPage(unittest.TestCase):
    def setUp(self):
        self.text = WHY.read_text(encoding="utf-8")

    def test_every_claim_found_nowhere_else_is_dated_and_sourced(self):
        bullets = [line for line in section(self.text, "## What we found nowhere else") if line.startswith("- ")]
        self.assertGreaterEqual(len(bullets), 4)
        for bullet in bullets:
            self.assertIn(CHECKED, bullet, bullet)
            self.assertIn("](http", bullet, bullet)

    def test_it_says_where_other_tools_do_better(self):
        part = "\n".join(section(self.text, "## What other tools do, and where they do better"))
        for tool in ("VEP", "VariantValidator", "LOVD", "TransVar", "PCGR", "Golden Helix", "VarSome", "Franklin"):
            self.assertIn(tool, part)

    def test_it_says_what_is_not_new_and_where_varshift_stops(self):
        for heading in ("## What isn't new", "## Where VarShift stops"):
            self.assertTrue([line for line in section(self.text, heading) if line.strip()], heading)

    def test_the_design_notes_moved_word_for_word(self):
        self.assertFalse((ROOT / "docs" / "research.md").exists())
        design = DESIGN.read_text(encoding="utf-8")
        for heading in ("## How results should be shown", "### In the terminal", "### What the interactive report has", "## Why priority works the way it does"):
            self.assertIn(heading, design)


class LandingPage(unittest.TestCase):
    """docs/index.html, served by GitHub Pages: one file that loads nothing from anywhere else."""

    def setUp(self):
        self.text = INDEX.read_text(encoding="utf-8")

    def test_it_loads_nothing_from_the_internet(self):
        lowered = self.text.lower()
        self.assertNotIn("<script", lowered, "no scripts at all")
        self.assertNotIn("@import", lowered)
        self.assertIsNone(re.search(r"url\(\s*['\"]?https?:", lowered))
        self.assertIsNone(re.search(r"<(link|img|iframe|source|video|audio)\b[^>]*(src|href)\s*=\s*['\"]?https?:", lowered))

    def test_it_says_what_it_is(self):
        self.assertRegex(self.text, r"<title>[^<]+</title>")
        self.assertRegex(self.text, r'<meta name="viewport" content="width=device-width, initial-scale=1">')
        self.assertRegex(self.text, r'<meta name="description" content="[^"]+">')
        self.assertIn('<html lang="en">', self.text)

    def test_it_carries_the_headline(self):
        flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", self.text))
        self.assertIn(HEADLINE, flat)

    def test_it_links_the_sample_that_is_really_there(self):
        self.assertIn('href="sample/report.html"', self.text)
        self.assertTrue((ROOT / "docs" / "sample" / "report.html").exists())

    def test_it_works_in_light_and_dark_and_on_github_pages(self):
        self.assertIn("prefers-color-scheme: dark", self.text)
        self.assertTrue((ROOT / "docs" / ".nojekyll").exists(), "so GitHub serves the files as they are")


class Sample(WithData):
    """The report anyone can open from the web page, before installing anything. It must never fall behind."""

    def test_the_report_was_made_by_this_varshift_and_says_it_is_sample_data(self):
        text = (SAMPLE / "report.html").read_text(encoding="utf-8")
        self.assertIn(f'"tool":"VarShift {__version__}"', text, REBUILD)
        self.assertIn(SAMPLE_NOTICE, text)

    def test_it_shows_every_review_priority(self):
        text = (SAMPLE / "report.html").read_text(encoding="utf-8")
        levels = json.loads(re.search(r'"levels":(\{[^}]*\})', text).group(1))
        self.assertEqual(sorted(levels), ["1", "2", "3", "4"], f"High, Medium, Review and Low should all appear: {levels}")
        self.assertTrue(all(count > 0 for count in levels.values()), levels)

    def test_its_columns_are_todays(self):
        with open(SAMPLE / "results.tsv", encoding="utf-8", newline="") as handle:
            header = handle.readline().rstrip("\r\n").split("\t")
        self.assertEqual(header, columns(ReportContext(installed=self.store.installed())), REBUILD)

    def test_the_workbook_is_there(self):
        with zipfile.ZipFile(SAMPLE / "results.xlsx") as archive:
            self.assertIn("xl/workbook.xml", archive.namelist())


class Picture(unittest.TestCase):
    def setUp(self):
        self.text = PICTURE.read_text(encoding="utf-8")
        self.root = ElementTree.fromstring(self.text)

    def test_it_says_in_words_what_it_shows(self):
        title, desc = self.root.find(f"{SVG}title"), self.root.find(f"{SVG}desc")
        self.assertTrue(title is not None and title.text.strip(), "a title for screen readers")
        self.assertTrue(desc is not None and len(desc.text.split()) >= 15, "a description in words")
        for name in THREE_NAMES:
            self.assertIn(name, desc.text)
        self.assertEqual(self.root.get("role"), "img")

    def test_the_names_and_the_answer_are_text(self):
        shown = " ".join("".join(node.itertext()) for node in self.root.iter(f"{SVG}text"))
        for expected in THREE_NAMES + ("a paper", "a lab report", "gnomAD", "Why this", "in ClinVar; the others aren't", "Data", "ClinVar"):
            self.assertIn(expected, shown)

    def test_it_reads_in_light_and_dark(self):
        self.assertIn("@media (prefers-color-scheme:dark)", self.text.replace(": ", ":"))
        self.assertIsNotNone(self.root.find(f"{SVG}rect"), "a background panel, so it reads on any page colour")

    def test_it_loads_nothing(self):
        self.assertEqual(re.findall(r"https?://[^\"'\s)]+", self.text), ["http://www.w3.org/2000/svg"])
        for needle in ("<image", "@import", "href="):
            self.assertNotIn(needle, self.text)


if __name__ == "__main__":
    unittest.main()
