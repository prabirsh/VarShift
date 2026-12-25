"""A setup that breaks less: every server asked first, second addresses, and carrying on past one failure.

A server on 127.0.0.1 serves the demo sources. Paths under /broken/ answer a request for headers but
fail with a server error when the file itself is asked for; /copy/ serves the same files again, as a
second address would; /error/ always answers with a server error; /nohead/ refuses requests for
headers only. A closed port stands in for a server that is down.
"""

import hashlib
import http.server
import json
import logging
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from tests.helpers import LocalServer
from tests.test_manager import DEMO_SOURCES, FIXTURES, MAPPING
from varshift.pipeline.fetch import Fetcher
from varshift.pipeline.manager import DataManager, SetupIncomplete, load_catalog


class Handler(http.server.BaseHTTPRequestHandler):
    root: Path
    requests: list = []

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self._serve(False)

    def do_GET(self):
        self._serve(True)

    def _serve(self, body):
        type(self).requests.append((self.command, self.path))
        if self.path.startswith("/error/") or (self.path.startswith("/broken/") and body):
            self.send_error(503)
            return
        if self.path.startswith("/nohead/") and not body:
            self.send_error(405)
            return
        path = self.root / self.path.rsplit("/", 1)[-1]
        if not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", f'"{hashlib.sha1(data, usedforsecurity=False).hexdigest()}"')
        self.send_header("Last-Modified", "Mon, 26 Oct 2026 13:51:56 GMT")
        self.end_headers()
        if body:
            self.wfile.write(data)


def closed_port() -> int:
    """A port nothing listens on, so a connection to it is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Served(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        logging.disable(logging.CRITICAL)
        cls.folder = tempfile.TemporaryDirectory()
        cls.www = Path(cls.folder.name) / "www"
        cls.www.mkdir()
        for name in set(MAPPING.values()):
            shutil.copy(DEMO_SOURCES / name, cls.www / name)
        shutil.copy(FIXTURES / "gencode.sample.gff3", cls.www / "gencode.gff3")
        cls.handler = type("Handler", (Handler,), {"root": cls.www, "requests": []})
        cls.server = LocalServer(("127.0.0.1", 0), cls.handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.down = f"http://127.0.0.1:{closed_port()}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.folder.cleanup()
        logging.disable(logging.NOTSET)

    def setUp(self):
        self.handler.requests.clear()

    def fetcher(self, **settings) -> Fetcher:
        return Fetcher(["127.0.0.1"], **{"retry_delay": 0.01, "allow_http_hosts": ("127.0.0.1",), "attempts": 2, **settings})

    def catalog(self, **addresses) -> dict:
        """The real catalog served from here. Each keyword replaces that source's url, or with a dict, its fields."""
        catalog = load_catalog()
        catalog["allowed_hosts"] = ["127.0.0.1"]
        for source_id, source in catalog["sources"].items():
            for key in ("list_url", "pattern", "md5_url", "md5_list", "md5", "url_template", "mirrors"):
                source.pop(key, None)
            source["url"] = f"{self.base}/{MAPPING.get(source_id, 'gencode.gff3' if source_id.startswith('gencode') else 'absent')}"
        for source_id, change in addresses.items():
            catalog["sources"][source_id].update(change if isinstance(change, dict) else {"url": change})
        return catalog

    def manager(self, catalog: dict, **settings) -> DataManager:
        folder = tempfile.mkdtemp(dir=self.folder.name)
        return DataManager(Path(folder) / "data", catalog, self.fetcher(**settings))

    def gets(self, path_end: str) -> list[str]:
        return [path for command, path in self.handler.requests if command == "GET" and path.endswith(path_end)]


class Probe(Served):
    def test_a_server_that_answers_passes(self):
        self.assertIsNone(self.fetcher().probe(f"{self.base}/civic_variants.tsv.gz"))

    def test_a_server_that_refuses_requests_for_headers_only_still_passes(self):
        """Some servers refuse HEAD; the download asks another way, so they aren't down."""
        self.assertIsNone(self.fetcher().probe(f"{self.base}/nohead/civic_variants.tsv.gz"))

    def test_a_missing_file_says_so_and_no_other_address_is_worth_trying(self):
        problem = self.fetcher().probe(f"{self.base}/absent")
        self.assertIn("has no file at that address (HTTP 404)", str(problem))
        self.assertFalse(problem.elsewhere)

    def test_a_server_error_says_so_and_another_address_may_work(self):
        problem = self.fetcher().probe(f"{self.base}/error/civic_variants.tsv.gz")
        self.assertIn("server error (HTTP 503)", str(problem))
        self.assertTrue(problem.elsewhere)

    def test_a_server_that_is_down_refuses_the_connection(self):
        problem = self.fetcher().probe(f"{self.down}/civic_variants.tsv.gz")
        self.assertEqual(str(problem), "refused the connection")
        self.assertTrue(problem.elsewhere)

    def test_a_silent_server_is_given_up_on_after_the_wait(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        held = []
        threading.Thread(target=lambda: held.append(listener.accept()), daemon=True).start()
        try:
            started = time.monotonic()
            problem = self.fetcher().probe(f"http://127.0.0.1:{listener.getsockname()[1]}/x", timeout=0.5)
            self.assertLess(time.monotonic() - started, 5)
        finally:
            for connection, _ in held:
                connection.close()
            listener.close()
        self.assertEqual(str(problem), "didn't answer within 0.5 seconds")
        self.assertTrue(problem.elsewhere)

    def test_a_host_off_the_allow_list_is_refused_without_asking_it(self):
        problem = self.fetcher().probe("https://example.org/file.gz")
        self.assertIn("allow-list", str(problem))
        self.assertFalse(problem.elsewhere)


class SecondAddresses(unittest.TestCase):
    def test_every_second_address_is_allowed_and_brings_its_own_checksum_list(self):
        catalog = load_catalog()
        allowed = set(catalog["allowed_hosts"])
        found = 0
        for source_id, source in catalog["sources"].items():
            for mirror in source.get("mirrors", []):
                found += 1
                self.assertEqual(set(mirror) - {"url", "md5_list", "md5_url"}, set(), source_id)
                for key in ("url", "md5_list", "md5_url"):
                    if key in mirror:
                        self.assertIn(urlsplit(mirror[key]).hostname, allowed, f"{source_id} {key}")
                        self.assertEqual(urlsplit(mirror[key]).scheme, "https")
                for key in ("md5_list", "md5_url"):
                    # A copy's checksum must come from the copy, or a first address that is down takes the check with it.
                    if key in source:
                        self.assertIn(key, mirror, f"{source_id} has {key} but its second address doesn't")
                        self.assertEqual(urlsplit(mirror[key]).hostname, urlsplit(mirror["url"]).hostname, source_id)
                self.assertEqual(Path(urlsplit(mirror["url"]).path).name, Path(urlsplit(source["url"]).path).name, source_id)
        self.assertEqual(found, 3)

    def test_the_genomes_have_ucsc_own_copies_and_uniprot_has_ebis(self):
        sources = load_catalog()["sources"]
        for build in ("hg19", "hg38"):
            mirror = sources[f"{build}_fasta"]["mirrors"][0]
            self.assertEqual(mirror["url"], f"https://genome-browser.s3.amazonaws.com/goldenPath/{build}/bigZips/{build}.fa.gz")
            self.assertEqual(mirror["md5_list"], f"https://genome-browser.s3.amazonaws.com/goldenPath/{build}/bigZips/md5sum.txt")
        self.assertTrue(sources["uniprot"]["mirrors"][0]["url"].startswith("https://ftp.ebi.ac.uk/pub/databases/uniprot/current_release/"))


class CheckFirst(Served):
    def test_a_server_that_is_down_is_named_before_any_download(self):
        manager = self.manager(self.catalog(uniprot=f"{self.down}/uniprot.dat.gz"))
        asked = []
        result = manager.setup(["hg19"], confirm=lambda problems: asked.append(problems) or False)
        self.assertEqual(result, [])
        self.assertEqual(len(asked), 1)
        self.assertEqual(list(asked[0]), ["uniprot"])
        self.assertEqual(asked[0]["uniprot"], "UniProt human reference proteome: 127.0.0.1 refused the connection")
        self.assertEqual([request for request in self.handler.requests if request[0] == "GET"], [], "nothing is downloaded before the answer")
        self.assertFalse((manager.data_dir / "manifest.json").exists(), "saying no changes nothing")

    def test_with_every_server_answering_nothing_is_asked(self):
        manager = self.manager(self.catalog())
        asked = []
        self.assertEqual(manager.check_sources(["civic", "genes"]), {})
        manager.setup(["hg19"], confirm=lambda problems: asked.append(problems) or True)
        self.assertEqual(asked, [])

    def test_a_server_found_down_is_not_asked_again(self):
        """Asking again would cost minutes of retries before the database could fail."""
        manager = self.manager(self.catalog(uniprot=f"{self.down}/uniprot.dat.gz"))
        asked, waits = [], []
        real_head = manager.fetcher.head
        manager.fetcher.head = lambda url: asked.append(url) or real_head(url)
        manager.fetcher._wait = lambda attempt, stop=None: waits.append(attempt)
        with self.assertRaises(SetupIncomplete):
            manager.setup(["hg19"])
        self.assertEqual(waits, [], "nothing is tried a second time")
        self.assertNotIn(f"{self.down}/uniprot.dat.gz", asked)


class CarryOn(Served):
    def test_setup_carries_on_past_a_failure_says_what_is_left_and_finishes_next_time(self):
        catalog = self.catalog(uniprot=f"{self.down}/uniprot.dat.gz")
        manager = self.manager(catalog)
        with self.assertRaises(SetupIncomplete) as caught:
            manager.setup(["hg19"])
        self.assertEqual(
            str(caught.exception),
            "Built 5 of 6. UniProt and Pfam failed: UniProt human reference proteome: 127.0.0.1 refused the connection. To finish it: varshift setup",
        )
        self.assertEqual(caught.exception.failed, {"proteins": "UniProt human reference proteome: 127.0.0.1 refused the connection"})
        self.assertEqual(len(caught.exception.done), 5)
        installed = set(manager.load_manifest()["files"])
        self.assertEqual(installed, {"genome.hg19", "genes", "civic", "transcripts.hg19", "clinvar.hg19"})
        report = json.loads(sorted((manager.data_dir / "reports").glob("setup-*.json"))[-1].read_text(encoding="utf-8"))
        self.assertEqual(report["failed"], caught.exception.failed)
        kept = [path.name for path in (manager.data_dir / "downloads").iterdir()]
        self.assertTrue([name for name in kept if name.startswith("pfam_regions__")], "a failed database's downloads are kept for next time")

        # Next time, with the server back, only the missing database is built, from the file already here.
        catalog["sources"]["uniprot"]["url"] = f"{self.base}/uniprot.dat.gz"
        self.handler.requests.clear()
        again = DataManager(manager.data_dir, catalog, self.fetcher())
        self.assertEqual([item["artifact"] for item in again.setup(["hg19"])], ["proteins"])
        self.assertEqual(self.gets("/pfam_regions.tsv.gz"), [], "the Pfam file kept from last time is used")
        self.assertEqual(self.gets("/uniprot.dat.gz"), ["/uniprot.dat.gz"])
        self.assertEqual(list((manager.data_dir / "downloads").iterdir()), [], "with everything built, the downloads go")

    def test_a_failed_genome_means_clinvar_is_not_attempted(self):
        manager = self.manager(self.catalog(hg19_fasta=f"{self.base}/absent.fa.gz"))
        with self.assertRaises(SetupIncomplete) as caught:
            manager.setup(["hg19"])
        failed = caught.exception.failed
        self.assertEqual(list(failed), ["genome.hg19", "clinvar.hg19"])
        self.assertIn("has no file at that address (HTTP 404)", failed["genome.hg19"])
        self.assertEqual(failed["clinvar.hg19"], "it needs the hg19 reference, which failed")
        self.assertTrue(str(caught.exception).startswith("Built 4 of 6. hg19 reference failed: "))
        self.assertTrue(str(caught.exception).endswith("ClinVar (hg19) failed: it needs the hg19 reference, which failed. To finish them: varshift setup"))


class Fallback(Served):
    def _proteins(self, manager: DataManager) -> None:
        manager._prepare_folders()
        manager.check_sources(["proteins"])
        manager._publish(manager.load_manifest(), manager._build("proteins", {}))

    def test_the_second_address_is_used_when_the_first_is_down(self):
        manager = self.manager(self.catalog(uniprot={"url": f"{self.down}/uniprot.dat.gz", "mirrors": [{"url": f"{self.base}/copy/uniprot.dat.gz"}]}))
        self._proteins(manager)
        self.assertIn("proteins", manager.load_manifest()["files"])
        self.assertEqual(self.gets("uniprot.dat.gz"), ["/copy/uniprot.dat.gz"])

    def test_the_second_address_is_left_alone_while_the_first_works(self):
        manager = self.manager(self.catalog(uniprot={"mirrors": [{"url": f"{self.base}/copy/uniprot.dat.gz"}]}))
        self._proteins(manager)
        self.assertEqual(self.gets("uniprot.dat.gz"), ["/uniprot.dat.gz"])
        self.assertFalse([path for _, path in self.handler.requests if path.startswith("/copy/")], "not even asked")

    def test_the_second_address_takes_over_when_the_first_fails_part_way(self):
        manager = self.manager(self.catalog(uniprot={"url": f"{self.base}/broken/uniprot.dat.gz", "mirrors": [{"url": f"{self.base}/copy/uniprot.dat.gz"}]}))
        self._proteins(manager)
        self.assertIn("proteins", manager.load_manifest()["files"])
        self.assertEqual(self.gets("uniprot.dat.gz"), ["/broken/uniprot.dat.gz", "/broken/uniprot.dat.gz", "/copy/uniprot.dat.gz"])

    def test_a_missing_file_does_not_fall_through_to_the_second_address(self):
        """A file gone from the first address may mean a new release; a copy could be the old one."""
        manager = self.manager(self.catalog(uniprot={"url": f"{self.base}/gone/absent.dat.gz", "mirrors": [{"url": f"{self.base}/copy/uniprot.dat.gz"}]}))
        with self.assertRaises(SetupIncomplete) as caught:
            manager.setup(["hg19"])
        self.assertIn("has no file at that address (HTTP 404)", caught.exception.failed["proteins"])
        self.assertFalse([path for _, path in self.handler.requests if path.startswith("/copy/")])

    def test_a_file_from_the_second_address_must_still_pass_its_checksum(self):
        manager = self.manager(self.catalog(uniprot={"url": f"{self.down}/uniprot.dat.gz", "mirrors": [{"url": f"{self.base}/copy/uniprot.dat.gz", "md5": "0" * 32}]}))
        with self.assertRaises(SetupIncomplete) as caught:
            manager.setup(["hg19"])
        self.assertIn("failed its MD5 check", caught.exception.failed["proteins"])
        self.assertFalse([path for path in (manager.data_dir / "downloads").iterdir() if path.name.startswith("uniprot__")], "the bad file is removed")


if __name__ == "__main__":
    unittest.main()
