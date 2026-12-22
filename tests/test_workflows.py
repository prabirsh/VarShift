"""The GitHub workflows, read as text: what starts them, what they may do, and that what they run exists."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


class EveryWorkflow(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self):
        """A tag can be moved to other code; a commit can't."""
        checked = 0
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for action in re.findall(r"uses:\s*(\S+)", path.read_text(encoding="utf-8")):
                self.assertRegex(action, r"^[\w./-]+@[0-9a-f]{40}$", path.name)
                checked += 1
        self.assertGreaterEqual(checked, 8)

    def test_every_tool_a_workflow_runs_exists(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for tool in re.findall(r"\btools/\w+\.py", path.read_text(encoding="utf-8")):
                self.assertTrue((ROOT / tool).is_file(), f"{path.name} runs a missing {tool}")


class LinksWeekly(unittest.TestCase):
    def setUp(self):
        self.text = read("links-weekly.yml")

    def test_it_runs_every_week_and_on_demand(self):
        self.assertRegex(self.text, r'(?m)^  schedule:\n    - cron: "\d+ \d+ \* \* [0-6]"$')
        self.assertRegex(self.text, r"(?m)^  workflow_dispatch:$")

    def test_it_may_only_read(self):
        self.assertRegex(self.text, r"(?m)^permissions:\n  contents: read$")
        self.assertEqual(self.text.count("permissions:"), 1)
        self.assertNotIn("write", self.text)

    def test_it_runs_the_link_checker(self):
        self.assertRegex(self.text, r"(?m)^      - run: python tools/check_links\.py$")


if __name__ == "__main__":
    unittest.main()
