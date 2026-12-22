"""The weekly link checker, against a small web server on this computer. Nothing here uses the internet."""

import contextlib
import http.server
import importlib.util
import io
import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from tests.helpers import LocalServer

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_links", ROOT / "tools" / "check_links.py")
check_links = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_links)


class Handler(http.server.BaseHTTPRequestHandler):
    asked: Counter = Counter()

    def log_message(self, *args):
        pass

    def _answer(self, status: int, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle(self):
        page = self.path.strip("/")
        self.asked[self.command, page] += 1
        if page == "moved":
            self._answer(301, Location="/fine")
        elif page == "page-only":  # refuses a header request, as some servers do
            self._answer(405 if self.command == "HEAD" else 200)
        elif page == "lies-to-head":
            self._answer(404 if self.command == "HEAD" else 200)
        elif page == "wakes-up":
            self._answer(200 if self.asked["GET", page] >= 2 else 503)
        else:
            self._answer({"fine": 200, "gone": 404, "browsers-only": 403, "too-many": 429, "broken": 500}[page])

    do_HEAD = do_GET = _handle


class Asking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = LocalServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.site = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.asked.clear()
        waits = mock.patch.object(check_links, "WAIT", 0)
        waits.start()
        self.addCleanup(waits.stop)

    def ask(self, page: str) -> tuple[str, str]:
        return check_links.ask(self.site + page)

    def test_a_page_that_opens_is_asked_once_by_its_header(self):
        self.assertEqual(self.ask("fine"), ("opens", ""))
        self.assertEqual(dict(Handler.asked), {("HEAD", "fine"): 1})

    def test_a_moved_page_that_still_opens_is_fine(self):
        self.assertEqual(self.ask("moved")[0], "opens")

    def test_a_server_that_refuses_or_misreads_a_header_request_is_asked_for_the_page(self):
        self.assertEqual(self.ask("page-only")[0], "opens")
        self.assertEqual(self.ask("lies-to-head")[0], "opens")

    def test_a_missing_page_is_dead(self):
        self.assertEqual(self.ask("gone"), ("dead", "answers 404"))

    def test_a_site_that_turns_programs_away_is_not_called_dead(self):
        self.assertEqual(self.ask("browsers-only"), ("refused", "answers 403"))
        self.assertEqual(self.ask("too-many"), ("refused", "answers 429"))

    def test_a_site_in_trouble_gets_three_tries(self):
        self.assertEqual(self.ask("wakes-up")[0], "opens")
        self.assertEqual(self.ask("broken"), ("no answer", "answers 500, 3 times"))
        self.assertEqual((Handler.asked["HEAD", "broken"], Handler.asked["GET", "broken"]), (1, 2))

    def test_a_site_that_is_not_there_gives_no_answer(self):
        with http.server.HTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False) as unused:
            unused.server_bind()  # a port nothing listens on, held so that nothing else takes it
            with mock.patch.object(check_links, "TIMEOUT", 0.3):
                verdict, reason = check_links.ask(f"http://127.0.0.1:{unused.server_address[1]}/")
        self.assertEqual(verdict, "no answer")
        self.assertTrue(reason.endswith(", 3 times") and len(reason) > len(", 3 times"), reason)

    def run_on(self, readme: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "README.md").write_text(readme, encoding="utf-8")
            said = io.StringIO()
            with mock.patch.object(check_links, "ROOT", Path(folder)), contextlib.redirect_stdout(said):
                return check_links.main(), said.getvalue()

    def test_a_dead_link_is_named_with_its_file_and_fails(self):
        code, said = self.run_on(f"[a]({self.site}fine) [b]({self.site}gone) [c]({self.site}browsers-only)")
        self.assertEqual(code, 1)
        self.assertIn(f"DEAD       {self.site}gone\n           answers 404; in README.md\n", said)
        self.assertIn("3 links: 1 open, 1 dead, 0 with no answer, 1 refused to a program", said)

    def test_no_answer_fails_too(self):
        code, said = self.run_on(f"[a]({self.site}broken)")
        self.assertEqual(code, 1)
        self.assertIn(f"NO ANSWER  {self.site}broken", said)

    def test_a_refusal_alone_does_not_fail(self):
        code, said = self.run_on(f"[a]({self.site}fine) [c]({self.site}browsers-only)")
        self.assertEqual(code, 0)
        self.assertIn(f"REFUSED    {self.site}browsers-only", said)


class Finding(unittest.TestCase):
    def test_addresses_come_out_of_markdown_whole(self):
        for text, expected in (
            ("([VEP docs](https://a.org/x.html)).", ["https://a.org/x.html"]),
            ("[![CI](https://a.org/badge.svg)](https://a.org/run)", ["https://a.org/badge.svg", "https://a.org/run"]),
            ("[one](https://en.wikipedia.org/wiki/Gene_(disambiguation)), two", ["https://en.wikipedia.org/wiki/Gene_(disambiguation)"]),
            ("**[Open](https://a.org/r.html)**, or see https://a.org/b.", ["https://a.org/r.html", "https://a.org/b"]),
            ("[start](https://a.org/r#quick-start) and `https://a.org/r.git`", ["https://a.org/r", "https://a.org/r.git"]),
            ('<a href="https://a.org/?a=1&amp;b=2">x</a>', ["https://a.org/?a=1&b=2"]),
            ('<svg xmlns="http://www.w3.org/2000/svg">', []),
        ):
            self.assertEqual(check_links.links_in(text), expected, text)

    def test_the_real_files_give_every_kind_of_link(self):
        where = check_links.collect(ROOT)
        self.assertIn("README.md", where["https://prabirsh.github.io/VarShift/sample/report.html"])
        self.assertIn("docs/index.html", where["https://github.com/prabirsh/VarShift"])
        self.assertFalse([url for url in where if "#" in url or url.endswith((")", ".", ",")) or "w3.org/2000" in url])
        self.assertFalse([name for names in where.values() for name in names if name.startswith("demo/sources/")])

    def test_the_sample_gives_one_link_of_each_kind(self):
        only_sample = [url for url, names in check_links.collect(ROOT).items() if all(name.startswith("docs/sample/") for name in names)]
        kinds = Counter(tuple(url.split("/")[2:4]) for url in only_sample)
        self.assertGreater(len(kinds), 15)
        self.assertEqual({count for count in kinds.values()}, {1}, kinds)


if __name__ == "__main__":
    unittest.main()
