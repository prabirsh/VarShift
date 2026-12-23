"""Careful file transfer: HTTPS only, a host allow-list, resume, retries and integrity checks."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import logging
import os
import queue
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .. import __version__, progress
from ..errors import SetupError

log = logging.getLogger("varshift.fetch")

CHUNK = 1024 * 1024
# Tries in a row that bring nothing new before a transfer is given up. A try that brings anything resets the count.
ATTEMPTS = 6
# The wait for a server's first answer. Some build the file when asked, so it is generous.
TIMEOUT = 60
# Once a server has answered, a connection silent for this long is closed and opened again where it stopped.
STALL_SECONDS = 20
# A file at least this large, from a server that answers byte ranges and allows more than one
# connection, is fetched as pieces of this size over several connections at once.
PIECES_FROM = 50 * 1024 * 1024
PIECE_SIZE = 16 * 1024 * 1024
_USER_AGENT = f"VarShift/{__version__} (reference data setup)"
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
# Failures worth another try. http.client.IncompleteRead, from a chunked reply cut short, is an
# HTTPException rather than an OSError, so it is named here.
_TRANSIENT = (urllib.error.URLError, socket.timeout, ConnectionError, ssl.SSLError, http.client.HTTPException)


@dataclass
class RemoteInfo:
    url: str
    size: int | None
    etag: str
    last_modified: str
    host: str = ""  # the server that answered, after any redirect
    ranges: bool = False  # whether it said it answers requests for part of the file

    def fingerprint(self) -> str:
        return self.etag or self.last_modified or (str(self.size) if self.size else "")


class HostSlots:
    """The connections each server may have open at once, shared by every transfer of one Fetcher."""

    def __init__(self, allowance: Callable[[str], int]):
        self._allowance = allowance
        self._lock = threading.Lock()
        self._semaphores: dict[str, threading.BoundedSemaphore] = {}

    def _semaphore(self, host: str) -> threading.BoundedSemaphore:
        with self._lock:
            if host not in self._semaphores:
                self._semaphores[host] = threading.BoundedSemaphore(self._allowance(host))
            return self._semaphores[host]

    def acquire(self, host: str) -> None:
        self._semaphore(host).acquire()

    def release(self, host: str) -> None:
        self._semaphore(host).release()

    @contextmanager
    def take(self, host: str):
        self.acquire(host)
        try:
            yield
        finally:
            self.release(host)


class _NoRanges(Exception):
    """The server answered a request for part of the file with something else."""


class Stopped(SetupError):
    """The run a download belonged to ended before it did. What arrived is kept, so the next run carries on."""


class Unreachable(SetupError):
    """A server stayed silent, broke off or kept answering with errors through every try.

    A second address for the same file may still work. A file that is missing, or one that fails
    its checksum, raises a plain SetupError, which no other address can put right.
    """


class NoSpace(SetupError):
    """The disk lacks room for what is about to be downloaded or built."""


@dataclass(frozen=True)
class Unanswered:
    """Why a server can't be used right now, in a few words, and whether another address for the file may work."""

    reason: str
    elsewhere: bool

    def __str__(self) -> str:
        return self.reason


class Fetcher:
    def __init__(
        self,
        allowed_hosts: list[str],
        retry_delay: float = 2.0,
        allow_http_hosts: tuple[str, ...] = (),
        attempts: int = ATTEMPTS,
        timeout: float = TIMEOUT,
        stall: float | None = None,
        connections: dict[str, int] | None = None,
    ):
        self.allowed_hosts = set(allowed_hosts)
        self.retry_delay = retry_delay
        self.attempts = attempts
        self.timeout = timeout
        self.stall = STALL_SECONDS if stall is None else stall
        self.connections = dict(connections or {})
        self._slots = HostSlots(self.allowance)
        # Only the test suite passes this, for a server it runs on 127.0.0.1.
        self.allow_http_hosts = set(allow_http_hosts)
        self._roots_asked: set[str] = set()
        self._opener = self._make_opener()

    def allowance(self, host: str) -> int:
        """How many connections at once a server may have, across every file being fetched."""
        return max(1, int(self.connections.get(host, 1)))

    def _make_opener(self):
        return urllib.request.build_opener(
            _CheckedRedirect(self._check_url),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )

    def _check_url(self, url: str) -> None:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme == "http" and host in self.allow_http_hosts:
            return
        if parts.scheme != "https":
            raise SetupError(f"refusing a non-HTTPS address: {url}")
        if host not in self.allowed_hosts:
            raise SetupError(f"refusing a host that is not on the allow-list: {host}")

    def _request(self, url: str, headers: dict | None = None, method: str = "GET", timeout: float | None = None):
        self._check_url(url)
        request = urllib.request.Request(url, method=method, headers={"User-Agent": _USER_AGENT, **(headers or {})})
        wait = self.timeout if timeout is None else timeout
        try:
            return self._opener.open(request, timeout=wait)
        except urllib.error.URLError as exc:
            if not (isinstance(exc.reason, ssl.SSLCertVerificationError) and self._ask_windows_for_root(url)):
                raise
        return self._opener.open(request, timeout=wait)

    def _ask_windows_for_root(self, url: str) -> bool:
        """Windows adds a trusted root only when its own client first needs it, and Python can't trigger that.

        So after a refusal, curl.exe from System32 visits the host once. Python then checks the certificate
        itself, as strictly as before. On any other system this does nothing and the refusal stands.
        """
        host = urlsplit(url).hostname
        curl = _windows_curl()
        if curl is None or host in self._roots_asked:
            return False
        self._roots_asked.add(host)
        log.info("  asking Windows for the certificate root of %s", host)
        subprocess.run([str(curl), "-sI", "-m", "30", f"https://{host}/"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        self._opener = self._make_opener()
        return True

    def probe(self, url: str, timeout: float | None = None) -> Unanswered | None:
        """Ask a server once whether it answers for this file: None if it does, else why not.

        One try, so a server that is down costs seconds rather than the minutes of a download's
        retries. The wait for an answer is the same as a download's first try. A server that
        refuses requests for headers alone has still answered, as a download asks another way.
        """
        wait = self.timeout if timeout is None else timeout
        parts = urlsplit(url)
        if not (parts.scheme == "http" and parts.hostname in self.allow_http_hosts):
            if parts.scheme != "https":
                return Unanswered("is not an HTTPS address", False)
            if parts.hostname not in self.allowed_hosts:
                return Unanswered("is not on the allow-list of servers VarShift may use", False)
        try:
            with self._request(url, method="HEAD", timeout=wait):
                return None
        except urllib.error.HTTPError as exc:
            exc.close()
            return _unanswered_http(exc.code)
        except SetupError as exc:  # a redirect to an address VarShift refuses
            return Unanswered(f"sent VarShift elsewhere ({exc})", False)
        except (OSError, http.client.HTTPException) as exc:
            return _unanswered_connection(exc, wait)

    def head(self, url: str) -> RemoteInfo:
        for attempt in range(1, self.attempts + 1):
            try:
                with self._request(url, method="HEAD") as response:
                    return _remote_info(url, response)
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code in (403, 405, 501):
                    return self._head_by_range(url)
                if _permanent(exc):
                    raise SetupError(_refused(url, exc)) from exc
                if attempt == self.attempts:
                    raise Unreachable(f"cannot reach {url}: {exc}") from exc
                self._wait(attempt)
            except _TRANSIENT as exc:
                if attempt == self.attempts:
                    raise Unreachable(f"cannot reach {url}: {exc}") from exc
                self._wait(attempt)
        raise Unreachable(f"cannot reach {url}")

    def _head_by_range(self, url: str) -> RemoteInfo:
        """Some servers refuse HEAD. Ask for one byte instead, and read the same headers."""
        try:
            with self._request(url, headers={"Range": "bytes=0-0"}) as response:
                info = _remote_info(url, response)
                total = response.headers.get("Content-Range", "").rpartition("/")[2]
                info.size = int(total) if total.isdigit() else None
                info.ranges = response.status == 206
                return info
        except _TRANSIENT as exc:
            _close(exc)
            if _permanent(exc):
                raise SetupError(_refused(url, exc)) from exc
            raise Unreachable(f"cannot reach {url}: {exc}") from exc

    def read_text(self, url: str, max_bytes: int = 4 * 1024 * 1024) -> str:
        for attempt in range(1, self.attempts + 1):
            try:
                with self._request(url) as response:
                    body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise SetupError(f"{url} is larger than expected")
                return body.decode("utf-8", "replace")
            except _TRANSIENT as exc:
                _close(exc)
                if _permanent(exc):
                    raise SetupError(_refused(url, exc)) from exc
                if attempt == self.attempts:
                    raise Unreachable(f"cannot read {url}: {exc}") from exc
                self._wait(attempt)
        raise Unreachable(f"cannot read {url}")

    def resolve_listing(self, list_url: str, pattern: str) -> str:
        """Find the file in a directory listing that matches pattern; the newest name wins."""
        listing = self.read_text(list_url, 8 * 1024 * 1024)
        names = sorted(set(re.findall(rf'href="({pattern})"', listing)), key=_version_key)
        if not names:
            raise SetupError(f"no file matching {pattern} at {list_url}; the source layout may have changed")
        return urljoin(list_url, names[-1])

    def download(
        self, url: str, dest: Path, max_bytes: int, expected_md5: str | None = None, stop: threading.Event | None = None, expected_sha256: str | None = None
    ) -> dict:
        """Fetch url to dest, resuming a partial file. Returns what was fetched and its checksums.

        A file that doesn't have the checksum expected of it is removed.
        Setting `stop` ends the download within a moment, raising Stopped. A read already waiting on
        a silent server ends when the stall limit runs out.
        """
        partial = dest.with_name(dest.name + ".part")
        meta_path = dest.with_name(dest.name + ".part.json")
        remote = self.head(url)
        if remote.size is not None and remote.size > max_bytes:
            raise SetupError(f"{url} is {remote.size:,} bytes, over the {max_bytes:,} byte limit set for it")
        check_free_space(dest.parent, remote.size or 0)

        record = _load_json(meta_path)
        if partial.exists() and record.get("fingerprint") != remote.fingerprint():
            partial.unlink()  # the file changed on the server; a resume would mix two versions
        elif partial.exists() and "pieces" not in record and remote.size and partial.stat().st_size >= remote.size:
            partial.unlink()  # its size says whole, but pieces stopped before the first was recorded look the same
        if not partial.exists():
            record = {}
        record.update(fingerprint=remote.fingerprint(), url=url)
        _save_json(meta_path, record)

        host = remote.host or urlsplit(url).hostname or ""
        in_pieces = bool(remote.size and remote.size >= PIECES_FROM and remote.ranges and self.allowance(host) > 1)
        with progress.current().step(_file_name(url), remote.size) as step:
            if in_pieces and not self._fetch_pieces(url, remote, host, partial, meta_path, record, step, stop):
                log.warning("%s stopped answering requests for part of %s; fetching it again on one connection", host, _file_name(url))
                in_pieces = False
                partial.unlink(missing_ok=True)
            if not in_pieces:
                if "pieces" in record:
                    partial.unlink(missing_ok=True)  # pieces fetched earlier leave gaps, so one connection starts over
                    record = {"fingerprint": remote.fingerprint(), "url": url}
                    _save_json(meta_path, record)
                self._fetch_whole(url, remote, host, partial, max_bytes, step, stop)

        size = partial.stat().st_size
        if remote.size is not None and size != remote.size:
            raise SetupError(f"{url}: expected {remote.size:,} bytes, got {size:,}")
        md5, sha256 = _checksums(partial)
        if expected_md5 and md5 != expected_md5:
            partial.unlink()
            meta_path.unlink(missing_ok=True)
            raise SetupError(f"{url} failed its MD5 check (expected {expected_md5}, got {md5}); the file was removed")
        if expected_sha256 and sha256 != expected_sha256:
            partial.unlink()
            meta_path.unlink(missing_ok=True)
            raise SetupError(f"{url} failed its SHA-256 check (expected {expected_sha256}, got {sha256}); the file was removed")
        # A matching checksum already proves the file is whole, and unpacking a genome just to check it takes minutes.
        if _is_gzip(partial) and not (expected_md5 or expected_sha256):
            _test_gzip(partial)
        os.replace(partial, dest)
        meta_path.unlink(missing_ok=True)
        return {
            "url": url,
            "size": size,
            "etag": remote.etag,
            "last_modified": remote.last_modified,
            "md5": md5,
            "sha256": sha256,
            "md5_verified": bool(expected_md5),
        }

    def _fetch_whole(self, url: str, remote: RemoteInfo, host: str, partial: Path, max_bytes: int, step, stop: threading.Event | None = None) -> None:
        """Fetch the file on one connection, carrying on from the end of what is already there."""
        stuck = 0
        while True:
            _check_stop(url, stop)
            have = partial.stat().st_size if partial.exists() else 0
            if remote.size is not None and have >= remote.size:
                return
            headers = {"Range": f"bytes={have}-"} if have else {}
            began = written = have
            try:
                with self._slots.take(host), self._request(url, headers=headers) as response:
                    if have and response.status != 206:
                        began = written = 0  # the server ignored the range request, so start over
                    self._quiet_limit(response)
                    step.advance(written)
                    with open(partial, "ab" if written else "wb") as out:
                        while block := response.read1(CHUNK):
                            written += len(block)
                            if written > max_bytes:
                                raise SetupError(f"{url} grew past the {max_bytes:,} byte limit set for it")
                            out.write(block)
                            step.advance(written)
                            _check_stop(url, stop)
                if remote.size is None or written >= remote.size:
                    return
                problem: object = f"the connection closed at {written:,} of {remote.size:,} bytes"
            except (*_TRANSIENT, OSError) as exc:
                _close(exc)
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 416:
                    partial.unlink(missing_ok=True)
                elif _permanent(exc):
                    raise SetupError(_refused(url, exc)) from exc
                problem = exc
            stuck = self._carry_on(url, host, problem, written > began, stuck, stop)

    def _fetch_pieces(self, url: str, remote: RemoteInfo, host: str, partial: Path, meta_path: Path, record: dict, step, outer: threading.Event | None = None) -> bool:
        """Fetch the file as pieces over several connections, recording each finished piece for a resume.

        Returns False when the server stops answering requests for part of the file, so the caller
        can fetch it on one connection instead. `outer` is the download's own stop.
        """
        size = remote.size or 0
        pieces = [(start, min(start + PIECE_SIZE, size) - 1) for start in range(0, size, PIECE_SIZE)]
        done = _pieces_done(partial, record, pieces)
        # Recorded before the file gets its full size, since from then on its size says nothing about what arrived.
        record.update(piece_size=PIECE_SIZE, pieces=sorted(done))
        _save_json(meta_path, record)
        with open(partial, "r+b" if partial.exists() else "wb") as out:
            out.truncate(size)
        todo: queue.SimpleQueue[int] = queue.SimpleQueue()
        for index in range(len(pieces)):
            if index not in done:
                todo.put(index)
        lock = threading.Lock()
        moving: dict[int, int] = {}
        finished = sum(end - start + 1 for index, (start, end) in enumerate(pieces) if index in done)
        step.advance(finished)
        stop = threading.Event()
        failures: list[BaseException] = []

        def report(index: int, count: int) -> None:
            with lock:
                moving[index] = count
                step.advance(finished + sum(moving.values()))

        def piece_done(index: int) -> None:
            nonlocal finished
            with lock:
                start, end = pieces[index]
                moving.pop(index, None)
                finished += end - start + 1
                done.add(index)
                record["pieces"] = sorted(done)
                _save_json(meta_path, record)
                step.advance(finished + sum(moving.values()))

        def work() -> None:
            try:
                with open(partial, "r+b") as out:
                    while not stop.is_set():
                        try:
                            index = todo.get_nowait()
                        except queue.Empty:
                            return
                        if self._fetch_piece(url, remote, host, pieces[index], out, lambda count, index=index: report(index, count), stop):
                            piece_done(index)
            except BaseException as exc:  # handed to the caller's thread below
                failures.append(exc)
                stop.set()

        workers = [threading.Thread(target=work, name=f"varshift-piece-{n}", daemon=True) for n in range(min(self.allowance(host), todo.qsize()))]
        for worker in workers:
            worker.start()
        try:
            for worker in workers:
                # A join with no time limit can't be interrupted by Ctrl+C on Windows.
                while worker.is_alive():
                    worker.join(0.1)
                    if outer is not None and outer.is_set():
                        stop.set()
        except BaseException:
            stop.set()
            raise
        real = [exc for exc in failures if not isinstance(exc, _NoRanges)]
        if real:
            raise real[0]
        _check_stop(url, outer)
        if failures:
            return False
        if len(done) < len(pieces):
            raise SetupError(f"download of {url} ended with {len(pieces) - len(done)} of its {len(pieces)} pieces missing")
        return True

    def _fetch_piece(self, url: str, remote: RemoteInfo, host: str, piece: tuple[int, int], out, report, stop: threading.Event) -> bool:
        """Fetch one piece into its place in the file. Each try asks the original address again, since
        the address a server redirects to can be signed to expire. Returns False if told to stop."""
        start, end = piece
        position = start
        stuck = 0
        while position <= end:
            if stop.is_set():
                return False
            headers = {"Range": f"bytes={position}-{end}"}
            if remote.etag and not remote.etag.startswith("W/"):
                headers["If-Range"] = remote.etag  # a changed file comes back whole, which stops the pieces
            began = position
            try:
                with self._slots.take(host), self._request(url, headers=headers) as response:
                    if response.status != 206 or _content_range(response) != (position, end, remote.size):
                        raise _NoRanges(f"{host} answered HTTP {response.status} to a request for bytes {position}-{end}")
                    self._quiet_limit(response)
                    while position <= end and not stop.is_set():
                        block = response.read1(min(CHUNK, end - position + 1))
                        if not block:
                            break
                        out.seek(position)
                        out.write(block)
                        position += len(block)
                        report(position - start)
                if position > end:
                    break
                problem: object = f"the connection closed at {position - start:,} of {end - start + 1:,} bytes of a piece"
            except (*_TRANSIENT, OSError) as exc:
                _close(exc)
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 416:
                    raise _NoRanges(f"{host} refused a request for bytes {position}-{end}") from exc
                if _permanent(exc):
                    raise SetupError(_refused(url, exc)) from exc
                problem = exc
            if stop.is_set():
                return False
            stuck = self._carry_on(url, host, problem, position > began, stuck, stop)
        out.flush()  # into the system's hands before the piece is recorded as done
        return True

    def _carry_on(self, url: str, host: str, problem: object, moved: bool, stuck: int, stop: threading.Event | None = None) -> int:
        """After a broken or silent connection: go again at once if it brought anything new, else wait a little.

        Returns how many tries in a row have brought nothing. At self.attempts the transfer fails.
        The wait ends early if `stop` is set; the caller then stops.
        """
        if moved:
            log.warning("connection to %s broke (%s); carrying on from where it stopped", host, problem)
            return 0
        stuck += 1
        if stuck >= self.attempts:
            raise Unreachable(f"download of {url} failed: {stuck} tries in a row brought nothing from {host} (last: {problem})")
        log.warning("nothing from %s (%s); trying again", host, problem)
        self._wait(stuck, stop)
        return stuck

    def _quiet_limit(self, response) -> None:
        """Once a server has answered, give up on a connection silent for self.stall seconds.

        The first answer may take longer, as some servers build the file when asked. http.client
        keeps the socket out of reach, so it is found through the response's reader. If that ever
        changes, the longer first-answer wait stays in force.
        """
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is not None:
            try:
                sock.settimeout(self.stall)
            except OSError:
                pass

    def stream(self, url: str, max_bytes: int) -> "ResumingStream":
        """A readable stream for a file too large to keep; it reconnects where it left off."""
        remote = self.head(url)
        if remote.size is not None and remote.size > max_bytes:
            raise SetupError(f"{url} is {remote.size:,} bytes, over the {max_bytes:,} byte limit set for it")
        return ResumingStream(self, remote)

    def _wait(self, attempt: int, stop: threading.Event | None = None) -> None:
        delay = self.retry_delay * 2 ** (attempt - 1)
        if stop is None:
            time.sleep(delay)
        else:
            stop.wait(delay)


def _check_stop(url: str, stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise Stopped(f"download of {url} stopped; what arrived is kept for next time")


def _file_name(url: str) -> str:
    return Path(urlsplit(url).path).name or url


class ResumingStream(io.RawIOBase):
    def __init__(self, fetcher: Fetcher, remote: RemoteInfo):
        super().__init__()
        self._fetcher = fetcher
        self.remote = remote
        self._offset = 0
        self._response = None
        self._failures = 0
        self._digest = hashlib.sha256()
        self._host = remote.host or urlsplit(remote.url).hostname or ""
        self._slot_held = False
        self._step = progress.current().step(_file_name(remote.url), remote.size)

    def readable(self) -> bool:
        return True

    def _connect(self) -> None:
        headers = {"Range": f"bytes={self._offset}-"} if self._offset else {}
        if self._offset and self.remote.etag:
            headers["If-Range"] = self.remote.etag
        self._fetcher._slots.acquire(self._host)
        self._slot_held = True
        try:
            self._response = self._fetcher._request(self.remote.url, headers=headers)
            if self._offset and self._response.status != 206:
                raise SetupError(f"{self.remote.url} changed during the transfer; run the step again")
            self._fetcher._quiet_limit(self._response)
        except BaseException:
            self._close_response()
            raise

    def readinto(self, buffer) -> int:
        while True:
            try:
                if self._response is None:
                    self._connect()
                count = self._response.readinto(buffer)
                self._failures = 0
            except (*_TRANSIENT, OSError) as exc:
                _close(exc)
                if _permanent(exc):
                    raise SetupError(_refused(self.remote.url, exc)) from exc
                self._failures += 1
                self._close_response()
                if self._failures >= self._fetcher.attempts:
                    raise Unreachable(
                        f"transfer of {self.remote.url} failed: {self._failures} tries in a row brought nothing from {self._host} (last: {exc})"
                    ) from exc
                log.warning("transfer interrupted at %s bytes (%s); reconnecting", f"{self._offset:,}", exc)
                self._fetcher._wait(self._failures)
                continue
            if count == 0 and self.remote.size is not None and self._offset < self.remote.size:
                self._failures += 1
                self._close_response()
                if self._failures >= self._fetcher.attempts:
                    raise Unreachable(f"{self.remote.url} ended early at {self._offset:,} bytes")
                self._fetcher._wait(self._failures)
                continue
            self._offset += count
            self._digest.update(memoryview(buffer)[:count])
            self._step.advance(self._offset)
            return count

    def _close_response(self) -> None:
        if self._response is not None:
            try:
                self._response.close()
            except OSError:
                pass
            self._response = None
        if self._slot_held:
            self._slot_held = False
            self._fetcher._slots.release(self._host)

    def close(self) -> None:
        self._close_response()
        self._step.finish()
        super().close()

    def metadata(self) -> dict:
        return {
            "url": self.remote.url,
            "size": self._offset,
            "etag": self.remote.etag,
            "last_modified": self.remote.last_modified,
            "sha256": self._digest.hexdigest(),
            "streamed": True,
        }


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Hold a redirect to the same rules as the first address."""

    def __init__(self, check):
        self._check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._check(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and req.get_method() == "HEAD":
            # Older Pythons, such as 3.12, follow a redirected HEAD with a GET, which starts sending the whole file.
            new.method = "HEAD"
        return new


def _permanent(exc: BaseException) -> bool:
    """An HTTP answer that asking again won't change: the file isn't there, or isn't ours to fetch."""
    return isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500 and exc.code not in (408, 416, 425, 429)


def _refused(url: str, exc: urllib.error.HTTPError) -> str:
    return (
        f"{url} answered HTTP {exc.code} ({exc.reason}), which won't change by asking again, so VarShift stopped trying. "
        "The source may have moved; a newer VarShift may know where"
    )


def _unanswered_http(code: int) -> Unanswered | None:
    """What an HTTP error to a request for headers says of a server; None when it still answered."""
    if code in (403, 405, 501):
        return None  # it refuses requests for headers alone, and a download asks another way
    if code in (404, 410):
        return Unanswered(f"has no file at that address (HTTP {code})", False)
    if code in (408, 425, 429):
        return Unanswered(f"is turning requests away for now (HTTP {code})", True)
    if 400 <= code < 500:
        return Unanswered(f"refused the request (HTTP {code})", False)
    if code >= 500:
        return Unanswered(f"answered with a server error (HTTP {code})", True)
    return Unanswered(f"answered HTTP {code}", True)


def _unanswered_connection(exc: BaseException, wait: float) -> Unanswered:
    """What a failed connection says of a server. Any of these may pass, or not happen at another address."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException) else exc
    if isinstance(reason, ConnectionRefusedError):
        return Unanswered("refused the connection", True)
    if isinstance(reason, TimeoutError):  # socket.timeout too, which is the same class
        return Unanswered(f"didn't answer within {wait:g} seconds", True)
    if isinstance(reason, socket.gaierror):
        return Unanswered("was not found: looking up its name failed", True)
    if isinstance(reason, ssl.SSLError):
        return Unanswered(f"failed the secure connection check ({reason})", True)
    return Unanswered(f"broke off the connection ({reason})", True)


def _close(exc: BaseException) -> None:
    """An HTTP error holds the server's answer open until closed."""
    if isinstance(exc, urllib.error.HTTPError):
        exc.close()


def _remote_info(url: str, response) -> RemoteInfo:
    length = response.headers.get("Content-Length")
    answered_from = getattr(response, "url", "") or url
    return RemoteInfo(
        url,
        int(length) if length else None,
        response.headers.get("ETag", "") or "",
        response.headers.get("Last-Modified", "") or "",
        urlsplit(answered_from).hostname or "",
        "bytes" in (response.headers.get("Accept-Ranges", "") or "").lower(),
    )


def _content_range(response) -> tuple[int, int, int | None] | None:
    """The first byte, last byte and file size a 206 answer says it holds."""
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", (response.headers.get("Content-Range", "") or "").strip())
    if match is None:
        return None
    first, last, total = match.groups()
    return int(first), int(last), None if total == "*" else int(total)


def _pieces_done(partial: Path, record: dict, pieces: list[tuple[int, int]]) -> set[int]:
    """The pieces already in a part file: as recorded, or the whole pieces at the start of one fetched on one connection."""
    if not partial.exists():
        return set()
    if "pieces" in record:
        if record.get("piece_size") != PIECE_SIZE:
            return set()
        return {index for index in record["pieces"] if isinstance(index, int) and 0 <= index < len(pieces)}
    have = partial.stat().st_size
    return {index for index, (_, end) in enumerate(pieces) if end < have}


def _windows_curl() -> Path | None:
    if os.name != "nt":
        return None
    curl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    return curl if curl.is_file() else None


def md5_from_list(text: str, file_name: str) -> str | None:
    """Pull one file's MD5 from the 'hash  name' lists that UCSC and NCBI publish."""
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and _MD5_RE.match(fields[0].lower()):
            if Path(fields[-1].lstrip("*")).name == file_name:
                return fields[0].lower()
    return None


def _version_key(name: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def check_free_space(folder: Path, needed: int, what: str = "the next file", margin: int | None = None) -> None:
    """Refuse to start when the folder lacks room for `needed` bytes and a margin.

    The margin is half as much again, unless it is given because `needed` is everything there will be.
    """
    free = shutil.disk_usage(folder).free
    margin = max(needed // 2, 16 * 1024**2) if margin is None else margin
    if free < needed + margin:
        raise NoSpace(f"not enough disk space in {folder}: {progress.size_text(free)} free, about {progress.size_text(needed + margin)} needed for {what}")


def _checksums(path: Path) -> tuple[str, str]:
    md5 = hashlib.md5(usedforsecurity=False)
    sha256 = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(CHUNK):
            md5.update(block)
            sha256.update(block)
    return md5.hexdigest(), sha256.hexdigest()


def _is_gzip(path: Path) -> bool:
    with open(path, "rb") as handle:
        return handle.read(2) == b"\x1f\x8b"


def _test_gzip(path: Path) -> None:
    """Read the whole archive once, which makes gzip verify its stored CRC."""
    try:
        with gzip.open(path, "rb") as handle:
            while handle.read(CHUNK):
                pass
    except (OSError, EOFError) as exc:
        path.unlink(missing_ok=True)
        raise SetupError(f"{path.name} is a damaged gzip file ({exc}); it was removed, run the step again") from exc


def _load_json(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_json(path: Path, data: dict) -> None:
    """Write whole or not at all, so a run stopped mid-write leaves the last good record."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)
