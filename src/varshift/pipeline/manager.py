"""First setup, weekly update and rollback of the local data.

The rule for every change: build beside the current data, test the new file, and only then switch.
A failed download, build or test leaves what is already installed untouched.
"""

from __future__ import annotations

import io
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from .. import __version__, progress, quickstart
from ..builds import BUILDS, primary_contigs
from ..errors import DataError, SetupError, VarShiftError
from ..genome import Genome, open_build_genome, slice_name
from ..progress import duration_label
from ..store import DB_DIR, DOWNLOAD_DIR, GENOME_DIR, MANIFEST, SCHEMA_VERSION, DataStore, db_path, named_file, read_manifest
from ..advanced import ACCEPT, ALIAS, OWN_FILE, artifact_names, get_database
from . import advanced_builders, builders, changes, pack, runlog
from .fingerprint import fingerprint
from .fetch import CHUNK, Fetcher, NoSpace, RemoteInfo, Unreachable, check_free_space, md5_from_list
from .lock import DataLock, LockHeld

log = logging.getLogger("varshift.data")

SCORE_DIR = "scores"
SNAPSHOT_DIR = "snapshots"
STAGING_DIR = "staging"
REPORT_DIR = "reports"
# Data folders updated by earlier versions kept the old files in snapshots/; they can still go back to them.
KEEP_SNAPSHOTS = 2
# Installed once and never updated, so they keep their fixed names. Everything else gets a new name per build.
FIXED_KINDS = ("genome", "liftover")
# Built with the whole genome at hand, because a position anywhere has to be checked against it.
GENOME_READERS = ("clinvar", "cosmic", "spliceai", "dbsnp", "thousand_genomes", "gnomad")
# Earlier versions of each database kept for rollback, and updates remembered for undoing.
KEEP_HISTORY = 2
KEEP_RUNS = 2
# Windows won't replace the manifest at the moment another process reads it, so a save tries again.
SAVE_TRIES = 5
SAVE_WAIT = 0.2
# A new database may not shrink past this share of the one it replaces.
SHRINK_LIMIT = 0.9
_GATE_METRIC = {
    "clinvar": "rows",
    "transcripts": "refseq",
    "genes": "genes",
    "proteins": "reviewed_proteins",
    "civic": "variants",
    "dbsnp": "rows",
    "thousand_genomes": "rows",
    "gnomad": "rows",
    "gnomad_sv": "rows",
    "revel": "rows",
    "alphamissense": "rows",
    "hotspots": "rows",
    "clingen_variants": "rows",
}
# A source that sends no version headers is simply read again after this long.
RECHECK_DAYS = 7
# Files downloaded at once while databases build; each server is held to its own allowance as well.
AHEAD = 3
# How long a run that ends early waits for its downloads to stop. What arrived is kept either way.
AHEAD_CLOSE_WAIT = 5.0
# The same after Ctrl+C. Most stop within a moment; one waiting on a silent server is left to end with the program.
AHEAD_STOP_WAIT = 2.0
# Servers asked at once whether they answer, before setup downloads anything.
PROBES = 8
# Room left over after installing from the pack, whose sizes are all known beforehand.
PACK_MARGIN = 256 * 1024**2


def load_catalog() -> dict:
    text = resources.files("varshift").joinpath("data/sources.json").read_text(encoding="utf-8")
    return json.loads(text)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class UpdateItem:
    artifact: str
    policy: str
    changed: list[str] = field(default_factory=list)
    error: str = ""
    action: str = "none"
    detail: str = ""
    # For a database with something new: every file its rebuild downloads, by source (None when the
    # server doesn't say), and how long its last build took, not counting the download.
    sizes: dict = field(default_factory=dict)
    build_seconds: float | None = None
    # A build prepared earlier is of the release the server has now, so approving it is just a switch.
    ready: bool = False
    # What the server has now is the release you went back from with varshift rollback.
    undone: bool = False


@dataclass
class PackNeeds:
    """What a setup from the packs costs: bytes to download first, bytes that follow in the background, and bytes on disk at the end.

    `built_here` names what no pack has, which is built from its sources, for people.
    """

    now: int
    later: int
    disk: int
    built_here: list[str]


def download_total(items: list[UpdateItem]) -> tuple[int, bool]:
    """Bytes these updates download, a file two of them share counted once, and whether every size is known."""
    sizes = {source: size for item in items for source, size in item.sizes.items()}
    return sum(size for size in sizes.values() if size), all(sizes.values())


class SetupIncomplete(SetupError):
    """Setup built what it could, and these databases failed. Running setup again builds only those.

    `done` lists what was built, `failed` gives each failed database with why, `total` is how many
    there were to build, and `titles` names each failed database for people.
    """

    def __init__(self, done: list[dict], failed: dict[str, str], total: int, titles: dict[str, str]):
        self.done = list(done)
        self.failed = dict(failed)
        self.total = total
        self.titles = dict(titles)
        super().__init__(self.summary())

    def summary(self, command: str = "varshift setup") -> str:
        """One line for people: what was built, why each failure happened, and the command that finishes it."""
        reasons = ". ".join(f"{self.titles.get(name, name)} failed: {reason.rstrip('.')}" for name, reason in self.failed.items())
        return f"Built {len(self.done)} of {self.total}. {reasons}. To finish {'it' if len(self.failed) == 1 else 'them'}: {command}"


@dataclass
class _Wanted:
    """A file a build needs: where it goes, what its server says of it, or why that couldn't be found out.

    `address` is the second address the file comes from, when it doesn't come from the first.
    """

    source_id: str
    url: str = ""
    dest: Path | None = None
    remote: RemoteInfo | None = None
    failure: SetupError | None = None
    address: dict | None = None


class _Ahead:
    """Jobs run a few at a time on background threads, each result taken when it is needed.

    Leaving the with block tells the jobs still running to stop, and waits for them, so none is still
    changing the data folder when its lock is let go. After Ctrl+C the wait is short, and the threads
    are daemons, so they never keep the program from ending. A download stopped that way carries on
    the next time.
    """

    def __init__(self, workers: int = AHEAD):
        self.stop = threading.Event()
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._futures: dict[str, Future] = {}
        self._threads = [threading.Thread(target=self._work, name=f"varshift-ahead-{n}", daemon=True) for n in range(workers)]
        for thread in self._threads:
            thread.start()

    def __enter__(self) -> _Ahead:
        return self

    def __exit__(self, kind, *_) -> None:
        self.close(AHEAD_STOP_WAIT if kind is KeyboardInterrupt else AHEAD_CLOSE_WAIT)

    def submit(self, key: str, job: Callable[[threading.Event], object]) -> None:
        """Queue a job, which is given the stop signal. A key already queued is not queued again."""
        if key not in self._futures:
            self._futures[key] = Future()
            self._jobs.put((self._futures[key], job))

    def result(self, key: str):
        """The job's result, once it has one; raises what the job raised."""
        future = self._futures[key]
        while True:
            try:
                return future.result(timeout=0.2)  # a wait with no limit can't be interrupted by Ctrl+C on Windows
            except FutureTimeout:
                continue

    def busy(self) -> set[str]:
        """The keys of the jobs not finished yet."""
        return {key for key, future in self._futures.items() if not future.done()}

    def _work(self) -> None:
        while (item := self._jobs.get()) is not None:
            future, job = item
            if self.stop.is_set() or not future.set_running_or_notify_cancel():
                future.cancel()
                continue
            try:
                future.set_result(job(self.stop))
            except BaseException as exc:  # handed to whoever takes the result
                future.set_exception(exc)

    def close(self, wait: float) -> None:
        """Stop the jobs still running, waiting up to `wait` seconds for them to finish."""
        self.stop.set()
        for _ in self._threads:
            self._jobs.put(None)
        deadline = time.monotonic() + wait
        for thread in self._threads:
            while thread.is_alive() and (left := deadline - time.monotonic()) > 0:
                thread.join(min(left, 0.1))  # one long wait can't be interrupted by Ctrl+C on Windows


class DataManager:
    def __init__(self, data_dir: Path, catalog: dict | None = None, fetcher: Fetcher | None = None):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.catalog = catalog or load_catalog()
        self.fetcher = fetcher or Fetcher(self.catalog["allowed_hosts"], connections=self.catalog.get("connections"))
        self.manifest_path = self.data_dir / MANIFEST
        # What check_sources found: sources no address answered for, with why, and the second
        # address to use for a source whose first didn't answer.
        self._unanswered: dict[str, str] = {}
        self._addresses: dict[str, dict] = {}

    # manifest
    def load_manifest(self) -> dict:
        if self.manifest_path.is_file():
            manifest = read_manifest(self.manifest_path)
            manifest.setdefault("files", {})
            return manifest
        return {"schema": SCHEMA_VERSION, "builds": [], "created": utc_now(), "files": {}}

    def _save_manifest(self, manifest: dict) -> None:
        manifest["updated"] = utc_now()
        manifest["varshift_version"] = __version__
        temp = self.manifest_path.with_suffix(".json.tmp")
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(manifest, handle, indent=2, sort_keys=True)
            handle.write("\n")
        # Replacing the manifest whole is the switch: a reader sees all of the old one or all of the new.
        for attempt in range(1, SAVE_TRIES + 1):
            try:
                os.replace(temp, self.manifest_path)
                return
            except PermissionError:
                if attempt == SAVE_TRIES:
                    raise
                time.sleep(SAVE_WAIT)

    def _prepare_folders(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.data_dir.chmod(0o700)
        except OSError:
            pass
        for name in (DB_DIR, GENOME_DIR, SCORE_DIR, DOWNLOAD_DIR, STAGING_DIR, REPORT_DIR):
            (self.data_dir / name).mkdir(exist_ok=True)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the data folder's lock. When the download of the whole genome has it, say so and how long that has left."""
        with ExitStack() as held:
            try:
                held.enter_context(DataLock(self.data_dir / ".lock"))
            except LockHeld as exc:
                if not quickstart.under_way(self.data_dir):
                    raise
                raise LockHeld(f"{quickstart.follows(self.data_dir, self.load_manifest())} This can start once that is done.") from exc
            yield

    # planning
    def _plan(self, builds: list[str]) -> list[str]:
        order = ["genes", "civic", "proteins"]
        for build in builds:
            order.insert(0, f"genome.{build}")
            order.append(f"transcripts.{build}")
            order.append(f"clinvar.{build}")
        if set(builds) >= set(BUILDS):
            order.extend(["liftover.hg19_hg38", "liftover.hg38_hg19"])
        return order

    def _artifact_paths(self, name: str, entry: dict | None = None) -> list[Path]:
        """The files of an artifact. Given its manifest entry, a database is the file the entry names.

        A database this version doesn't know, as in a folder a newer VarShift updated, is taken to be one database file.
        """
        if name not in self.catalog["artifacts"]:
            return [db_path(self.data_dir, name, entry)]
        kind = self.catalog["artifacts"][name]["kind"]
        if kind == "genome":
            build = self.catalog["artifacts"][name]["build"]
            fasta = named_file(self.data_dir, GENOME_DIR, f"{build}.fa", entry)
            return [fasta, Path(str(fasta) + ".fai")]
        if kind == "phylop":
            return [named_file(self.data_dir, SCORE_DIR, f"{name}.bw", entry)]
        return [db_path(self.data_dir, name, entry)]

    def _versioned_path(self, name: str, version: str) -> Path:
        """Where a new build of a database goes: beside the current file, under a name with its version."""
        fixed = self._artifact_paths(name)[0]
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", version).strip(".-") or "new"
        stem = f"{name}.{safe}"
        path, number = fixed.with_name(f"{stem}{fixed.suffix}"), 1
        while path.exists():
            number += 1
            path = fixed.with_name(f"{stem}-{number}{fixed.suffix}")
        return path

    def _source_url(self, source_id: str, chrom: str = "") -> str:
        source = self.catalog["sources"][source_id]
        if "url" in source:
            return source["url"]
        if "list_url" in source:
            return self.fetcher.resolve_listing(source["list_url"], source["pattern"])
        return source["url_template"].format(chrom=chrom)

    # downloads
    def _files_of(self, databases: list[str]) -> list[str]:
        """The sources these databases download whole, each once, in order."""
        return list(
            dict.fromkeys(
                source_id
                for name in databases
                for source_id in self.catalog["artifacts"][name]["sources"]
                if not self.catalog["sources"][source_id].get("stream")
            )
        )

    def check_sources(self, databases: list[str]) -> dict[str, str]:
        """Ask every server these databases download from whether it answers, before any download.

        A source whose first address doesn't answer is asked at its second addresses, and the first
        that answers is the one used. Returns, by source, why the sources no address answered for
        can't be had; downloads for them then fail at once, rather than after minutes of retries.
        """
        sources = [source_id for source_id in self._files_of(databases) if not self.catalog["sources"][source_id].get("url_template")]
        for source_id in sources:
            self._unanswered.pop(source_id, None)
            self._addresses.pop(source_id, None)
        if not sources:
            return {}
        log.info("Asking %d servers whether they answer", len(sources))
        with _Ahead(workers=PROBES) as asking:
            for source_id in sources:
                asking.submit(source_id, lambda stop, source_id=source_id: self._check_source(source_id))
            problems = {source_id: problem for source_id in sources if (problem := asking.result(source_id)) is not None}
        self._unanswered.update(problems)
        return problems

    def _check_source(self, source_id: str) -> str | None:
        """None if an address for this source answers, noting a second address when that is the one; else why none did."""
        source = self.catalog["sources"][source_id]
        tried = []
        for address in [None, *source.get("mirrors", [])]:
            url = address["url"] if address is not None else source.get("url") or source["list_url"]
            problem = self.fetcher.probe(url)
            if problem is None:
                if address is not None:
                    self._addresses[source_id] = address
                    log.warning("  %s: %s, so %s is used instead", source["name"], ", and ".join(tried), urlsplit(url).hostname)
                return None
            tried.append(f"{urlsplit(url).hostname} {problem}")
            if not problem.elsewhere:
                break
        return f"{source['name']}: {', and '.join(tried)}"

    def _download_ahead(self, databases: list[str]) -> _Ahead:
        """Start downloading every file these databases need, a few at a time, if there is room for all of them.

        Each server is asked about its file first, a few at a time too, so the space check counts every
        file before any download starts. A file two databases need is downloaded once. Take each file
        with `result(source_id)`, and use the returned object in a with block, so leaving it early
        stops what is still downloading.
        """
        sources = self._files_of(databases)
        with _Ahead() as asking:
            for source_id in sources:
                asking.submit(source_id, lambda stop, source_id=source_id: self._look(source_id))
            wanted = [asking.result(source_id) for source_id in sources]
        check_free_space(self.data_dir / DOWNLOAD_DIR, sum(self._still_to_fetch(item) for item in wanted), "the downloads")
        ahead = _Ahead()
        for item in wanted:
            ahead.submit(item.source_id, lambda stop, item=item: self._download(item.source_id, item, stop))
        return ahead

    def _look(self, source_id: str, address: dict | None = None) -> _Wanted:
        """Where a source's file goes and what its server says of it. A failure is kept, and raised when the file is needed.

        Without an `address`, the file comes from the address check_sources found answering.
        """
        if address is None:
            if source_id in self._unanswered:
                return _Wanted(source_id, failure=SetupError(self._unanswered[source_id]))
            address = self._addresses.get(source_id)
        try:
            url = address["url"] if address is not None else self._source_url(source_id)
            remote = self.fetcher.head(url)
        except SetupError as exc:
            return _Wanted(source_id, failure=exc, address=address)
        file_name = Path(urlsplit(url).path).name or source_id
        return _Wanted(source_id, url, self.data_dir / DOWNLOAD_DIR / f"{source_id}__{file_name}", remote, address=address)

    def _downloaded(self, wanted: _Wanted) -> dict | None:
        """The record of a file already downloaded, if it is the version the server has now."""
        meta_path = wanted.dest.with_name(wanted.dest.name + ".meta.json")
        if wanted.dest.is_file() and meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (meta.get("etag"), meta.get("last_modified")) == (wanted.remote.etag, wanted.remote.last_modified):
                return meta
        return None

    def _still_to_fetch(self, wanted: _Wanted) -> int:
        """The bytes a file still needs on disk: none if it is here, less whatever a stopped download left."""
        if wanted.failure is not None or not wanted.remote.size or self._downloaded(wanted) is not None:
            return 0
        partial = wanted.dest.with_name(wanted.dest.name + ".part")
        return max(0, wanted.remote.size - (partial.stat().st_size if partial.exists() else 0))

    def _download(self, source_id: str, wanted: _Wanted | None = None, stop: threading.Event | None = None) -> tuple[Path, dict]:
        """Download a source's file, from a second address if the server it comes from stops answering.

        Only a server that won't answer sends the download elsewhere. A file missing from its
        address, or one that fails its checksum, fails here, as a copy can't put that right.
        """
        wanted = wanted or self._look(source_id)
        try:
            return self._fetch_file(source_id, wanted, stop)
        except Unreachable as exc:
            problem = exc
        mirrors = self.catalog["sources"][source_id].get("mirrors", [])
        later = mirrors if wanted.address is None else mirrors[mirrors.index(wanted.address) + 1 :]
        for address in later:
            log.warning("  %s; trying %s instead", problem, urlsplit(address["url"]).hostname)
            try:
                return self._fetch_file(source_id, self._look(source_id, address), stop)
            except Unreachable as exc:
                problem = exc
        raise problem

    def _fetch_file(self, source_id: str, wanted: _Wanted, stop: threading.Event | None) -> tuple[Path, dict]:
        """Download the file `wanted` names, checked against the checksum its address publishes, unless it is here already."""
        if wanted.failure is not None:
            raise wanted.failure
        source = self.catalog["sources"][source_id]
        url, dest, remote = wanted.url, wanted.dest, wanted.remote
        file_name = Path(urlsplit(url).path).name or source_id
        meta_path = dest.with_name(dest.name + ".meta.json")
        meta = self._downloaded(wanted)
        if meta is not None:
            log.info("  already downloaded: %s", source["name"])
            return dest, meta
        # A fixed archive such as Zenodo lists its checksum once, so it is kept in the catalog, and holds for any copy.
        # A second address brings its own checksum list, so a first address that is down doesn't take the check with it.
        checks = source if wanted.address is None else wanted.address
        expected = checks.get("md5", source.get("md5"))
        if "md5_url" in checks:
            fields = self.fetcher.read_text(checks["md5_url"]).split()
            expected = fields[0].lower() if fields else None
        elif "md5_list" in checks:
            expected = md5_from_list(self.fetcher.read_text(checks["md5_list"]), file_name)
        log.info("  downloading %s (%s)", source["name"], _size_label(remote.size))
        meta = self.fetcher.download(url, dest, source["max_mb"] * 1024 * 1024, expected, stop=stop)
        meta["license"] = source.get("license", "")
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return dest, meta

    def _cleanup_downloads(self, shared_with: list[str], keep: set[str] = frozenset()) -> None:
        """Remove downloaded files no database in `shared_with` needs, except the sources in `keep`.

        Files of the pack stay while something is still to come from it, so a genome that arrived in
        part isn't started over. Each of them goes as soon as it is installed.
        """
        folder = self.data_dir / DOWNLOAD_DIR
        needed = {source for name in shared_with for source in self.catalog["artifacts"][name]["sources"]} | set(keep)
        if quickstart.pending(self.data_dir):
            needed.add(pack.PREFIX)
        for path in folder.iterdir():
            source_id = pack.PREFIX if path.name == quickstart.PROGRESS_FILE else path.name.split("__", 1)[0]
            if source_id not in needed:
                path.unlink(missing_ok=True)

    # build one artifact
    def _build(self, name: str, options: dict, ahead: _Ahead | None = None) -> dict:
        """Download inputs and build into staging. Returns the record for the manifest.

        Setup passes the downloads it started ahead. Without them, the database's own files are
        fetched at once, as update and add do.
        """
        artifact = self.catalog["artifacts"][name]
        started = time.time()
        metas: dict[str, dict] = {}
        paths: dict[str, Path] = {}
        with ExitStack() as own:
            if ahead is None:
                ahead = own.enter_context(self._download_ahead([name]))
            for source_id in artifact["sources"]:
                if self.catalog["sources"][source_id].get("stream"):
                    continue
                paths[source_id], metas[source_id] = ahead.result(source_id)

        log.info("  building %s", name)
        building = time.time()
        reading = sum(path.stat().st_size for path in paths.values() if path.is_file())
        with progress.current().step(f"building {name}", reading or None, unit="input"):
            files, stats = self._build_files(name, paths, metas, options)
        content = self._fingerprint(name, files[0])
        finished = time.time()
        built = {
            "name": name,
            "files": files,
            "stats": stats,
            "metas": metas,
            "seconds": round(finished - started, 1),
            "build_seconds": round(finished - building, 1),
        }
        if content:
            built["fingerprint"] = content
        return built

    def _fingerprint(self, name: str, path: Path, kind: str | None = None) -> str | None:
        """The content fingerprint of a database, or None for a genome, a chain file or a file that isn't SQLite.

        Those are installed once and are what their files are, so their SHA-256 says it all.
        """
        kind = kind or self.catalog["artifacts"][name]["kind"]
        if kind in FIXED_KINDS or path.suffix != ".sqlite":
            return None
        began = time.time()
        with progress.current().step(f"checking the content of {name}", None, unit="input") as step:
            content = fingerprint(path, step)
        # Into the run's log only: on screen the step above shows it.
        runlog.note(f"  {name}: content fingerprint {content}, taken in {time.time() - began:.1f} s")
        return content

    def _fingerprint_missing(self, manifest: dict) -> None:
        """Give a database installed before fingerprints its own, once, so a later delta can check it.

        One that can't be read is left for the next update; doctor verify is what checks files.
        """
        taken = {}
        for name, entry in manifest["files"].items():
            if entry.get("fingerprint"):
                continue
            path = self._artifact_paths(name, entry)[0]
            kind = self.catalog["artifacts"].get(name, {}).get("kind") or entry.get("kind")
            if kind is None or not path.is_file():
                continue
            try:
                content = self._fingerprint(name, path, kind)
            except (sqlite3.Error, OSError) as exc:
                log.warning("  could not take the content fingerprint of %s: %s", name, exc)
                continue
            if content:
                taken[name] = content
        if taken:
            files = {name: {**entry, "fingerprint": taken[name]} if name in taken else entry for name, entry in manifest["files"].items()}
            self._commit(manifest, {**manifest, "files": files})

    def _build_files(self, name: str, paths: dict, metas: dict, options: dict) -> tuple[list[Path], dict]:
        artifact = self.catalog["artifacts"][name]
        kind = artifact["kind"]
        staging = self.data_dir / STAGING_DIR
        build = artifact.get("build")
        if kind == "genome":
            out = staging / f"{build}.fa"
            stats = builders.build_genome(paths[artifact["sources"][0]], out)
            files = [out, Path(str(out) + ".fai")]
        else:
            out = staging / f"{name}.sqlite"
            files = [out]
            if kind == "liftover":
                source_build, target_build = name.split(".")[1].split("_")
                stats = builders.build_liftover(paths[artifact["sources"][0]], out, source_build, target_build)
            elif kind == "transcripts":
                refseq, gencode, mane = artifact["sources"]
                inputs = {"refseq": paths[refseq], "gencode": paths[gencode], "mane": paths[mane]}
                stats = builders.build_transcripts(inputs, out, build)
            elif kind == "clinvar":
                vcf, summary = artifact["sources"]
                genome = self._genome_for(build)
                try:
                    stats = builders.build_clinvar(paths[vcf], paths[summary], out, build, genome)
                finally:
                    genome.close()
            elif kind == "genes":
                stats = builders.build_genes(
                    {
                        "hgnc": paths["hgnc"],
                        "clingen_validity": paths["clingen_validity"],
                        "clingen_dosage": paths["clingen_dosage"],
                        "gnomad_constraint": paths["gnomad_constraint"],
                        "hpo_diseases": paths["hpo_diseases"],
                    },
                    out,
                )
            elif kind == "proteins":
                with builders.open_text(paths["pfam_regions"]) as pfam:
                    stats = builders.build_proteins(paths["uniprot"], pfam, out)
            elif kind == "civic":
                stats = builders.build_civic(paths["civic_variants"], paths["civic_evidence"], out)
            elif kind == "phylop":
                out = staging / f"{name}.bw"
                files = [out]
                os.replace(paths[artifact["sources"][0]], out)
                stats = {"bytes": out.stat().st_size}
            else:
                stats = self._build_advanced(name, kind, build, out, paths, metas, options)
        return files, stats

    def _genome_for(self, build: str) -> Genome:
        fasta = self.data_dir / GENOME_DIR / f"{build}.fa"
        if not fasta.is_file():
            if (fasta.parent / slice_name(build)).is_file():
                raise SetupError(f"this needs the full {build} genome, and only the quick start is here so far. To download the rest now: varshift update")
            raise SetupError(f"the {build} reference must be installed first")
        return open_build_genome(self.data_dir / GENOME_DIR, build)

    def _build_advanced(self, name: str, kind: str, build: str | None, out: Path, paths: dict, metas: dict, options: dict) -> dict:
        own_file = Path(options["file"]) if options.get("file") else None
        if kind == "revel":
            return advanced_builders.build_revel(paths["revel"], out, build)
        if kind == "alphamissense":
            return advanced_builders.build_alphamissense(paths[f"alphamissense_{build}"], out, build)
        if kind == "hotspots":
            return advanced_builders.build_hotspots(paths["hotspots"], out)
        if kind == "decipher":
            return advanced_builders.build_decipher(paths["decipher_hi"], paths["ddg2p"], out)
        if kind == "clingen_variants":
            return advanced_builders.build_clingen_variants(paths["clingen_variants"], out)
        if kind == "cosmic_census":
            return advanced_builders.build_cosmic_census(own_file, out)
        if kind == "cosmic_fusions":
            return advanced_builders.build_cosmic_fusions(own_file, out)
        if kind == "omim":
            return advanced_builders.build_omim(own_file, out)
        if kind == "primateai":
            return advanced_builders.build_primateai(own_file, out, build)
        if kind == "gnomad_sv":
            source_id = f"gnomad_sv_{build}"
            return self._read_stream(source_id, metas, lambda lines: advanced_builders.build_gnomad_sv(lines, out, build))
        genome = self._genome_for(build)
        try:
            if kind == "cosmic":
                return advanced_builders.build_cosmic(own_file, out, build, genome)
            regions = self._regions(build, options, pad=500 if kind == "spliceai" else 50)
            if kind == "spliceai":
                with builders.open_text(own_file) as lines:
                    return advanced_builders.build_spliceai(lines, out, build, genome, regions)
            if kind == "dbsnp":
                build_step = advanced_builders.build_dbsnp
                source_id = f"dbsnp_{build}"
            elif kind == "thousand_genomes":
                build_step = advanced_builders.build_thousand_genomes
                source_id = f"g1k_{build}"
            elif kind == "gnomad":
                stats, metas[f"gnomad_{build}"] = self._build_gnomad(out, build, genome, regions, options)
                return stats
            else:
                raise SetupError(f"no builder for {kind}")
            return self._read_stream(source_id, metas, lambda lines: build_step(lines, out, build, genome, regions))
        finally:
            genome.close()

    def _regions(self, build: str, options: dict, pad: int):
        if options.get("scope") == "all":
            return None
        name = f"transcripts.{build}"
        return advanced_builders.CodingRegions(db_path(self.data_dir, name, self.load_manifest()["files"].get(name)), pad)

    def _read_stream(self, source_id: str, metas: dict, step) -> dict:
        """Read a very large file straight off the network, without saving it."""
        source = self.catalog["sources"][source_id]
        url = self._source_url(source_id)
        remote = self.fetcher.head(url)
        log.info("  reading %s (%s) without saving the whole file", source["name"], _size_label(remote.size))
        stream = self.fetcher.stream(url, source["max_mb"] * 1024 * 1024)
        with stream as raw, _gzip_text(raw) as lines:
            stats = step(lines)
        metas[source_id] = {**stream.metadata(), "license": source.get("license", "")}
        return stats

    def _build_gnomad(self, out: Path, build: str, genome, regions, options: dict):
        source = self.catalog["sources"][f"gnomad_{build}"]
        chroms = options.get("chrom") or [c[3:] for c in primary_contigs()]
        metas = []

        def chromosomes():
            for chrom in chroms:
                log.info("  reading gnomAD chromosome %s", chrom)
                url = source["url_template"].format(chrom=chrom)
                stream = self.fetcher.stream(url, source["max_mb"] * 1024 * 1024)
                with stream as raw, _gzip_text(raw) as lines:
                    yield chrom, lines
                metas.append(stream.metadata())

        stats = advanced_builders.build_gnomad(chromosomes(), out, build, genome, regions)
        return stats, {"chromosomes": chroms, "files": metas, "license": source.get("license", "")}

    # publish
    def _entry(self, built: dict) -> dict:
        name = built["name"]
        artifact = self.catalog["artifacts"][name]
        primary_id = artifact["sources"][0] if artifact["sources"] else None
        primary = built["metas"].get(primary_id, {})
        version = built["stats"].get("file_date") or _date_of(primary.get("last_modified", "")) or utc_now()[:10]
        source_name = self.catalog["sources"][primary_id]["name"] if primary_id else artifact.get("title", name)
        return {
            "policy": artifact["policy"],
            "kind": artifact["kind"],
            "built_at": utc_now(),
            "source": {"version": version, "name": source_name},
            "sources": built["metas"],
            "stats": built["stats"],
            # The download isn't counted: it depends on the connection, so it can't predict the next one.
            "build_seconds": built.get("build_seconds", built["seconds"]),
            **({"fingerprint": built["fingerprint"]} if built.get("fingerprint") else {}),
        }

    def _publish(self, manifest: dict, built: dict, run: str | None = None) -> None:
        """Put a new build in place, then switch to it."""
        self._switch(manifest, built["name"], self._place(built), run)

    def _place(self, built: dict) -> dict:
        """Move a checked build out of staging, and return its manifest entry. Nothing uses it yet.

        A database gets a new file name, so nothing in use is moved or overwritten. One from the pack
        comes with its entry, and with checksums that were compared while it was unpacked.
        """
        name = built["name"]
        entry = built.get("entry") or self._entry(built)
        if entry.get("slice"):
            entry["file"] = slice_name(self.catalog["artifacts"][name]["build"])
            targets = self._artifact_paths(name, entry)
        elif self.catalog["artifacts"][name]["kind"] in FIXED_KINDS:
            targets = self._artifact_paths(name)
        else:
            targets = [self._versioned_path(name, entry["source"]["version"])]
            entry["file"] = targets[0].name
        for source, target in zip(built["files"], targets):
            os.replace(source, target)
            if os.name != "nt":
                target.chmod(0o444 if target.suffix in (".sqlite", ".bw") else 0o644)
        checksums = built.get("sha256") or [sha256_of(target) for target in targets]
        entry["files"] = {t.name: {"size": t.stat().st_size, "sha256": checksum} for t, checksum in zip(targets, checksums)}
        return entry

    def _switch(self, manifest: dict, name: str, entry: dict, run: str | None = None) -> None:
        """Switch to a placed build by saving the manifest; a running annotation keeps its old file.

        The entry it replaces goes into the entry's history for rollback, and a build prepared for
        the same database is no longer needed, nor is a note that you went back from one of its
        releases. `run` names the update this is part of. A whole genome is no longer still to come,
        and nobody goes back to a quick-start one.
        """
        versioned = "file" in entry and not entry.get("slice")
        previous = manifest["files"].get(name)
        if versioned and previous is not None:
            earlier = {key: value for key, value in previous.items() if key != "history"}
            entry = {**entry, "history": [earlier, *previous.get("history", [])][:KEEP_HISTORY]}
        updated = {**manifest, "files": {**manifest["files"], name: entry}}
        if name in manifest.get("prepared", {}):
            updated["prepared"] = {other: ready for other, ready in manifest["prepared"].items() if other != name}
        if name in manifest.get("rolled_back", {}):
            kept = {other: undone for other, undone in manifest["rolled_back"].items() if other != name}
            if kept:
                updated["rolled_back"] = kept
            else:
                del updated["rolled_back"]
        if name in manifest.get("pack_pending", {}) and not entry.get("slice"):
            coming = {other: item for other, item in manifest["pack_pending"].items() if other != name}
            if coming:
                updated["pack_pending"] = coming
            else:
                del updated["pack_pending"]
        if run is not None and versioned:
            runs = [dict(r) for r in manifest.get("updates", [])]
            if not runs or runs[-1]["stamp"] != run:
                runs.append({"stamp": run, "artifacts": []})
            runs[-1]["artifacts"].append(name)
            updated["updates"] = runs[-KEEP_RUNS:]
        self._commit(manifest, updated)

    def _commit(self, manifest: dict, updated: dict) -> None:
        self._save_manifest(updated)
        # Only now, with the change saved, does the caller's copy change.
        manifest.clear()
        manifest.update(updated)

    # setup
    def setup(
        self,
        builds: list[str],
        options: dict | None = None,
        force: bool = False,
        confirm: Callable[[dict[str, str]], bool] | None = None,
        packs: dict[str, dict] | None = None,
    ) -> list[dict]:
        """Install the core databases for these builds, and return what was built.

        `packs` holds the ready-built data of the builds that are to come from it, as read_packs
        gives it. Its quick part is installed now, and the whole genome is left for finish_packs, on
        record in the manifest. What isn't in a pack, or can't be had from it, is built from its sources.

        Every server is asked first whether it answers. If some don't, `confirm` is given why, by
        source, and returns whether to carry on; saying no changes nothing. Without `confirm` setup
        carries on. A database that fails doesn't stop the rest: its downloads are kept, and once
        everything else is built SetupIncomplete says what failed. Running setup again builds only that.
        """
        options = options or {}
        self._prepare_folders()
        with self._locked():
            manifest = self.load_manifest()
            wanted_builds = sorted(set(manifest.get("builds", [])) | set(builds))
            plan = self._plan(wanted_builds)
            todo, ready, coming = self._divide(manifest, plan, builds, packs or {}, force)
            sources = [name for name in todo if name not in ready]
            problems = self.check_sources(sources)
            if problems and confirm is not None and not confirm(problems):
                return []
            if confirm is None:
                for problem in problems.values():
                    log.warning("No answer from a server, so what needs it will fail: %s", problem)
            self._check_pack_room(list(ready.values()))
            manifest["builds"] = wanted_builds
            if coming:
                manifest["pack_pending"] = coming
            self._save_manifest(manifest)
            began = time.monotonic()
            done: list[dict] = []
            failed: dict[str, str] = {}
            # Every file is fetched from the start, a few at a time, so each database builds while later ones download.
            with self._unpack_ahead(ready) as unpacking, self._download_ahead(sources) as ahead:
                for number, name in enumerate(plan, 1):
                    if name not in todo:
                        installed = self._installed(manifest, name)
                        log.info("[%d/%d] %s %s", number, len(plan), name, "is already installed" if installed else "comes in the background")
                        continue
                    log.info("[%d/%d] %s", number, len(plan), name)
                    try:
                        built = self._unpacked(manifest, name, ready[name], unpacking) if name in ready else None
                        if built is None:
                            self._bring_needs(manifest, name, options, failed, done)
                            built = self._build(name, options, None if name in ready else ahead)
                            self._publish(manifest, built)
                    except Exception as exc:  # one database failing doesn't stop the rest
                        failed[name] = str(exc) if isinstance(exc, VarShiftError) else f"{type(exc).__name__}: {exc}"
                        runlog.trace(f"{name} failed", exc)
                        self._drop_staged(name)
                        log.error("  %s failed: %s", name, failed[name])
                    else:
                        self._note_done(done, built)
                    # A failed database's files are kept, so the next run doesn't download them again.
                    self._cleanup_downloads(plan[number:] + list(failed), keep=ahead.busy())
            self._cleanup_downloads(list(failed))
            self._sweep_slices(manifest)
            self._write_report("setup", {"builds": manifest["builds"], "installed": done, "failed": failed, "log": runlog.current()})
            log.info("Setup finished in %s", duration_label(time.monotonic() - began))
            if failed:
                raise SetupIncomplete(done, failed, len(todo), {name: self._label(name) for name in failed})
            return done

    def _note_done(self, done: list[dict], built: dict) -> None:
        """Say a database is finished, and add it to the report. A whole genome takes the place of the slice before it."""
        log.info("  finished %s in %s", built["name"], duration_label(built["seconds"]))
        done[:] = [item for item in done if item["artifact"] != built["name"]]
        done.append({"artifact": built["name"], "stats": built["stats"], "seconds": built["seconds"]})

    def _needs(self, name: str) -> list[str]:
        """The core databases this one is built from, besides its own downloads."""
        artifact = self.catalog["artifacts"][name]
        return [f"genome.{artifact['build']}"] if artifact["kind"] == "clinvar" else []

    def _bring_needs(self, manifest: dict, name: str, options: dict, failed: dict[str, str], done: list[dict]) -> None:
        """Before a build from sources, see that what it is built from is here. A slice isn't a genome to build with."""
        for need in self._needs(name):
            if need in failed:
                raise SetupError(f"it needs the {self._label(need)}, which failed")
            if manifest["files"].get(need, {}).get("slice"):
                log.info("  it is built with the whole genome, so that comes first")
                built = self._build(need, options)
                self._publish(manifest, built)
                self._note_done(done, built)

    def _label(self, name: str) -> str:
        """A database's name for people, with its build when that isn't in the name already."""
        artifact = self.catalog["artifacts"].get(name, {})
        title, build = artifact.get("title", name), artifact.get("build")
        return f"{title} ({build})" if build and build not in title else title

    def _drop_staged(self, name: str) -> None:
        """Remove what a failed build left in staging. A genome there can take gigabytes."""
        artifact = self.catalog["artifacts"][name]
        staging = self.data_dir / STAGING_DIR
        if artifact["kind"] == "genome":
            leftovers = [staging / f"{file}{end}" for file in (f"{artifact['build']}.fa", slice_name(artifact["build"])) for end in ("", ".fai")]
        else:
            leftovers = [staging / f"{name}.sqlite", staging / f"{name}.bw"]
        for path in leftovers:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass  # still open somewhere; the next build of it replaces it

    def _installed(self, manifest: dict, name: str) -> bool:
        """Whether it is here whole. A quick-start genome isn't."""
        return self._here(manifest, name) and not manifest["files"][name].get("slice")

    def _here(self, manifest: dict, name: str) -> bool:
        return name in manifest["files"] and all(path.exists() for path in self._artifact_paths(name, manifest["files"][name]))

    def _can_wait(self, manifest: dict, name: str) -> bool:
        """Whether one that comes later can: a genome once its quick start is here, and a mapping between builds always."""
        return self.catalog["artifacts"][name]["kind"] != "genome" or self._here(manifest, name)

    # the ready-built pack
    def read_packs(self, builds: list[str]) -> tuple[dict[str, dict], dict[str, SetupError]]:
        """The ready-built data of each of these builds, and for a build without any, the error that says why."""
        packs, problems = {}, {}
        for build in builds:
            try:
                packs[build] = pack.read_pack(self.fetcher, build, self.catalog)
            except SetupError as exc:
                problems[build] = exc
        return packs, problems

    def is_set_up(self, builds: list[str]) -> bool:
        """Whether everything a setup of these builds installs is here, whole."""
        manifest = self.load_manifest()
        return all(self._installed(manifest, name) for name in self._plan(sorted(set(manifest.get("builds", [])) | set(builds))))

    def pack_needs(self, builds: list[str], packs: dict[str, dict]) -> PackNeeds:
        """What a setup of these builds from these packs would download and keep, before anything is changed."""
        manifest = self.load_manifest()
        plan = self._plan(sorted(set(manifest.get("builds", [])) | set(builds)))
        todo, ready, coming = self._divide(manifest, plan, builds, packs, False)
        listed = {name: item for found in packs.values() for name, item in pack.items(found, pack.REST).items() if name in coming}
        kept = [item for name, item in ready.items() if name not in listed]  # the whole genome replaces the slice
        return PackNeeds(
            now=sum(pack.packed_size(item) for item in ready.values()),
            later=sum(item["size"] for item in coming.values()),
            disk=sum(pack.disk_size(item) for item in [*kept, *listed.values()]),
            built_here=[self._label(name) for name in todo if name not in ready],
        )

    def _divide(self, manifest: dict, plan: list[str], builds: list[str], packs: dict[str, dict], force: bool) -> tuple[list[str], dict[str, dict], dict[str, dict]]:
        """What of the plan is to be installed now, which of it the packs have, and what comes later, as the manifest records it.

        What an earlier setup left for later still comes later, unless this one asks for that build
        from its sources.
        """
        packs = {} if force else packs
        asked = [build for build in builds if build not in packs]
        coming = {name: item for name, item in manifest.get("pack_pending", {}).items() if not any(build in name for build in asked)}
        ready: dict[str, dict] = {}
        for build, listed in packs.items():
            ready = {**pack.items(listed, pack.QUICK), **ready}
            for name, item in pack.items(listed, pack.REST).items():
                if name in plan and not self._installed(manifest, name):
                    coming.setdefault(name, {"build": build, "release": item["release"], "size": pack.packed_size(item)})
        todo = [name for name in plan if force or not (self._installed(manifest, name) or name in coming and self._can_wait(manifest, name))]
        return todo, {name: ready[name] for name in todo if name in ready}, coming

    def needs_genome(self, name: str) -> bool:
        """Whether an advanced database is built with the whole genome at hand."""
        return any(artifact["kind"] in GENOME_READERS for key, artifact in self.catalog["artifacts"].items() if key == name or key.startswith(f"{name}."))

    def _check_pack_room(self, listed: list[dict]) -> None:
        """Raise NoSpace unless these files fit, both as they arrive and unpacked."""
        if listed:
            needed = sum(pack.packed_size(item) + pack.disk_size(item) for item in listed)
            check_free_space(self.data_dir / DOWNLOAD_DIR, needed, "the ready-built data", PACK_MARGIN)

    def _unpack_ahead(self, ready: dict[str, dict]) -> _Ahead:
        """Start downloading and unpacking these databases from the pack, a few at a time. Take each with `result(name)`."""
        ahead = _Ahead()
        for name, item in ready.items():
            ahead.submit(name, lambda stop, item=item: pack.fetch(self.fetcher, item, self.data_dir / DOWNLOAD_DIR, self.data_dir / STAGING_DIR, stop))
        return ahead

    def _unpacked(self, manifest: dict, name: str, item: dict, unpacking: _Ahead) -> dict | None:
        """Install a database the pack has. None when the pack's copy can't be had, so it is to be built from its sources."""
        started = time.time()
        try:
            return self._install_packed(manifest, name, item, unpacking.result(name), started)
        except NoSpace:
            raise  # building it takes more room still
        except SetupError as exc:
            log.warning("  the ready-built %s can't be used, so it is built here from its sources: %s", name, exc)
            runlog.trace(f"the ready-built {name} can't be used", exc)
            self._drop_staged(name)
            pack.forget(self.data_dir / DOWNLOAD_DIR, item)
            return None

    def _install_packed(self, manifest: dict, name: str, item: dict, files: list[Path], started: float) -> dict:
        """Switch to a database unpacked from the pack. Its entry says what it was built from, wherever that was."""
        entry = {key: item["entry"][key] for key in pack.ENTRY_KEYS if key in item["entry"]}
        entry["from_pack"] = item["release"]
        if item.get("fingerprint"):
            entry["fingerprint"] = item["fingerprint"]
        built = {
            "name": name,
            "files": files,
            "sha256": [file["sha256"] for file in pack.files_of(item)],
            "entry": entry,
            "stats": entry.get("stats", {}),
        }
        self._publish(manifest, built)
        pack.forget(self.data_dir / DOWNLOAD_DIR, item)
        return {**built, "seconds": round(time.time() - started, 1)}

    def finish_packs(self) -> tuple[list[str], dict[str, str]]:
        """Install what a setup from the pack left for later: the whole genome, and the mapping between builds.

        Returns what was installed, and why each of the others couldn't be. When GitHub doesn't
        answer they stay on record for the next run, which carries the downloads on. When the pack is
        gone, or its files are damaged, they come from their original sources instead.
        """
        self._prepare_folders()
        with self._locked():
            manifest = self.load_manifest()
            coming = manifest.get("pack_pending", {})
            if not coming:
                return [], {}
            packs, problems = self.read_packs(sorted({item["build"] for item in coming.values()}))
            listed = {build: pack.items(found, pack.REST) for build, found in packs.items()}
            packed = {name: listed[item["build"]][name] for name, item in coming.items() if name in listed.get(item["build"], {})}
            total = sum(pack.packed_size(packed[name]) if name in packed else item["size"] for name, item in coming.items())
            began = time.monotonic()
            installed: list[str] = []
            failed: dict[str, str] = {}
            shown = progress.current()
            try:
                with pack.Saved(self.data_dir, total, stream=shown.stream, interactive=shown.interactive, width=shown.width):
                    for name, item in coming.items():
                        log.info("Fetching what the quick start left for later: %s (%s)", self._label(name), progress.size_text(item["size"]))
                        try:
                            if isinstance(problems.get(item["build"]), Unreachable):
                                raise problems[item["build"]]
                            self._finish(manifest, name, packed.get(name))
                            installed.append(name)
                        except Exception as exc:  # the quick start goes on working, and the next run tries again
                            failed[name] = str(exc) if isinstance(exc, VarShiftError) else f"{type(exc).__name__}: {exc}"
                            log.warning("  %s is still to come: %s", name, failed[name])
                            runlog.trace(f"{name} failed", exc)
                            self._drop_staged(name)
            finally:
                quickstart.stop_progress(self.data_dir)
            self._cleanup_downloads([])  # once nothing is left to come, the progress note goes as well
            self._sweep_slices(manifest)
            self._write_report("finish", {"installed": installed, "failed": failed, "log": runlog.current()})
            log.info("Finished in %s", duration_label(time.monotonic() - began))
            return installed, failed

    def _finish(self, manifest: dict, name: str, item: dict | None) -> None:
        """Install one database left for later, from the pack if it has it, else from its source."""
        started = time.time()
        if item is not None:
            self._check_pack_room([item])
            try:
                files = pack.fetch(self.fetcher, item, self.data_dir / DOWNLOAD_DIR, self.data_dir / STAGING_DIR)
            except (Unreachable, NoSpace):
                raise
            except SetupError as exc:
                log.warning("  the ready-built %s can't be used, so it comes from its source: %s", name, exc)
                runlog.trace(f"the ready-built {name} can't be used", exc)
                self._drop_staged(name)
                pack.forget(self.data_dir / DOWNLOAD_DIR, item)
            else:
                self._install_packed(manifest, name, item, files, started)
                return
        self._publish(manifest, self._build(name, {}))

    # advanced databases

    def add(self, name: str, options: dict | None = None) -> list[dict]:
        """Install one advanced database for the builds set up here."""
        options = dict(options or {})
        database = get_database(name)
        if database is None:
            raise SetupError(f"no database named {name}; see: varshift databases")
        if database.access == ALIAS:
            raise SetupError(f"{database.title} comes with {database.alias_of}. To get it, run: varshift add {database.alias_of}")
        if database.access in (ACCEPT, OWN_FILE) and not options.get("accepted"):
            raise SetupError(f"{database.title}: {database.license}. If that fits your use, add the word accept to the command")
        if database.access == OWN_FILE:
            file = options.get("file")
            if not file:
                raise SetupError(f"{database.title} needs your own licensed file. {database.get_it}. Then run: varshift add {database.name} file=PATH accept")
            if not Path(file).is_file():
                raise SetupError(f"cannot find the file {file}")
        self._prepare_folders()
        with self._locked():
            manifest = self.load_manifest()
            builds = manifest.get("builds", [])
            if not builds:
                raise DataError(f"nothing is installed in {self.data_dir} yet; run: varshift setup")
            if database.access == OWN_FILE and database.per_build:
                builds = [_build_of_file(options, builds, database)]
            done = []
            for artifact in artifact_names(database, builds):
                log.info("adding %s", artifact)
                built = self._build(artifact, options)
                if database.access == OWN_FILE:
                    built["metas"] = {"own_file": {"name": Path(options["file"]).name, "license": database.license}}
                self._publish(manifest, built)
                done.append({"artifact": artifact, "stats": built["stats"], "seconds": built["seconds"]})
            self._cleanup_downloads([])
            self._write_report("add", {"database": database.name, "installed": done, "log": runlog.current()})
            return done

    def remove(self, name: str) -> list[str]:
        database = get_database(name)
        if database is None or database.access == ALIAS:
            raise SetupError(f"{name} is not an advanced database you can remove; see: varshift databases")
        with self._locked():
            manifest = self.load_manifest()
            gone = []
            for artifact in list(manifest.get("files", {})):
                if artifact == database.name or artifact.startswith(f"{database.name}."):
                    for target in self._artifact_paths(artifact, manifest["files"][artifact]):
                        target.unlink(missing_ok=True)
                    del manifest["files"][artifact]
                    gone.append(artifact)
            if not gone:
                raise SetupError(f"{database.title} is not installed")
            self._save_manifest(manifest)
            self._sweep(manifest)
            return gone

    # update

    def check_updates(self) -> list[UpdateItem]:
        manifest = self.load_manifest()
        if not manifest["files"]:
            raise DataError(f"nothing is installed in {self.data_dir}; run: varshift setup")
        items = []
        heard: dict[str, RemoteInfo | None] = {}
        for name, entry in sorted(manifest["files"].items()):
            artifact = self.catalog["artifacts"].get(name)
            if artifact is None or artifact["policy"] == "own_file":
                continue
            item = UpdateItem(name, artifact["policy"])
            checked: dict[str, tuple[str, RemoteInfo]] = {}
            for source_id in artifact["sources"]:
                stored = entry.get("sources", {}).get(source_id)
                if stored is None or self.catalog["sources"][source_id].get("url_template"):
                    continue
                url = ""
                try:
                    url = self._source_url(source_id)
                    remote = self.fetcher.head(url)
                except SetupError as exc:
                    item.error = str(exc)
                    runlog.trace(f"{name}: could not check {self.catalog['sources'][source_id]['name']} {url}".rstrip(), exc)
                    break
                heard[source_id] = remote
                checked[source_id] = (url, remote)
                if _source_changed(entry, source_id, url, remote):
                    item.changed.append(source_id)
            prepared = manifest.get("prepared", {}).get(name)
            if prepared is not None and item.changed and not item.error:
                item.ready = not any(_source_changed(prepared, source_id, url, remote) for source_id, (url, remote) in checked.items())
            undone = manifest.get("rolled_back", {}).get(name)
            if undone is not None and item.changed and not item.error:
                item.undone = not any(_source_changed(undone, source_id, url, remote) for source_id, (url, remote) in checked.items())
            if item.changed and not item.error:
                # A rebuild downloads every file the database is made from, not only the one that changed.
                for source_id in artifact["sources"]:
                    if source_id not in heard:
                        heard[source_id] = self._head_quietly(source_id)
                    item.sizes[source_id] = heard[source_id].size if heard[source_id] else None
                item.build_seconds = entry.get("build_seconds")
            items.append(item)
        return items

    def _head_quietly(self, source_id: str) -> RemoteInfo | None:
        """The server's headers for a file, or None when they can't be had: only a size depends on them."""
        if self.catalog["sources"][source_id].get("url_template"):
            return None
        try:
            return self.fetcher.head(self._source_url(source_id))
        except SetupError:
            return None

    def update(
        self,
        approve: list[str] | None = None,
        check_only: bool = False,
        options: dict | None = None,
        confirm: Callable[[list[UpdateItem]], bool] | None = None,
        prepare: bool = False,
        hold: dict[str, str] | None = None,
        keep_undone: bool = False,
    ) -> list[UpdateItem]:
        """Apply new source versions. Automatic sources go ahead; the rest wait for approval.

        `prepare` also builds and checks what waits for approval, and keeps it ready without
        switching to it, so approving it later takes seconds. A build prepared for a release the
        server no longer has is dropped; approving one prepares the newer release, never switches.

        `confirm`, when given, sees what is about to be downloaded, with its sizes and build times,
        before anything is. If it says no, nothing is downloaded or built.

        The background updater passes `hold`, the databases not to try yet, each with the reason,
        and `keep_undone`, which leaves alone a release you went back from with varshift rollback.
        """
        approve = approve or []
        options = options or {}
        self._prepare_folders()
        with self._locked():
            items = self.check_updates()
            manifest = self.load_manifest()
            hold = {**self._waiting_for_genome(manifest), **(hold or {})}
            run = _run_stamp(manifest)
            order = {"genome": 0, "liftover": 1, "transcripts": 2, "clinvar": 3}
            work: list[tuple[str, UpdateItem]] = []
            for item in sorted(items, key=lambda i: order.get(self.catalog["artifacts"][i.artifact]["kind"], 9)):
                # Held comes first: a source that failed recently and still fails isn't reported again.
                if item.artifact in hold and (item.changed or item.error):
                    item.action = "held"
                    item.detail = hold[item.artifact]
                    continue
                if item.error:
                    item.action = "error"
                    item.detail = item.error
                    continue
                if not item.changed:
                    item.detail = "up to date"
                    continue
                approved = "all" in approve or item.artifact in approve or item.artifact.split(".")[0] in approve
                stale = item.artifact in manifest.get("prepared", {}) and not item.ready
                if item.undone and keep_undone:
                    item.action = "held"
                    item.detail = "this is the release you went back from with varshift rollback; to apply it again: varshift update"
                elif item.ready and approved and not check_only:
                    work.append(("switch", item))
                elif item.ready:
                    item.action = "prepared"
                    item.detail = f"built and checked; to switch to it: varshift update approve={item.artifact}"
                elif item.policy == "once" and not approved:
                    item.action = "skipped"
                    item.detail = "this source is not expected to change; approve it to rebuild"
                elif item.policy in ("approval", "optional") and approved and stale and not check_only:
                    # What was approved is a build of an older release, and what changed may differ: prepare the newer one.
                    work.append(("prepare again", item))
                elif item.policy in ("approval", "optional") and not approved and prepare and not check_only:
                    work.append(("prepare", item))
                elif item.policy in ("approval", "optional") and not approved:
                    item.action = "needs_approval"
                    item.detail = f"can change results; to apply: varshift update approve={item.artifact}"
                elif check_only:
                    item.action = "available"
                    item.detail = "to apply: varshift update"
                else:
                    work.append(("build", item))
            if not check_only:
                self._drop_prepared(manifest, [item.artifact for item in items if not item.ready and not item.error])
            downloads = [item for how, item in work if how != "switch"]
            if downloads and confirm is not None and not confirm(downloads):
                for item in downloads:
                    item.action = "available"
                    item.detail = "not applied, as you chose; to apply: varshift update" + ("" if item.policy == "auto" else f" approve={item.artifact}")
                work = [(how, item) for how, item in work if how == "switch"]
            for how, item in work:
                if how == "switch":
                    self._switch_prepared(manifest, item, run)
                else:
                    self._apply_update(manifest, item, run, options, prepare=how != "build", newer=how == "prepare again")
            if not check_only:
                self._fingerprint_missing(manifest)
            self._cleanup_downloads([])
            self._prune_snapshots()
            self._sweep(manifest)
            self._write_report("update", {"run": run, "check_only": check_only, "log": runlog.current(), "items": [vars(i) for i in items]})
            for item in items:
                runlog.note(f"{item.artifact}: {item.action}" + (f", {item.detail}" if item.detail else ""))
            return items

    def _waiting_for_genome(self, manifest: dict) -> dict[str, str]:
        """The databases that can't be built yet, because their build has only its quick-start genome, each with why."""
        waiting = {}
        for name in manifest["files"]:
            artifact = self.catalog["artifacts"].get(name, {})
            build = artifact.get("build")
            if artifact.get("kind") in GENOME_READERS and manifest["files"].get(f"genome.{build}", {}).get("slice"):
                waiting[name] = f"it is built with the full {build} genome, which is still to come; its current version stays in use"
        return waiting

    def _apply_update(self, manifest: dict, item: UpdateItem, run: str, options: dict, prepare: bool = False, newer: bool = False) -> None:
        """Build and check a new version, then switch to it, or with `prepare` keep it ready instead.

        `newer` says the build approved was of an older release, so this one is prepared in its place.
        """
        name = item.artifact
        log.info("%s %s (new: %s)", "preparing" if prepare else "updating", name, ", ".join(item.changed))
        try:
            built = self._build(name, options)
            self._quality_gate(name, manifest["files"].get(name, {}), built)
            self._self_test_new(name, built)
            entry = self._place(built)
            self._note_changes(manifest, name, entry)
            if prepare:
                # The title is for the notice that it's ready; switching to it drops both extras.
                ready = {**entry, "prepared_at": utc_now(), "title": self.catalog["artifacts"][name].get("title", name)}
                self._commit(manifest, {**manifest, "prepared": {**manifest.get("prepared", {}), name: ready}})
                item.action = "prepared"
                item.detail = f"version {entry['source']['version']} built and checked; to switch to it: varshift update approve={name}"
                if newer:
                    item.detail = f"a newer release came out after the last one was prepared, so it was prepared instead: {item.detail}"
            else:
                self._switch(manifest, name, entry, run)
                item.action = "updated"
                item.detail = f"now version {entry['source']['version']}"
            log.info("  %s %s", name, item.detail)
        except Exception as exc:  # noqa: BLE001 - any failure must leave the current data in place
            item.action = "failed"
            item.detail = f"kept the current data: {exc}"
            log.error("  %s %s", name, item.detail)
            runlog.trace(f"{name} failed", exc)
            for path in (self.data_dir / STAGING_DIR).iterdir():
                path.unlink(missing_ok=True)

    def _note_changes(self, manifest: dict, name: str, entry: dict) -> None:
        """Save what a placed build changes, compared with the one in use, and name the summary in its entry.

        Both files are on disk, side by side, so nothing is downloaded. What changed is extra: if
        it can't be worked out, the update carries on without it.
        """
        current = manifest["files"].get(name)
        if not current or "file" not in entry:
            return
        try:
            old, new = self._artifact_paths(name, current)[0], self._artifact_paths(name, entry)[0]
            if old.suffix != ".sqlite" or not old.is_file():
                return
            versions = (current.get("source", {}).get("version", ""), entry["source"]["version"])
            summary = changes.compare(name, old, new, self.data_dir / REPORT_DIR, datetime.now().strftime("%Y-%m-%d"), versions)
        except Exception as exc:  # noqa: BLE001 - the new build passed its checks; only the summary is missing
            log.warning("  could not work out what changed in %s: %s", name, exc)
            return
        entry["changes"] = summary["saved_as"]

    def _switch_prepared(self, manifest: dict, item: UpdateItem, run: str) -> None:
        """Switch to a build prepared earlier; it was built and checked then, so this takes seconds."""
        name = item.artifact
        ready = {key: value for key, value in manifest["prepared"][name].items() if key not in ("prepared_at", "title")}
        missing = [p.name for p in self._artifact_paths(name, ready) if not p.is_file()]
        if missing:
            item.action = "failed"
            item.detail = f"kept the current data: the prepared file {missing[0]} is missing; it will be prepared again"
            self._drop_prepared(manifest, [name])
            return
        self._switch(manifest, name, ready, run)
        item.action = "updated"
        item.detail = f"now version {ready['source']['version']}, the build prepared on {manifest['files'][name].get('built_at', '')[:10]}"

    def _drop_prepared(self, manifest: dict, names: list[str]) -> None:
        """Forget prepared builds no longer wanted; the clean-up then deletes their files."""
        prepared = manifest.get("prepared", {})
        if any(name in prepared for name in names):
            self._commit(manifest, {**manifest, "prepared": {name: ready for name, ready in prepared.items() if name not in names}})

    def _quality_gate(self, name: str, old_entry: dict, built: dict) -> None:
        kind = self.catalog["artifacts"][name]["kind"]
        metric = _GATE_METRIC.get(kind)
        if metric is None or not old_entry:
            return
        before = old_entry.get("stats", {}).get(metric, 0)
        after = built["stats"].get(metric, 0)
        if before and after < before * SHRINK_LIMIT:
            raise SetupError(f"{name} would shrink from {before:,} to {after:,} {metric}, so it looks wrong")

    def _self_test_new(self, name: str, built: dict) -> None:
        if not self.manifest_path.is_file() or built["files"][0].suffix != ".sqlite":
            return
        from .selftest import run_selftest

        store = DataStore(self.data_dir, overrides={name: built["files"][0]})
        try:
            failures = [r for r in run_selftest(store) if not r["passed"]]
        finally:
            store.close()
        if failures:
            first = failures[0]
            raise SetupError(f"self-test failed on {first['name']}: {first['detail']}")

    # rollback
    def list_snapshots(self) -> list[str]:
        folder = self.data_dir / SNAPSHOT_DIR
        return sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []

    def rollback(self, stamp: str | None = None) -> list[str]:
        """Undo the newest update, or the one named and every update after it.

        The manifest points back to the earlier files, which were kept beside the new ones, so no
        file moves. Folders updated by earlier versions of VarShift go back to their snapshots.
        """
        with self._locked():
            manifest = self.load_manifest()
            runs = manifest.get("updates", [])
            stamps = [run["stamp"] for run in runs]
            snapshots = self.list_snapshots()
            if stamp is None and runs:
                chosen = runs[-1:]
            elif stamp in stamps:
                chosen = runs[stamps.index(stamp):]
            elif stamp is None and snapshots or stamp in snapshots:
                return self._rollback_snapshot(manifest, stamp or snapshots[-1])
            elif stamp is None:
                raise DataError("there is no older data to go back to yet")
            else:
                raise DataError(f"no update named {stamp}; available: {', '.join(stamps + snapshots) or 'none'}")
            restored = self._undo(manifest, chosen)
            self._sweep(manifest)
            self._write_report("rollback", {"updates": [run["stamp"] for run in chosen], "restored": restored})
            return restored

    def _undo(self, manifest: dict, runs: list[dict]) -> list[str]:
        """Point each database these updates changed back at its previous entry, all or none.

        The newest release undone for each database is remembered in `rolled_back`, so the
        background updater doesn't apply it again. varshift update still does, when you run it.
        """
        files = dict(manifest["files"])
        restored: list[str] = []
        undone = dict(manifest.get("rolled_back", {}))
        for run in reversed(runs):
            for name in run["artifacts"]:
                history = files.get(name, {}).get("history", [])
                if not history:
                    raise DataError(f"there is no earlier {name} to go back to, so nothing was changed")
                previous = {**history[0], **({"history": history[1:]} if history[1:] else {})}
                missing = [p.name for p in self._artifact_paths(name, previous) if not p.is_file()]
                if missing:
                    raise DataError(f"the earlier {name} file {missing[0]} is missing, so nothing was changed")
                if name not in restored:
                    leaving = files[name]
                    undone[name] = {
                        "sources": leaving.get("sources", {}),
                        "built_at": leaving.get("built_at", ""),
                        "version": leaving.get("source", {}).get("version", ""),
                        "at": utc_now(),
                    }
                    restored.append(name)
                files[name] = previous
        updated = {**manifest, "files": files, "updates": [run for run in manifest["updates"] if run not in runs], "rolled_back": undone}
        try:
            self._save_manifest(updated)
        except OSError as exc:
            raise DataError(f"could not save the change, so nothing was changed: {exc}") from exc
        manifest.clear()
        manifest.update(updated)
        return restored

    def _rollback_snapshot(self, manifest: dict, chosen: str) -> list[str]:
        """Bring back the databases an earlier version of VarShift saved in snapshots/."""
        folder = self.data_dir / SNAPSHOT_DIR / chosen
        record = json.loads((folder / "entries.json").read_text(encoding="utf-8"))
        # Snapshot files have the fixed names. Check everything first, then swap all files or none.
        pairs = []
        for name in record:
            for target in self._artifact_paths(name):
                saved = folder / target.name
                if not saved.exists():
                    raise DataError(f"snapshot {chosen} is missing {target.name}")
                pairs.append((saved, target))
        aside = folder / ".replaced"
        aside.mkdir(exist_ok=True)
        set_aside: list[tuple[Path, Path]] = []
        put_back: list[tuple[Path, Path]] = []
        try:
            for saved, target in pairs:
                if target.exists():
                    held = aside / target.name
                    os.replace(target, held)
                    set_aside.append((held, target))
                os.replace(saved, target)
                put_back.append((target, saved))
        except OSError as exc:
            for target, saved in reversed(put_back):
                os.replace(target, saved)
            for held, target in reversed(set_aside):
                os.replace(held, target)
            raise DataError(f"could not go back to snapshot {chosen}, so nothing was changed: {exc}") from exc
        for name, entry in record.items():
            manifest["files"][name] = entry
        self._save_manifest(manifest)
        shutil.rmtree(folder)
        self._sweep(manifest)
        restored = list(record)
        self._write_report("rollback", {"snapshot": chosen, "restored": restored})
        return restored

    def _prune_snapshots(self) -> None:
        snapshots = self.list_snapshots()
        for stamp in snapshots[:-KEEP_SNAPSHOTS]:
            shutil.rmtree(self.data_dir / SNAPSHOT_DIR / stamp, ignore_errors=True)

    # clean-up
    def _sweep(self, manifest: dict) -> list[str]:
        """Delete data files that no entry, history or prepared build names any more, and return their names.

        Only files that belong to a database VarShift knows are touched. A file still open, which
        Windows won't delete, is left for the next clean-up.
        """
        known = set(self.catalog["artifacts"]) | set(manifest.get("files", {}))
        named = [(name, version) for name, entry in manifest.get("files", {}).items() for version in (entry, *entry.get("history", []))]
        named += list(manifest.get("prepared", {}).items())
        in_use: set[Path] = set()
        for name, version in named:
            in_use.update(self._artifact_paths(name, version) if name in self.catalog["artifacts"] else [db_path(self.data_dir, name, version)])
        owners = sorted(known, key=len, reverse=True)
        deleted = []
        for folder, suffix in ((self.data_dir / DB_DIR, ".sqlite"), (self.data_dir / SCORE_DIR, ".bw")):
            if not folder.is_dir():
                continue
            for path in sorted(folder.iterdir()):
                if path.suffix != suffix or path in in_use or not path.is_file():
                    continue
                owner = next((name for name in owners if path.name == f"{name}{suffix}" or path.name.startswith(f"{name}.")), None)
                if owner not in self.catalog["artifacts"] or self.catalog["artifacts"][owner]["kind"] in FIXED_KINDS:
                    continue
                try:
                    os.remove(path)
                except PermissionError:
                    log.info("  %s is still open; it will be removed next time", path.name)
                    continue
                deleted.append(path.name)
        return deleted + self._sweep_slices(manifest)

    def _sweep_slices(self, manifest: dict) -> list[str]:
        """Delete the quick-start genomes the whole ones have replaced, unless something still has them open."""
        deleted = []
        for build in BUILDS:
            if manifest.get("files", {}).get(f"genome.{build}", {}).get("slice"):
                continue
            for name in (slice_name(build), f"{slice_name(build)}.fai"):
                path = self.data_dir / GENOME_DIR / name
                try:
                    if path.is_file():
                        os.remove(path)
                        deleted.append(name)
                except PermissionError:
                    log.info("  %s is still open; it will be removed next time", name)
        return deleted

    # verify
    def verify(self) -> list[tuple[str, bool, str]]:
        """Compare every installed file with the checksum recorded when it was built."""
        results = []
        manifest = self.load_manifest()
        for name, entry in sorted(manifest["files"].items()):
            for target in self._artifact_paths(name, entry):
                recorded = entry.get("files", {}).get(target.name, {})
                if not target.is_file():
                    results.append((target.name, False, "missing"))
                elif not recorded.get("sha256"):
                    # Nothing to compare with: data built by an older VarShift. Not a fault in the file.
                    results.append((target.name, True, "no checksum was recorded for it"))
                elif sha256_of(target) != recorded.get("sha256"):
                    results.append((target.name, False, "checksum differs from the one recorded at build"))
                else:
                    results.append((target.name, True, "ok"))
        return results

    def _write_report(self, action: str, body: dict) -> Path:
        folder = self.data_dir / REPORT_DIR
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = folder / f"{action}-{stamp}.json"
        path.write_text(json.dumps({"action": action, "time": utc_now(), **body}, indent=2, default=str), encoding="utf-8")
        return path


def _build_of_file(options: dict, builds: list[str], database) -> str:
    """Which build a licensed file is for: from build=, its name, or the only build installed."""
    chosen = options.get("build")
    file_name = Path(options["file"]).name.lower()
    if not chosen:
        if "grch37" in file_name or "hg19" in file_name or "b37" in file_name:
            chosen = "hg19"
        elif "grch38" in file_name or "hg38" in file_name or "b38" in file_name:
            chosen = "hg38"
        elif len(builds) == 1:
            chosen = builds[0]
    if chosen is None:
        raise SetupError(f"cannot tell which genome build {Path(options['file']).name} is for; add build=hg19 or build=hg38")
    if chosen not in builds:
        raise SetupError(f"{database.title} is for {chosen}, but only {', '.join(builds)} is set up here")
    return chosen


def _source_changed(entry: dict, source_id: str, url: str, remote: RemoteInfo) -> bool:
    """Whether the server's file differs from the one this entry was built from."""
    stored = entry.get("sources", {}).get(source_id) or {}
    same_file = url == stored.get("url")
    same_content = (remote.etag, remote.last_modified) == (stored.get("etag"), stored.get("last_modified"))
    # A server that makes the file for each request, as ClinGen does, sends no ETag and a date of now.
    dated = bool(remote.last_modified) and not _just_now(remote.last_modified)
    if not (remote.etag or dated):
        # No version headers, so a small file like this is just read again after a while.
        same_content = not _older_than(entry.get("built_at", ""), RECHECK_DAYS)
    return not (same_file and same_content)


def _run_stamp(manifest: dict) -> str:
    """A name for an update, which rollback takes: its time, made unique if two run within a second."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    taken = {run["stamp"] for run in manifest.get("updates", [])}
    chosen, number = stamp, 1
    while chosen in taken:
        number += 1
        chosen = f"{stamp}-{number}"
    return chosen


def _older_than(stamp: str, days: int) -> bool:
    try:
        built = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - built).days >= days


def _gzip_text(raw: io.RawIOBase) -> io.TextIOBase:
    import gzip

    buffered = io.BufferedReader(raw, buffer_size=CHUNK)
    return gzip.open(buffered, "rt", encoding="utf-8", errors="replace", newline="\n")


def sha256_of(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def _just_now(http_date: str) -> bool:
    """True for an HTTP date less than an hour old, or ahead of this computer's clock."""
    try:
        when = parsedate_to_datetime(http_date)
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when < timedelta(hours=1)


def _date_of(http_date: str) -> str:
    if not http_date:
        return ""
    try:
        return parsedate_to_datetime(http_date).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


def _size_label(size: int | None) -> str:
    return f"{size / 1024**2:,.1f} MB" if size else "size unknown"

