"""tools/run_tests.py, which GitHub runs the tests with: it must fail when a test does, and name that test."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "run_tests.py"

PASSING = """
import unittest
class Good(unittest.TestCase):
    def test_fine(self):
        self.assertTrue(True)
"""
FAILING = """
import unittest
class Bad(unittest.TestCase):
    def test_wrong(self):
        self.assertEqual(3, 4, "100% sure:\\nit is three")
    def test_broken(self):
        raise KeyError("gone")
    def test_parts(self):
        for number in (1, 2):
            with self.subTest(number=number):
                self.assertEqual(number, 1)
    @unittest.expectedFailure
    def test_better_than_expected(self):
        pass
"""


class RunTests(unittest.TestCase):
    def run_on(self, on_github=True, **files):
        """Run the tool in a project of its own that has these test files. Returns its exit code, its notes and all it said."""
        project = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, project, ignore_errors=True)
        for folder in ("tools", "tests"):
            (project / folder).mkdir()
        shutil.copy(TOOL, project / "tools")
        for name, text in {"__init__": "", **files}.items():
            (project / "tests" / f"{name}.py").write_text(text, encoding="utf-8")
        environment = {name: value for name, value in os.environ.items() if name not in ("GITHUB_ACTIONS", "PYTHONPATH")}
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        if on_github:
            environment["GITHUB_ACTIONS"] = "true"
        done = subprocess.run([sys.executable, str(project / "tools" / "run_tests.py")], capture_output=True, text=True, cwd=project, env=environment, timeout=300)
        notes = [line for line in done.stdout.splitlines() if line.startswith("::error")]
        return done.returncode, notes, done.stdout + done.stderr

    def test_all_passing(self):
        code, notes, said = self.run_on(test_good=PASSING)
        self.assertEqual((code, notes), (0, []), said)
        self.assertIn("test_fine", said, "each test is listed as it runs")
        self.assertIn("Ran 1 test", said)

    def test_every_failure_is_named_with_its_error(self):
        code, notes, said = self.run_on(test_good=PASSING, test_bad=FAILING)
        self.assertEqual(code, 1, said)
        self.assertEqual(len(notes), 4, said)
        [wrong] = [note for note in notes if "test_wrong" in note]
        self.assertRegex(wrong, r"^::error title=test_wrong \(tests\.test_bad\.Bad[^)]*\)::Traceback ")
        self.assertIn("AssertionError: 3 != 4 : 100%25 sure:%0Ait is three", wrong)
        self.assertIn("KeyError: 'gone'", next(note for note in notes if "test_broken" in note))
        self.assertIn("number=2", next(note for note in notes if "test_parts" in note))
        self.assertIn("marked as an expected failure", next(note for note in notes if "test_better" in note))

    def test_a_test_file_that_does_not_load_is_a_failure(self):
        code, notes, said = self.run_on(test_good=PASSING, test_torn="import nothing_of_this_name\n")
        self.assertEqual((code, len(notes)), (1, 1), said)
        self.assertIn("nothing_of_this_name", notes[0])

    def test_finding_no_tests_is_a_failure(self):
        code, _, said = self.run_on()
        self.assertEqual(code, 1, said)

    def test_more_failures_than_github_shows_are_all_named(self):
        """GitHub keeps ten notes of a step, and its own `exit code 1` is one of them."""
        many = "import unittest\nclass Many(unittest.TestCase):\n" + "".join(f"    def test_n{number:02d}(self):\n        self.fail()\n" for number in range(30))
        code, notes, said = self.run_on(test_many=many)
        self.assertEqual((code, len(notes)), (1, 9), said)
        for number in range(30):
            self.assertEqual(sum(f"test_n{number:02d} " in note for note in notes), 1, number)

    def test_a_long_error_keeps_its_end(self):
        """The end says what went wrong. A note may hold 64 KB."""
        long = "import unittest\nclass Long(unittest.TestCase):\n    def test_long(self):\n        self.fail('x' * 200_000 + ' the reason')\n"
        code, [note], _ = self.run_on(test_long=long)
        self.assertEqual(code, 1)
        self.assertTrue(note.endswith("x the reason%0A") or note.endswith("x the reason"), note[-60:])
        self.assertLess(len(note), 10_000)

    def test_no_notes_away_from_github(self):
        code, notes, said = self.run_on(on_github=False, test_bad=FAILING)
        self.assertEqual((code, notes), (1, []))
        self.assertIn("AssertionError: 3 != 4", said)


if __name__ == "__main__":
    unittest.main()
