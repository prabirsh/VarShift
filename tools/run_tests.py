#!/usr/bin/env python3
"""Run every test, as `python -m unittest discover -s tests -t . -v` does, and name each failure on GitHub.

GitHub shows a job's log only to people who are signed in. A failed test named in a note can be read by
anyone, on the run's page, with the end of its error. Away from GitHub no notes are printed.

    python tools/run_tests.py
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOST = 9  # GitHub keeps ten error notes of a step, and adds one of its own when the step fails
LONGEST = 3000  # characters of an error, from its end, which says what went wrong


def _escaped(text: str) -> str:
    """Text as a workflow command takes it: on one line."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _note(title: str, text: str) -> str:
    title = _escaped(title).replace(":", "%3A").replace(",", "%2C")
    return f"::error title={title}::{_escaped(text)}"


def notes(result: unittest.TestResult) -> list[str]:
    """One note for each failed test. When there are too many, the last note names the rest."""
    failed = [(str(test), error.strip()[-LONGEST:]) for test, error in (*result.errors, *result.failures)]
    failed += [(str(test), "It passed, though it is marked as an expected failure.") for test in result.unexpectedSuccesses]
    if len(failed) > MOST:
        rest = failed[MOST - 1 :]
        failed[MOST - 1 :] = [(f"{len(rest)} more failed", "\n".join(name for name, _ in rest))]
    return [_note(name, error) for name, error in failed]


def main() -> int:
    os.chdir(ROOT)
    sys.path[0] = str(ROOT)  # as `python -m unittest` has it, and not this folder
    ran = unittest.main(module=None, argv=["run_tests.py", "discover", "-s", "tests", "-t", ".", "-v"], exit=False).result
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for note in notes(ran):
            print(note, flush=True)
    return 0 if ran.testsRun and ran.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
