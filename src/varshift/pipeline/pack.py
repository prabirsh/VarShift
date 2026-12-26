"""The ready-built data pack: databases built once from their original sources, for everyone to download.

tools/build_pack.py makes a pack, and the project's GitHub releases hold it. pack-BUILD.json lists it:

- the quick part is enough to annotate with: the databases, and a slice of the genome;
- the rest part is the whole genome, and the mapping between builds.

This module reads that list and brings the files, checked and unpacked, to the staging folder. The
manager decides what to install and does the installing. Nothing in the list is taken on trust: the
addresses are put together here, from names that are checked first, and a file must have the size and
SHA-256 listed for it both as it arrives and unpacked.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import threading
import zlib
from pathlib import Path
from urllib.parse import urlsplit

from .. import progress, quickstart
from ..errors import SetupError
from ..progress import Progress
from ..store import SCHEMA_VERSION
from .fetch import CHUNK, Fetcher, NoSpace, Stopped, Unreachable

log = logging.getLogger("varshift.data")

PACK_URL = "https://github.com/prabirsh/VarShift/releases/download/data-current/pack-{build}.json"
ASSET_URL = "https://github.com/prabirsh/VarShift/releases/download/{release}/{asset}"
PACK_SCHEMA = 1
QUICK, REST = "quick", "rest"
# Begins the name of every pack file in the downloads folder, where other files begin with their source's name.
PREFIX = "pack"
# A file that fails a check is fetched once more, in case it was damaged on the way.
TRIES = 2
MAX_FILE = 2 * 1024**3  # GitHub takes release files under 2 GiB
SAVE_EVERY = 10.0
# What a manifest entry takes from the pack. File names are this folder's own business.
ENTRY_KEYS = ("policy", "kind", "built_at", "source", "sources", "stats", "build_seconds", "slice")

_RELEASE = re.compile(r"data-\d{4}-(0[1-9]|1[0-2])")
_ASSET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.gz")
_SHA256 = re.compile(r"[0-9a-f]{64}")


# the list
def read_pack(fetcher: Fetcher, build: str, catalog: dict | None = None) -> dict:
    """The list of a build's pack, checked, with only the databases this VarShift knows.

    Raises Unreachable when GitHub doesn't answer, which may pass, and a plain SetupError when there
    is no pack or this VarShift can't use it. GitHub is asked once first, so when it is down that
    takes seconds rather than minutes of retries.
    """
    if catalog is None:
        from .manager import load_catalog

        catalog = load_catalog()
    url = PACK_URL.format(build=build)
    if (unanswered := fetcher.probe(url)) is not None:
        raise (Unreachable if unanswered.elsewhere else SetupError)(f"{urlsplit(url).hostname} {unanswered}")
    try:
        pack = json.loads(fetcher.read_text(url))
    except ValueError:
        pack = None
    if not isinstance(pack, dict) or not isinstance(pack.get("schema"), int):
        raise _unusable(build, "it isn't a list of files")
    if pack["schema"] != PACK_SCHEMA:
        raise SetupError(f"the {build} pack is of format {pack['schema']}, which needs a newer VarShift")
    if pack.get("data_schema") != SCHEMA_VERSION:
        raise SetupError(f"the {build} pack has data layout {pack.get('data_schema')}, and this VarShift reads layout {SCHEMA_VERSION}")
    if pack.get("build") != build:
        raise _unusable(build, f"it is for {pack.get('build')}")
    if not isinstance(pack.get("files"), dict):
        raise _unusable(build, "it lists no files")
    known = {}
    for key, item in pack["files"].items():
        artifact = catalog["artifacts"].get(item.get("database")) if isinstance(item, dict) else {}
        if artifact is None:
            log.info("The ready-built %s data has %s, which this VarShift doesn't use", build, key)
            continue
        if problem := _problem(item, artifact, build):
            raise _unusable(build, f"{key} has {problem}")
        known[key] = item
    pack["files"] = known
    for part in (QUICK, REST):
        if f"genome.{build}" not in items(pack, part):
            raise _unusable(build, f"its {part} part has no genome")
    return pack


def _unusable(build: str, why: str) -> SetupError:
    return SetupError(f"the {build} pack isn't one VarShift can use: {why}")


def _problem(item, artifact: dict, build: str) -> str | None:
    """What is wrong with one listed file, or None."""
    if not isinstance(item, dict):
        return "no details"
    genome = artifact.get("kind") == "genome"
    if item.get("part") not in (QUICK, REST):
        return "no part"
    if not isinstance(item.get("release"), str) or not _RELEASE.fullmatch(item["release"]):
        return "a release name that isn't one"
    if artifact.get("build") not in (None, build):
        return "another build's data"
    if genome != ("index" in item):
        return "a genome without its index" if genome else "an index it has no use for"
    for file in files_of(item):
        if not isinstance(file, dict) or not isinstance(file.get("asset"), str) or not _ASSET.fullmatch(file["asset"]):
            return "a file name that isn't one"
        if any(type(file.get(key)) is not int or file[key] <= 0 for key in ("size", "size_gz")) or file["size_gz"] >= MAX_FILE:
            return "a size that isn't one"
        if any(not isinstance(file.get(key), str) or not _SHA256.fullmatch(file[key]) for key in ("sha256", "sha256_gz")):
            return "a checksum that isn't one"
    if item.get("fingerprint") is not None and not isinstance(item["fingerprint"], str):
        return "a fingerprint that isn't one"
    entry = item.get("entry")
    if not isinstance(entry, dict) or entry.get("kind") != artifact.get("kind"):
        return "details of another kind of data"
    if not isinstance(entry.get("source"), dict) or not isinstance(entry["source"].get("version"), str):
        return "no word of the release it was built from"
    if not isinstance(entry.get("policy"), str) or not isinstance(entry.get("built_at"), str):
        return "no word of when it was built"
    if not all(isinstance(entry.get(key, {}), dict) for key in ("sources", "stats")):
        return "details that aren't in a form it can read"
    if bool(entry.get("slice")) != (genome and item["part"] == QUICK):
        return "a slice where the whole genome belongs, or the other way round"
    return None


def items(pack: dict, part: str) -> dict[str, dict]:
    """One part's files, by the database each installs."""
    return {item["database"]: item for item in pack["files"].values() if item["part"] == part}


def files_of(item: dict) -> list[dict]:
    """The files of one listed database: a genome has its index as a second one."""
    return [item, item["index"]] if "index" in item else [item]


def packed_size(item: dict) -> int:
    """Bytes to download for one database."""
    return sum(file["size_gz"] for file in files_of(item))


def disk_size(item: dict) -> int:
    """Bytes one database takes once unpacked."""
    return sum(file["size"] for file in files_of(item))


# the files
def fetch(fetcher: Fetcher, item: dict, downloads: Path, staging: Path, stop: threading.Event | None = None) -> list[Path]:
    """Download, check and unpack one database's files into staging, and return them, in the order listed.

    A file that fails a check is fetched once more. The downloads stay until forget is called, so a
    run stopped before the files are installed doesn't fetch them again. A genome's index, which is
    small, comes first: once the genome has downloaded as well, only unpacking is left.
    """
    fetched = {}
    for file in sorted(files_of(item), key=lambda file: file["size_gz"]):
        fetched[file["asset"]] = _fetch_file(fetcher, ASSET_URL.format(release=item["release"], asset=file["asset"]), file, downloads, staging, stop)
    return [fetched[file["asset"]] for file in files_of(item)]


def _fetch_file(fetcher: Fetcher, url: str, file: dict, downloads: Path, staging: Path, stop: threading.Event | None) -> Path:
    packed, target = _download_path(downloads, file), staging / file["asset"].removesuffix(".gz")
    tried = 0
    while True:
        try:
            if not _is_here(packed, file):
                fetcher.download(url, packed, file["size_gz"], stop=stop, expected_sha256=file["sha256_gz"])
            _unpack(packed, target, file, stop)
            return target
        except (Unreachable, Stopped, NoSpace):
            raise
        except SetupError as exc:
            packed.unlink(missing_ok=True)
            tried += 1
            if tried == TRIES:
                raise
            log.warning("  %s; fetching it once more", exc)


def _download_path(downloads: Path, file: dict) -> Path:
    return downloads / f"{PREFIX}__{file['asset']}"


def _is_here(packed: Path, file: dict) -> bool:
    """Whether an earlier run already downloaded this very file."""
    if not packed.is_file() or packed.stat().st_size != file["size_gz"]:
        return False
    with open(packed, "rb") as handle:
        digest = hashlib.sha256()
        while block := handle.read(CHUNK):
            digest.update(block)
    return digest.hexdigest() == file["sha256_gz"]


def _stopped(packed: Path) -> Stopped:
    return Stopped(f"unpacking {packed.name} stopped; the download is kept for next time")


def _unpack(packed: Path, target: Path, file: dict, stop: threading.Event | None) -> None:
    """Unpack a file, which must come to exactly the size and SHA-256 listed. One that doesn't is removed."""
    if stop is not None and stop.is_set():
        raise _stopped(packed)  # before the target is opened: another setup may be writing it by now
    digest, size = hashlib.sha256(), 0
    try:
        with progress.current().step(f"unpacking {target.name}", file["size"], unit="input") as step, gzip.open(packed, "rb") as reading, open(target, "wb") as out:
            while block := reading.read(CHUNK):
                size += len(block)
                if size > file["size"]:
                    break  # more than listed, so there is no telling where it would end
                digest.update(block)
                out.write(block)
                step.advance(size)
                if stop is not None and stop.is_set():
                    raise _stopped(packed)
        if size != file["size"] or digest.hexdigest() != file["sha256"]:
            raise SetupError(f"{file['asset']} unpacks to something other than what is listed for it")
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        target.unlink(missing_ok=True)
        raise SetupError(f"{file['asset']} doesn't unpack: {exc}") from exc
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def forget(downloads: Path, item: dict) -> None:
    """Remove a database's downloads, whole or part, once it is installed or given up on."""
    for file in files_of(item):
        path = _download_path(downloads, file)
        for left in (path, path.with_name(f"{path.name}.part"), path.with_name(f"{path.name}.part.json")):
            try:
                left.unlink(missing_ok=True)
            except OSError:
                pass  # the next clean-up takes it


class Saved(Progress):
    """Progress that shows or logs as usual, and also notes how far it has got for other processes to tell.

    `total` is every byte there is to download. The files under way and those finished count towards it.
    """

    def __init__(self, data_dir: Path, total: int, **settings):
        super().__init__(**settings)
        self._data_dir = data_dir
        self._total = total
        self._arrived: dict[str, int] = {}  # by file, so one that is fetched again isn't counted twice
        self._noted: tuple[float, int] | None = None

    def tick(self) -> None:
        super().tick()
        self._note()

    def _moved(self) -> None:
        super()._moved()
        self._note()

    def _end(self, step) -> None:
        with self._lock:
            self._count(step)
        super()._end(step)

    def _count(self, step) -> None:
        if step.unit == "bytes":
            self._arrived[step.label] = step.done

    def _note(self) -> None:
        with self._lock:
            now = self._clock()
            if self._noted is not None and now - self._noted[0] < SAVE_EVERY:
                return
            for step in self._steps:
                self._count(step)
            done = min(sum(self._arrived.values()), self._total)
            speed = None
            if self._noted is not None and done > self._noted[1]:
                speed = (done - self._noted[1]) / (now - self._noted[0])
            self._noted = (now, done)
            quickstart.save_progress(self._data_dir, done, self._total, speed)
