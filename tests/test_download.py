"""Downloads in pieces over several connections, limits per server, reconnecting a silent connection,
and setup downloading the files of later databases while it builds.

A server on 127.0.0.1 answers byte ranges, counts the connections open at once, and can go silent,
ignore ranges or redirect, so each case is checked against real HTTP rather than a mock.
"""

import hashlib
import http.server
import json
import random
import select
import socket
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from tests.helpers import LocalServer
from tests.test_manager import DEMO_SOURCES, FIXTURES, MAPPING
from varshift.errors import SetupError
from varshift.pipeline import fetch
from varshift.pipeline.fetch import Fetcher
from varshift.pipeline.manager import DataManager, load_catalog
from varshift.progress import size_text

KB = 1024
MB = 1024 * 1024
SMALL_BODY = random.Random(3).randbytes(3 * MB)
OTHER_BODY = random.Random(4).randbytes(3 * MB)
ALIAS = "files.test"  # resolved to 127.0.0.1 by the tests, so a redirect can land on another host name


def still_open(connection) -> bool:
    """Whether the client still holds this connection. Its close arrives before any connection it opens next."""
    try:
        return not select.select([connection], [], [], 0)[0] or connection.recv(1, socket.MSG_PEEK) != b""
    except (OSError, ValueError):  # closed on this side
        return False


class Handler(http.server.BaseHTTPRequestHandler):
    files: dict = {}
    honour_ranges = True
    advertise_ranges = True
    stalls: list = []  # for each GET in turn: the bytes sent before the connection goes silent
    silent_for = 1.5
    stalled = threading.Event()  # set once a connection has sent its bytes and gone silent
    body_delay = 0.0
    header_delay = 0.0
    log: list = []
    active: set = set()  # the connections being answered, or not yet seen to close
    most = 0
    together = 0  # hold every answer until this many connections have been open at once
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self._answer(head=True)

    def do_GET(self):
        cls = type(self)
        with cls.lock:
            cls.active.add(self.connection)
            cls.most = max(cls.most, sum(map(still_open, cls.active)))
        try:
            self._answer(head=False)
        finally:
            self._wait_for_close()
            with cls.lock:
                cls.active.discard(self.connection)

    def _wait_for_close(self):
        """Count a connection as open until the client closes it, not only until its answer is sent."""
        try:
            self.connection.settimeout(5)
            while self.connection.recv(4096):
                pass
        except OSError:
            pass

    def _answer(self, head):
        cls = type(self)
        host = (self.headers.get("Host") or "").split(":")[0]
        with cls.lock:
            cls.log.append((self.command, host, self.path, self.headers.get("Range"), self.headers.get("If-Range")))
        if self.path.startswith("/to-alias/"):
            self.send_response(302)
            self.send_header("Location", f"http://{ALIAS}:{self.server.server_address[1]}/{self.path.split('/', 2)[2]}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = cls.files.get(self.path)
        if body is None:
            self.send_error(404)
            return
        if cls.header_delay and not head:
            time.sleep(cls.header_delay)
        start, end = 0, len(body) - 1
        requested = self.headers.get("Range")
        if requested and cls.honour_ranges:
            first, _, last = requested.split("=", 1)[1].partition("-")
            start = int(first)
            end = int(last) if last else len(body) - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("ETag", '"v1"')
        self.send_header("Last-Modified", "Mon, 26 Oct 2026 13:51:56 GMT")
        if cls.advertise_ranges:
            self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        if head:
            return
        payload = body[start : end + 1]
        with cls.lock:
            stall = cls.stalls.pop(0) if cls.stalls else None
        given_up = time.monotonic() + 10
        while cls.most < cls.together:
            if time.monotonic() > given_up:
                cls.together = 0  # they never will be; the test then fails on `most` without waiting at every answer
            time.sleep(0.01)
        if cls.body_delay:
            time.sleep(cls.body_delay)
        try:
            if stall is not None:
                self.wfile.write(payload[:stall])
                self.wfile.flush()
                cls.stalled.set()
                time.sleep(cls.silent_for)
                self.connection.close()
                return
            self.wfile.write(payload)
        except OSError:
            pass  # the client gave up on this connection, as it should after silence


class Served(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.handler = type("Served", (Handler,), {})
        cls.server = LocalServer(("127.0.0.1", 0), cls.handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        handler = self.handler
        handler.files = {"/small.bin": SMALL_BODY, "/other.bin": OTHER_BODY}
        handler.honour_ranges = True
        handler.advertise_ranges = True
        handler.stalls = []
        handler.silent_for = 1.5
        handler.stalled = threading.Event()
        handler.body_delay = 0.0
        handler.header_delay = 0.0
        handler.log = []
        handler.active, handler.most, handler.together = set(), 0, 0
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        # Small pieces keep the tests quick; one test below uses the real sizes.
        for name, value in (("PIECE_SIZE", 256 * KB), ("PIECES_FROM", 1 * MB)):
            patcher = mock.patch.object(fetch, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fetcher(self, connections=None, stall=10, attempts=6, hosts=("127.0.0.1",)):
        """A long stall limit, so a busy computer isn't taken for a silent server; the tests of silence set a short one."""
        connections = {"127.0.0.1": 3} if connections is None else connections
        return Fetcher(list(hosts), retry_delay=0.01, allow_http_hosts=tuple(hosts), attempts=attempts, stall=stall, connections=connections)

    def gets(self, path="/small.bin"):
        return [entry for entry in self.handler.log if entry[0] == "GET" and entry[2] == path]


class Pieces(Served):
    def test_a_large_file_comes_in_pieces_over_several_connections(self):
        self.handler.body_delay, self.handler.together = 0.2, 3
        meta = self.fetcher().download(f"{self.base}/small.bin", self.root / "a", 10 * MB)
        self.assertEqual((self.root / "a").read_bytes(), SMALL_BODY)
        self.assertEqual(meta["sha256"], hashlib.sha256(SMALL_BODY).hexdigest())
        ranges = sorted(entry[3] for entry in self.gets())
        expected = sorted(f"bytes={start}-{start + 256 * KB - 1}" for start in range(0, 3 * MB, 256 * KB))
        self.assertEqual(ranges, expected, "each piece is asked for once, by its own range")
        self.assertEqual(self.handler.most, 3, "three connections at once, the allowance for this host")
        self.assertTrue(all(entry[4] == '"v1"' for entry in self.gets()), "each piece names the version it belongs to")

    def test_the_real_sizes_split_a_60_mb_file_into_16_mb_pieces(self):
        body = random.Random(5).randbytes(60 * MB)
        self.handler.files["/big.bin"] = body
        self.handler.body_delay = 0.1
        with mock.patch.object(fetch, "PIECE_SIZE", 16 * MB), mock.patch.object(fetch, "PIECES_FROM", 50 * MB):
            self.fetcher({"127.0.0.1": 4}).download(f"{self.base}/big.bin", self.root / "big", 100 * MB)
        self.assertEqual(hashlib.sha256((self.root / "big").read_bytes()).digest(), hashlib.sha256(body).digest())
        self.assertEqual(len(self.gets("/big.bin")), 4)
        self.assertLessEqual(self.handler.most, 4)

    def test_a_file_below_the_threshold_comes_on_one_connection(self):
        self.handler.files["/tiny.bin"] = SMALL_BODY[: 512 * KB]
        self.fetcher().download(f"{self.base}/tiny.bin", self.root / "t", 10 * MB)
        self.assertEqual([entry[3] for entry in self.gets("/tiny.bin")], [None])

    def test_a_host_allowed_one_connection_gets_one(self):
        self.fetcher({}).download(f"{self.base}/small.bin", self.root / "b", 10 * MB)
        self.assertEqual([entry[3] for entry in self.gets()], [None])
        self.assertEqual((self.root / "b").read_bytes(), SMALL_BODY)

    def test_two_files_at_once_share_the_hosts_allowance(self):
        self.handler.body_delay, self.handler.together = 0.05, 2
        fetcher = self.fetcher({"127.0.0.1": 2})
        failures = []

        def fetch_one(name):
            try:
                fetcher.download(f"{self.base}/{name}.bin", self.root / name, 10 * MB)
            except Exception as exc:  # reported below, so a failure in a thread can't pass unseen
                failures.append(exc)

        threads = [threading.Thread(target=fetch_one, args=(name,)) for name in ("small", "other")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        self.assertEqual((self.root / "small").read_bytes(), SMALL_BODY)
        self.assertEqual((self.root / "other").read_bytes(), OTHER_BODY)
        self.assertEqual(self.handler.most, 2, "never more than the host's allowance, across both files")

    def test_a_download_stopped_half_way_asks_only_for_the_missing_pieces(self):
        partial = self.root / "c.part"
        done = [0, 2, 3, 7]
        image = bytearray(len(SMALL_BODY))
        for index in done:
            start = index * 256 * KB
            image[start : start + 256 * KB] = SMALL_BODY[start : start + 256 * KB]
        partial.write_bytes(bytes(image))
        record = {"fingerprint": '"v1"', "url": f"{self.base}/small.bin", "piece_size": 256 * KB, "pieces": done}
        (self.root / "c.part.json").write_text(json.dumps(record), encoding="utf-8")
        self.fetcher().download(f"{self.base}/small.bin", self.root / "c", 10 * MB)
        self.assertEqual((self.root / "c").read_bytes(), SMALL_BODY)
        asked = {int(entry[3].split("=")[1].split("-")[0]) // (256 * KB) for entry in self.gets()}
        self.assertEqual(asked, set(range(12)) - set(done))

    def test_a_part_file_from_one_connection_is_carried_on_in_pieces(self):
        partial = self.root / "d.part"
        partial.write_bytes(SMALL_BODY[: 600 * KB])
        (self.root / "d.part.json").write_text(json.dumps({"fingerprint": '"v1"', "url": "x"}), encoding="utf-8")
        self.fetcher().download(f"{self.base}/small.bin", self.root / "d", 10 * MB)
        self.assertEqual((self.root / "d").read_bytes(), SMALL_BODY)
        asked = {int(entry[3].split("=")[1].split("-")[0]) // (256 * KB) for entry in self.gets()}
        self.assertEqual(asked, set(range(2, 12)), "the two whole pieces already there are kept")

    def test_pieces_of_an_older_version_are_dropped(self):
        partial = self.root / "e.part"
        partial.write_bytes(b"\0" * len(SMALL_BODY))
        record = {"fingerprint": '"v0"', "url": "x", "piece_size": 256 * KB, "pieces": list(range(11))}
        (self.root / "e.part.json").write_text(json.dumps(record), encoding="utf-8")
        self.fetcher().download(f"{self.base}/small.bin", self.root / "e", 10 * MB)
        self.assertEqual((self.root / "e").read_bytes(), SMALL_BODY)
        self.assertEqual(len(self.gets()), 12)

    def aliased(self):
        """Resolve ALIAS to 127.0.0.1, so a redirect can land on a host with another name."""
        real = socket.getaddrinfo

        def resolve(host, *args, **kwargs):
            return real("127.0.0.1" if host == ALIAS else host, *args, **kwargs)

        return mock.patch("socket.getaddrinfo", resolve)

    def test_checking_a_redirected_file_never_asks_for_its_contents(self):
        """Older Pythons, such as 3.12, follow a redirected HEAD with a GET, which starts sending the whole file."""
        with self.aliased():
            remote = self.fetcher(hosts=("127.0.0.1", ALIAS)).head(f"{self.base}/to-alias/small.bin")
        self.assertEqual([entry[0] for entry in self.handler.log], ["HEAD", "HEAD"])
        self.assertEqual((remote.host, remote.size, remote.ranges), (ALIAS, len(SMALL_BODY), True))
        self.assertEqual(remote.url, f"{self.base}/to-alias/small.bin", "the original address is kept for the pieces")

    def test_a_redirect_gets_the_allowance_of_the_host_it_lands_on(self):
        self.handler.body_delay, self.handler.together = 0.2, 3
        fetcher = self.fetcher({ALIAS: 3}, hosts=("127.0.0.1", ALIAS))
        with self.aliased():
            fetcher.download(f"{self.base}/to-alias/small.bin", self.root / "f", 10 * MB)
        self.assertEqual((self.root / "f").read_bytes(), SMALL_BODY)
        landed = [entry for entry in self.gets() if entry[1] == ALIAS]
        asked = [entry for entry in self.handler.log if entry[0] == "GET" and entry[2] == "/to-alias/small.bin"]
        self.assertEqual(len(landed), 12)
        self.assertEqual(len(asked), 12, "each piece goes through the original address, as a signed redirect expires")
        self.assertEqual(self.handler.most, 3)


class NoRanges(Served):
    def test_a_server_that_ignores_ranges_gets_one_connection(self):
        self.handler.honour_ranges = False
        self.handler.advertise_ranges = False
        self.fetcher().download(f"{self.base}/small.bin", self.root / "a", 10 * MB)
        self.assertEqual((self.root / "a").read_bytes(), SMALL_BODY)
        self.assertEqual(len(self.gets()), 1)

    def test_a_server_that_stops_answering_ranges_is_read_again_on_one_connection(self):
        self.handler.honour_ranges = False  # it says it can, then sends the whole file to every piece
        with self.assertLogs("varshift.fetch", "WARNING") as logs:
            self.fetcher().download(f"{self.base}/small.bin", self.root / "b", 10 * MB)
        self.assertEqual((self.root / "b").read_bytes(), SMALL_BODY)
        self.assertIn("one connection", "\n".join(logs.output))
        self.assertIsNone(self.gets()[-1][3], "the last request asks for the whole file")


class Silence(Served):
    def test_a_silent_connection_is_reopened_where_it_stopped(self):
        self.handler.stalls = [50_000]
        self.fetcher(stall=1).download(f"{self.base}/small.bin", self.root / "a", 10 * MB)
        self.assertEqual((self.root / "a").read_bytes(), SMALL_BODY)
        starts = [int(entry[3].split("=")[1].split("-")[0]) for entry in self.gets()]
        self.assertIn(50_000, [start % (256 * KB) for start in starts], "the piece was asked for again from where it stopped")
        self.assertEqual(len(starts), 13)

    def test_silence_with_nothing_new_six_times_in_a_row_gives_up_naming_the_server(self):
        self.handler.stalls = [0] * 6
        self.handler.silent_for = 1.0
        with self.assertRaises(SetupError) as caught:
            self.fetcher({}, stall=0.2).download(f"{self.base}/small.bin", self.root / "b", 10 * MB)
        message = str(caught.exception)
        self.assertIn("127.0.0.1", message)
        self.assertIn("6 tries in a row", message)
        self.assertEqual(len(self.gets()), 6)

    def test_silence_after_new_data_each_time_never_gives_up(self):
        self.handler.stalls = [100_000] * 8
        self.fetcher({}, stall=0.2).download(f"{self.base}/small.bin", self.root / "c", 10 * MB)
        self.assertEqual((self.root / "c").read_bytes(), SMALL_BODY)
        self.assertGreaterEqual(len(self.gets()), 9, "past the six tries it allows when nothing new comes")

    def test_silence_in_pieces_follows_the_same_rule(self):
        self.handler.stalls = [0] * 30
        self.handler.silent_for = 1.0
        with self.assertRaises(SetupError) as caught:
            self.fetcher({"127.0.0.1": 2}, stall=0.2).download(f"{self.base}/small.bin", self.root / "d", 10 * MB)
        self.assertIn("6 tries in a row", str(caught.exception))

    def test_a_server_slow_to_answer_is_not_taken_for_a_silent_one(self):
        self.handler.header_delay = 1.5
        self.fetcher({}, stall=1).download(f"{self.base}/small.bin", self.root / "e", 10 * MB)
        self.assertEqual(len(self.gets()), 1, "the wait for the first answer is longer than the wait between blocks")

    def test_a_stream_reconnects_after_silence(self):
        self.handler.stalls = [70_000, 0]
        with self.fetcher({}, stall=0.2).stream(f"{self.base}/small.bin", 10 * MB) as stream:
            collected = b"".join(iter(lambda: stream.read(64 * KB), b""))
        self.assertEqual(collected, SMALL_BODY)


class Stopping(Served):
    """setup stops the downloads still running when it ends early; what arrived is kept for next time."""

    def stopped(self, stop, name, **fetcher):
        with self.assertRaises(fetch.Stopped):
            self.fetcher(**fetcher).download(f"{self.base}/small.bin", self.root / name, 10 * MB, stop=stop)
        self.assertFalse((self.root / name).exists(), "a stopped download is never taken for a whole one")
        self.handler.log, self.handler.stalls, self.handler.body_delay = [], [], 0.0

    def test_a_download_in_pieces_keeps_the_pieces_it_finished(self):
        self.handler.body_delay = 0.2
        stop, save = threading.Event(), fetch._save_json

        def save_and_stop(path, data):
            save(path, data)
            if data.get("pieces"):
                stop.set()  # as soon as one piece is recorded

        with mock.patch.object(fetch, "_save_json", save_and_stop):
            self.stopped(stop, "a")
        finished = json.loads((self.root / "a.part.json").read_text(encoding="utf-8"))["pieces"]
        self.assertTrue(0 < len(finished) < 12, finished)
        self.fetcher().download(f"{self.base}/small.bin", self.root / "a", 10 * MB)
        self.assertEqual((self.root / "a").read_bytes(), SMALL_BODY)
        self.assertEqual(len(self.gets()), 12 - len(finished), "only the missing pieces are asked for")

    def test_a_download_stopped_before_its_first_piece_starts_over(self):
        """The part file already has its full size by then, but holds only zeros."""
        self.handler.stalls = [1000] * 3
        self.stopped(self.handler.stalled, "a")
        self.assertEqual((self.root / "a.part").stat().st_size, len(SMALL_BODY))
        self.fetcher().download(f"{self.base}/small.bin", self.root / "a", 10 * MB)
        self.assertTrue((self.root / "a").read_bytes() == SMALL_BODY, "zeros were taken for the file")
        self.assertEqual(len(self.gets()), 12)

    def test_a_full_sized_part_file_with_no_record_of_its_pieces_is_not_trusted(self):
        """Left by a VarShift that didn't record that yet, whether the next try uses pieces or one connection."""
        for name, connections in (("a", None), ("b", {})):
            with self.subTest(connections=connections):
                fetcher = self.fetcher(connections)
                remote = fetcher.head(f"{self.base}/small.bin")
                (self.root / f"{name}.part").write_bytes(bytes(len(SMALL_BODY)))
                (self.root / f"{name}.part.json").write_text(json.dumps({"fingerprint": remote.fingerprint(), "url": remote.url}), encoding="utf-8")
                fetcher.download(f"{self.base}/small.bin", self.root / name, 10 * MB)
                self.assertTrue((self.root / name).read_bytes() == SMALL_BODY, "zeros were taken for the file")

    def test_a_download_on_one_connection_keeps_what_arrived(self):
        self.handler.stalls = [100_000]
        self.stopped(self.handler.stalled, "b", connections={})
        kept = (self.root / "b.part").read_bytes()
        self.assertTrue(0 < len(kept) <= 100_000, len(kept))
        self.assertEqual(kept, SMALL_BODY[: len(kept)])
        self.fetcher({}).download(f"{self.base}/small.bin", self.root / "b", 10 * MB)
        self.assertEqual((self.root / "b").read_bytes(), SMALL_BODY)
        self.assertEqual([entry[3] for entry in self.gets()], [f"bytes={len(kept)}-"])


def demo_files() -> dict:
    """The demo sources, by the path the test server answers them at."""
    files = {f"/{name}": (DEMO_SOURCES / name).read_bytes() for name in set(MAPPING.values())}
    files["/gencode.gff3"] = (FIXTURES / "gencode.sample.gff3").read_bytes()
    return files


def demo_catalog(base: str) -> dict:
    """The real catalog, with every core source served by the test server."""
    catalog = load_catalog()
    catalog["allowed_hosts"] = ["127.0.0.1"]
    for source_id, source in catalog["sources"].items():
        for key in ("list_url", "pattern", "md5_url", "md5_list", "md5", "url_template", "mirrors"):
            source.pop(key, None)
        name = MAPPING.get(source_id, "gencode.gff3" if source_id.startswith("gencode") else "absent")
        source["url"] = f"{base}/{name}"
    return catalog


def files_of(catalog: dict, databases: list[str]) -> set[str]:
    return {urlsplit(catalog["sources"][source]["url"]).path.lstrip("/") for name in databases for source in catalog["artifacts"][name]["sources"]}


class TimedFetcher(Fetcher):
    """Notes when each download starts and ends."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.times: list = []
        self._noting = threading.Lock()

    def download(self, url, dest, *args, **kwargs):
        began = time.monotonic()
        try:
            return super().download(url, dest, *args, **kwargs)
        finally:
            with self._noting:
                self.times.append((urlsplit(url).path.lstrip("/"), began, time.monotonic()))


class TimedManager(DataManager):
    """Notes when each database starts and ends building."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.builds: list = []

    def _build_files(self, name, *args, **kwargs):
        began = time.monotonic()
        try:
            return super()._build_files(name, *args, **kwargs)
        finally:
            self.builds.append((name, began, time.monotonic()))


class SetupDownloadsAhead(unittest.TestCase):
    """One setup of both builds of the demo data, from a server slow enough for downloads to overlap."""

    @classmethod
    def setUpClass(cls):
        cls.handler = type("Ahead", (Handler,), {"files": demo_files(), "log": [], "stalls": [], "body_delay": 0.2, "active": set(), "most": 0, "together": 3})
        cls.server = LocalServer(("127.0.0.1", 0), cls.handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.folder = tempfile.TemporaryDirectory()
        cls.catalog = demo_catalog(f"http://127.0.0.1:{cls.server.server_address[1]}")
        fetcher = TimedFetcher(["127.0.0.1"], retry_delay=0.01, allow_http_hosts=("127.0.0.1",), connections={"127.0.0.1": 4})
        cls.manager = TimedManager(Path(cls.folder.name) / "data", cls.catalog, fetcher)
        cls.plan = cls.manager._plan(["hg19", "hg38"])
        cls.installed = cls.manager.setup(["hg19", "hg38"])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.folder.cleanup()

    def test_building_one_database_overlaps_downloading_the_next(self):
        first, began, ended = self.manager.builds[0]
        later = files_of(self.catalog, self.plan[1:]) - files_of(self.catalog, [first])
        overlapping = [name for name, start, end in self.manager.fetcher.times if name in later and start < ended and end > began]
        self.assertTrue(overlapping, f"while {first} was built, no file of a later database was coming in")

    def test_databases_are_still_built_one_at_a_time_in_plan_order(self):
        self.assertEqual([name for name, _, _ in self.manager.builds], self.plan)
        for (_, _, ended), (_, began, _) in zip(self.manager.builds, self.manager.builds[1:]):
            self.assertLessEqual(ended, began)
        self.assertEqual([item["artifact"] for item in self.installed], self.plan)

    def test_no_more_than_three_files_at_once(self):
        self.assertEqual(self.handler.most, 3, "three at once, though the server would allow four")

    def test_a_file_two_databases_share_is_downloaded_once(self):
        for path in ("/mane.summary.txt.gz", "/variant_summary.txt.gz"):
            gets = [entry for entry in self.handler.log if entry[0] == "GET" and entry[2] == path]
            self.assertEqual(len(gets), 1, path)

    def test_the_downloads_are_cleared_away_at_the_end(self):
        self.assertEqual(list((self.manager.data_dir / "downloads").iterdir()), [])


class Ahead(Served):
    def setUp(self):
        super().setUp()
        self.handler.files.update(demo_files())
        self.catalog = demo_catalog(self.base)

    def manager(self, connections):
        return DataManager(self.root / "data", json.loads(json.dumps(self.catalog)), self.fetcher(connections))

    def test_one_database_fetches_its_files_at_once_within_the_servers_allowance(self):
        """As update and add do."""
        self.handler.body_delay, self.handler.together = 0.2, 2
        manager = self.manager({"127.0.0.1": 2})
        manager._prepare_folders()
        manager._build("genes", {})
        asked = {entry[2].lstrip("/") for entry in self.handler.log if entry[0] == "GET"}
        self.assertEqual(asked, files_of(self.catalog, ["genes"]))
        self.assertEqual(self.handler.most, 2, "its five files, two at a time as the server allows")

    def test_too_little_space_for_all_the_files_stops_setup_before_any_download(self):
        manager = self.manager({"127.0.0.1": 4})
        total = sum(len(self.handler.files[f"/{name}"]) for name in files_of(self.catalog, manager._plan(["hg19"])))
        needed = total + max(total // 2, 16 * MB)
        # Room for any one file, but not for all of them.
        usage = namedtuple("Usage", "total used free")(10**12, 0, needed - 1)
        with mock.patch.object(fetch.shutil, "disk_usage", return_value=usage), self.assertRaises(SetupError) as caught:
            manager.setup(["hg19"])
        self.assertIn(f"about {size_text(needed)} needed for the downloads", str(caught.exception))
        self.assertEqual([entry for entry in self.handler.log if entry[0] == "GET"], [], "nothing was downloaded")


class Allowances(unittest.TestCase):
    def test_the_catalog_names_how_many_connections_each_server_gets(self):
        catalog = load_catalog()
        connections = catalog["connections"]
        for host in ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com", "genome-browser.s3.amazonaws.com"):
            self.assertEqual(connections[host], 4, host)
        for host in ("ftp.ncbi.nlm.nih.gov", "ftp.ncbi.nih.gov", "ftp.ebi.ac.uk"):
            self.assertEqual(connections[host], 2, host)
        self.assertNotIn("hgdownload.soe.ucsc.edu", connections, "UCSC asks for one connection at a time")
        for host, count in connections.items():
            self.assertIn(host, catalog["allowed_hosts"])
            self.assertIn(count, (1, 2, 3, 4), host)

    def test_setup_uses_them(self):
        manager = DataManager(Path(tempfile.gettempdir()) / "unused")
        self.assertEqual(manager.fetcher.connections, load_catalog()["connections"])


if __name__ == "__main__":
    unittest.main()
