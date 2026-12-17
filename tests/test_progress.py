"""Progress that never goes quiet: a live line at a terminal, a line every 10 seconds in a log."""

import gzip
import io
import logging
import random
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from varshift import progress
from varshift.pipeline import builders
from varshift.progress import Progress

DEMO_SOURCES = Path(__file__).resolve().parents[1] / "demo" / "sources"
MB = 1024 * 1024


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def lines_drawn(stream: io.StringIO) -> list[str]:
    """Each state of the live line, as the person sees it, without the padding that clears the last one."""
    return [part.rstrip(" ") for part in stream.getvalue().split("\r") if part.strip(" ")]


class LiveLine(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stream = io.StringIO()
        self.progress = Progress(self.stream, interactive=True, width=60, clock=self.clock, ticking=False)

    def tearDown(self):
        self.progress.close()

    def test_the_line_is_rewritten_in_place(self):
        step = self.progress.step("hg19.fa.gz", 1000 * MB)
        self.clock.now += 10
        step.advance(100 * MB)
        self.progress.tick()
        self.clock.now += 10
        step.advance(200 * MB)
        self.progress.tick()
        self.assertTrue(self.stream.getvalue().startswith("\r"))
        self.assertNotIn("\n", self.stream.getvalue())
        drawn = lines_drawn(self.stream)
        self.assertEqual(drawn[0], "hg19.fa.gz: 10% of 1,000 MB, 10.0 MB/s, about 2 min left")
        self.assertEqual(drawn[1], "hg19.fa.gz: 20% of 1,000 MB, 10.0 MB/s, about 1 min left")

    def test_the_line_never_runs_past_the_terminal(self):
        first = self.progress.step("a-file-with-a-long-name.vcf.gz", 900 * MB)
        second = self.progress.step("another-long-name.gff3.gz", 80 * MB)
        self.clock.now += 5
        first.advance(300 * MB)
        second.advance(40 * MB)
        self.progress.tick()
        for text in lines_drawn(self.stream):
            self.assertLessEqual(len(text), 59)
        self.assertTrue(lines_drawn(self.stream)[-1].endswith("..."))

    def test_steps_under_way_share_the_line(self):
        self.progress.step("clinvar.vcf.gz", 600 * MB)
        self.progress.step("building transcripts.hg19", 70 * MB, unit="input")
        self.progress.width = 200
        self.progress.tick()
        self.assertEqual(lines_drawn(self.stream)[-1], "clinvar.vcf.gz: 0% of 600 MB; building transcripts.hg19: 0 s so far")

    def test_the_line_is_cleared_when_the_last_step_ends(self):
        step = self.progress.step("hg19.fa.gz", 1000 * MB)
        self.progress.tick()
        step.finish()
        self.assertTrue(self.stream.getvalue().endswith("\r"))
        self.assertEqual(lines_drawn(self.stream), ["hg19.fa.gz: 0% of 1,000 MB"])

    def test_a_log_message_is_shown_whole_and_the_line_comes_back(self):
        root = logging.getLogger()
        handler = logging.StreamHandler(self.stream)
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        step = self.progress.step("hg19.fa.gz", 1000 * MB)
        self.assertNotIn(handler, root.handlers, "the live line takes over the handler writing to its stream")
        self.progress.tick()
        logging.getLogger("varshift.test").warning("transfer interrupted; reconnecting")
        output = self.stream.getvalue()
        before, after = output.split("transfer interrupted; reconnecting\n")
        self.assertTrue(before.endswith("\r"), "the line was cleared before the message")
        self.assertEqual(after.strip("\r "), "hg19.fa.gz: 0% of 1,000 MB")
        step.finish()
        self.assertIn(handler, root.handlers, "the handler is given back when the line goes")

    def test_a_ticker_redraws_the_line_by_itself(self):
        with mock.patch.object(progress, "LIVE_EVERY", 0.01):
            ticking = Progress(self.stream, interactive=True, width=80)
            step = ticking.step("hg19.fa.gz", 1000 * MB)
            deadline = time.monotonic() + 5
            while not lines_drawn(self.stream) and time.monotonic() < deadline:
                time.sleep(0.01)
            step.finish()
        self.assertIn("hg19.fa.gz: 0% of 1,000 MB", lines_drawn(self.stream))
        self.assertIsNone(ticking._thread)


class LogLines(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.progress = Progress(io.StringIO(), interactive=False, clock=self.clock, ticking=False)

    def tearDown(self):
        self.progress.close()

    def run_for(self, seconds: int, step=None, per_second: int = 0) -> list[str]:
        with self.assertLogs("varshift.progress", "INFO") as logs:
            logging.getLogger("varshift.progress").info("start")
            for _ in range(seconds):
                self.clock.now += 1
                if step is not None and per_second:
                    step.add(per_second)
                self.progress.tick()
        return logs.output[1:]

    def test_one_line_every_ten_seconds(self):
        step = self.progress.step("clinvar.vcf.gz", 600 * MB)
        lines = self.run_for(35, step, MB)
        self.assertEqual(len(lines), 3)
        self.assertIn("clinvar.vcf.gz: 1% of 600 MB, 1.0 MB/s, about 10 min left", lines[0])

    def test_a_short_transfer_stays_quiet(self):
        step = self.progress.step("clinvar.vcf.gz", 6 * MB)
        self.assertEqual(self.run_for(5, step, MB), [])

    def test_nothing_is_logged_when_nothing_changed(self):
        self.progress.step("building genes.hg19", unit="input")
        self.clock.now += 61
        lines = self.run_for(25)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("building genes.hg19: 1 min so far", lines[0])

    def test_nothing_is_logged_with_no_step_under_way(self):
        self.progress.step("x", MB).finish()
        self.assertEqual(self.run_for(30), [])

    def test_a_slow_step_is_logged_as_it_moves_without_waiting_for_a_tick(self):
        step = self.progress.step("hg19.fa.gz", 900 * MB)
        self.clock.now += 11
        with self.assertLogs("varshift.progress", "INFO") as logs:
            step.add(9 * MB)
        self.assertIn("hg19.fa.gz: 1% of 900 MB", logs.output[0])

    def test_a_download_that_starts_over_is_not_given_a_negative_speed(self):
        step = self.progress.step("hg19.fa.gz", 900 * MB)
        self.clock.now += 10
        step.advance(100 * MB)
        self.clock.now += 10
        step.advance(0)
        self.clock.now += 10
        step.advance(50 * MB)
        self.assertEqual(step.text(self.clock()), "hg19.fa.gz: 5% of 900 MB, 5.0 MB/s, about 3 min left")


class BuildInput(unittest.TestCase):
    """A build's step shows how much of its input has been read, with no change to the builders."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=Path(tempfile.gettempdir())))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.progress = Progress(io.StringIO(), interactive=False, ticking=False)
        self.addCleanup(self.progress.close)

    def test_reading_moves_the_step_through_its_input(self):
        source = self.folder / "big.txt.gz"
        noise = random.Random(7)
        with gzip.open(source, "wt", encoding="utf-8", newline="\n") as out:
            for number in range(150_000):
                out.write(f"{number}\t{noise.getrandbits(128):032x}\n")
        total = source.stat().st_size
        self.assertGreater(total, 2 * MB)
        with self.progress.step("building x", total, unit="input") as step:
            self.assertEqual(step.done, 0)
            with builders.open_text(source) as lines:
                self.assertEqual(next(lines), "0\t" + f"{random.Random(7).getrandbits(128):032x}\n")
                self.assertGreater(step.done, 0)
                self.assertLess(step.done, total)
                middle = step.text(time.monotonic())
                count = 1 + sum(1 for _ in lines)
            self.assertEqual(step.done, total)
        self.assertEqual(count, 150_000)
        self.assertRegex(middle, r"^building x: \d+%, about .* left$")
        self.assertIn("finishing", step.text(time.monotonic()))

    def test_a_build_of_several_files_counts_them_all(self):
        variants, evidence = DEMO_SOURCES / "civic_variants.tsv.gz", DEMO_SOURCES / "civic_evidence.tsv.gz"
        total = variants.stat().st_size + evidence.stat().st_size
        with self.progress.step("building civic.hg19", total, unit="input") as step:
            builders.build_civic(variants, evidence, self.folder / "civic.sqlite")
        self.assertEqual(step.done, total)

    def test_the_genome_build_is_counted_too(self):
        genome = DEMO_SOURCES / "hg19.windows.fa.gz"
        with self.progress.step("building genome.hg19", genome.stat().st_size, unit="input") as step:
            builders.build_genome(genome, self.folder / "hg19.fa")
        self.assertEqual(step.done, genome.stat().st_size)

    def test_files_read_outside_a_build_are_not_counted(self):
        with builders.open_text(DEMO_SOURCES / "mane.summary.txt.gz") as lines:
            self.assertTrue(next(lines))

    def test_plain_and_gzip_files_read_the_same(self):
        plain = self.folder / "plain.txt"
        plain.write_bytes(b"a\r\nb\n")
        packed = self.folder / "packed.txt.gz"
        packed.write_bytes(gzip.compress(b"a\r\nb\n"))
        for path in (plain, packed):
            with builders.open_text(path) as lines:
                self.assertEqual(list(lines), ["a\r\n", "b\n"])
            with builders.open_binary(path) as data:
                self.assertEqual(data.read(), b"a\r\nb\n")

    def test_closing_a_file_closes_what_it_opened(self):
        packed = self.folder / "packed.txt.gz"
        packed.write_bytes(gzip.compress(b"a\n"))
        with self.progress.step("building x", 1, unit="input"):
            handle = builders.open_text(packed)
            handle.close()
        packed.unlink()  # Windows refuses to remove a file that is still open


class Choosing(unittest.TestCase):
    def test_a_command_gets_its_own_progress_and_code_without_one_logs(self):
        quiet = progress.current()
        self.assertFalse(quiet.interactive)
        with Progress(io.StringIO(), interactive=True, ticking=False) as running:
            self.assertIs(progress.current(), running)
        self.assertIs(progress.current(), quiet)

    def test_only_a_terminal_gets_a_live_line(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        with mock.patch("sys.stderr", Terminal()):
            self.assertTrue(Progress.for_terminal({}).interactive)
            self.assertFalse(Progress.for_terminal({"TERM": "dumb"}).interactive)
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertFalse(Progress.for_terminal({}).interactive)


if __name__ == "__main__":
    unittest.main()
