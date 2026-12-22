"""The documentation stays honest: every warning is explained, and links and commands really exist."""

import re
import shlex
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "varshift"
DOCS = sorted(list(ROOT.glob("*.md")) + list((ROOT / "docs").glob("*.md")) + list((ROOT / "demo").glob("*.md")))
_LINK_RE = re.compile(r"\]\(([^)#\s]+)(#[^)\s]*)?\)")
_HEADING_RE = re.compile(r"^#{1,6} (.+)$", re.MULTILINE)
_HTML_LINK_RE = re.compile(r'(?:href|src)="([^"]+)"')
# VarShift's own pages on the web: docs/ as GitHub Pages serves it, and files shown on GitHub.
_OWN_PAGE_RE = re.compile(r"""https://(?:(prabirsh\.github\.io/VarShift)|github\.com/prabirsh/VarShift/blob/main)(/[^\s)"'<>#?`]*)?""")


def anchors_of(path: Path) -> set[str]:
    found = set()
    for heading in _HEADING_RE.findall(path.read_text(encoding="utf-8")):
        slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        found.add(slug)
    return found


def broken_html_links(root: Path) -> list[str]:
    """Links in the web pages under docs/ that lead to no file, or to no place in the page."""
    broken = []
    for page in sorted((root / "docs").glob("*.html")):
        text = page.read_text(encoding="utf-8")
        for link in _HTML_LINK_RE.findall(text):
            if link.startswith(("http://", "https://", "mailto:", "data:")):
                continue
            target, _, anchor = link.partition("#")
            path = (page.parent / target).resolve() if target else page
            if not path.exists():
                broken.append(f"{page.name} links to a missing file: {link}")
            elif anchor and path.suffix == ".html" and f'id="{anchor}"' not in path.read_text(encoding="utf-8"):
                broken.append(f"{page.name} links to a missing place: {link}")
            elif anchor and path.suffix == ".md" and anchor not in anchors_of(path):
                broken.append(f"{page.name} links to a missing heading: {link}")
    return broken


def missing_own_pages(root: Path) -> list[str]:
    """Addresses of VarShift's own web pages, in the README and docs, with no file behind them.

    The names are compared letter for letter, since a web server minds capitals and Windows doesn't.
    """
    files = {path.relative_to(root).as_posix() for path in root.glob("*") if path.is_file()}
    files |= {path.relative_to(root).as_posix() for folder in ("docs", "demo") for path in (root / folder).rglob("*") if path.is_file()}
    missing = []
    for page in sorted([*root.glob("*.md"), *(root / "docs").glob("*.md"), *(root / "docs").glob("*.html"), *(root / "demo").glob("*.md")]):
        for match in _OWN_PAGE_RE.finditer(page.read_text(encoding="utf-8")):
            name = (match.group(2) or "/").rstrip(".,;:").lstrip("/")
            if match.group(1):
                name = "docs/" + name
                if name.endswith("/"):
                    name += "index.html"
            if name not in files:
                missing.append(f"{page.name}: no {name} for {match.group(0)}")
    return missing


class Flags(unittest.TestCase):
    def test_every_flag_in_the_code_is_documented(self):
        documented = (ROOT / "docs" / "input-output.md").read_text(encoding="utf-8")
        found = set()
        for path in SRC.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            found.update(re.findall(r'flags\.append\("([a-zA-Z0-9_]+)"\)', text))
            found.update(re.findall(r', \["([a-z_]+)"\]', text))
        found.update(re.findall(r'"(ref_mismatch|not_annotated|symbolic_allele_skipped)"', (SRC / "batch.py").read_text(encoding="utf-8")))
        self.assertGreater(len(found), 20)
        for flag in sorted(found):
            self.assertIn(f"`{flag}`", documented, f"{flag} is raised by the code but not explained")


class Links(unittest.TestCase):
    def test_relative_links_point_at_real_files_and_headings(self):
        for doc in DOCS:
            for target, anchor in _LINK_RE.findall(doc.read_text(encoding="utf-8")):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                path = (doc.parent / target).resolve()
                self.assertTrue(path.exists(), f"{doc.name} links to a missing file: {target}")
                if anchor and path.suffix == ".md":
                    self.assertIn(anchor[1:], anchors_of(path), f"{doc.name} links to a missing heading: {target}{anchor}")

    def test_links_within_a_page_point_at_real_headings(self):
        for doc in DOCS:
            text = doc.read_text(encoding="utf-8")
            for anchor in re.findall(r"\]\(#([^)\s]+)\)", text):
                self.assertIn(anchor, anchors_of(doc), f"{doc.name} links to a missing heading: #{anchor}")

    def test_links_in_the_web_page_point_at_real_files(self):
        self.assertEqual(broken_html_links(ROOT), [])

    def test_every_address_of_our_own_web_pages_has_a_file_behind_it(self):
        self.assertEqual(missing_own_pages(ROOT), [])
        self.assertIn("https://prabirsh.github.io/VarShift/sample/report.html", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_a_wrong_link_in_the_web_page_or_to_our_own_pages_is_caught(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copytree(ROOT / "docs", root / "docs")
            (root / "demo").mkdir()
            shutil.copy(ROOT / "LICENSE", root)
            pages = "https://prabirsh.github.io/VarShift"
            (root / "README.md").write_text(
                f"[home]({pages}) [home]({pages}/) [a]({pages}/sample/report.html). [b]({pages}/sample/old.html) [c]({pages}/sample/Report.html) [d]({pages}/sample/)",
                encoding="utf-8",
            )
            self.assertEqual(broken_html_links(root), [])
            self.assertEqual(missing_own_pages(root), [
                f"README.md: no docs/sample/old.html for {pages}/sample/old.html",
                f"README.md: no docs/sample/Report.html for {pages}/sample/Report.html",
                f"README.md: no docs/sample/index.html for {pages}/sample/",
            ])
            index = root / "docs" / "index.html"
            text = index.read_text(encoding="utf-8")
            index.write_text(text.replace('href="sample/report.html"', 'href="sample/gone.html"') + '<a href="#nowhere">x</a>', encoding="utf-8")
            self.assertEqual(broken_html_links(root), ["index.html links to a missing file: sample/gone.html", "index.html links to a missing place: #nowhere"])


class Commands(unittest.TestCase):
    def test_commands_in_the_docs_are_really_accepted(self):
        """Every line starting with varshift must parse, so the docs can't drift from the code."""
        from varshift.commandline import parse
        from varshift.errors import InputError

        checked = 0
        for doc in DOCS:
            for line in doc.read_text(encoding="utf-8").splitlines():
                command = line.strip()
                if not re.match(r"^varshift [a-z]+", command):
                    continue
                command = command.split("  #")[0].strip()
                command = re.sub(r"\s{2,}\S.*$", "", command)
                with self.subTest(doc=doc.name, line=line):
                    try:
                        parse(shlex.split(command)[1:])
                    except InputError as exc:
                        self.fail(f"{doc.name}: {command}: {exc}")
                    checked += 1
        self.assertGreater(checked, 20)

    def test_every_warning_has_plain_help(self):
        from varshift.flags import FLAG_HELP

        documented = (ROOT / "docs" / "input-output.md").read_text(encoding="utf-8")
        for flag, (meaning, action) in FLAG_HELP.items():
            self.assertTrue(meaning and action, flag)
            self.assertIn(f"`{flag}`", documented, flag)

    def test_the_readme_names_every_requested_database(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in ("ClinVar", "NCBI", "HGNC", "Ensembl", "UniProt", "Pfam", "ProteinPaint", "Franklin", "COSMIC", "VarSome", "OncoKB"):
            self.assertIn(name, readme)

    def test_demo_inputs_are_all_understood(self):
        from varshift.inputs import parse_input

        for line in (ROOT / "demo" / "variants.txt").read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                parse_input(line)


class Version(unittest.TestCase):
    def test_version_is_the_same_everywhere(self):
        from varshift import __version__

        self.assertIn(f"version: {__version__}", (ROOT / "CITATION.cff").read_text(encoding="utf-8"))
        self.assertIn(f"[{__version__}]", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))


class NoPatientData(unittest.TestCase):
    def test_no_variant_files_outside_the_demo(self):
        header_only = ROOT / "tests" / "fixtures" / "gnomad.header.vcf"
        self.assertTrue(all(line.startswith("#") for line in header_only.read_text(encoding="utf-8").splitlines()))
        for pattern in ("*.vcf", "*.vcf.gz", "*.vcf.bgz"):
            for path in ROOT.rglob(pattern):
                if ".git" in path.parts or path == header_only:
                    continue
                self.assertEqual(path.relative_to(ROOT).parts[0], "demo", f"unexpected variant file: {path}")

    def test_the_demo_vcf_says_it_is_invented(self):
        text = (ROOT / "demo" / "demo.hg19.vcf").read_text(encoding="utf-8")
        self.assertIn("Not from a patient", text)


if __name__ == "__main__":
    unittest.main()
