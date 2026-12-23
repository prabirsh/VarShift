#!/usr/bin/env python3
"""Make the ready-built data pack for one genome build, from a complete data folder.

    python tools/build_pack.py DATA_DIR OUT_DIR build=hg19 release=data-YYYY-MM [run_url=URL]

Maintainers only: the monthly workflow runs it after a setup from the original sources. It writes
the files of a GitHub release into OUT_DIR, and pack-BUILD.json, which lists them:

- the quick part is what a first setup needs to start: the databases and a slice of the genome;
- the rest part is the whole genome, and the mapping between builds when both are installed.

A database goes in only when sources.json says every source of it may be shared again. The data
folder is only read. OUT_DIR appears complete or not at all, and must be new or empty, because
everything in it is uploaded.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from varshift import __version__  # noqa: E402
from varshift.errors import SetupError, VarShiftError  # noqa: E402
from varshift.pipeline.fingerprint import fingerprint  # noqa: E402
from varshift.pipeline.manager import BUILDS, FIXED_KINDS, load_catalog, utc_now  # noqa: E402
from varshift.pipeline.slice import cut_slice, slice_regions  # noqa: E402
from varshift.progress import size_text  # noqa: E402
from varshift.store import GENOME_DIR, MANIFEST, SCHEMA_VERSION, db_path, named_file, read_manifest  # noqa: E402

PACK_SCHEMA = 1
MAX_FILE = 2 * 1024**3  # GitHub takes release files under 2 GiB
PIECE = 4 * 1024**2
WORKERS = min(os.cpu_count() or 1, 6)
# What of a manifest entry holds for every computer. The rest, such as file names and history, is this folder's own.
ENTRY_KEYS = ("policy", "kind", "built_at", "source", "sources", "stats", "build_seconds")
USAGE = "python tools/build_pack.py DATA_DIR OUT_DIR build=hg19 release=data-YYYY-MM [run_url=URL]"


def quick_databases(build: str) -> list[str]:
    return [f"transcripts.{build}", f"clinvar.{build}", "proteins", "civic", "genes"]


def mappings() -> list[str]:
    return ["liftover.hg19_hg38", "liftover.hg38_hg19"]


def packable(build: str) -> list[str]:
    """Everything a pack for this build could hold, whether or not its sources may be shared."""
    return [f"genome.{build}", *quick_databases(build), *mappings()]


def unshared(catalog: dict, name: str) -> str | None:
    """The first source of a database that sources.json doesn't say may be shared, by its title."""
    for source_id in catalog["artifacts"][name]["sources"]:
        source = catalog["sources"][source_id]
        if source.get("redistribute") is not True:
            return source["name"]
    return None


def _member(piece: bytes) -> bytes:
    """One piece as a complete gzip file of its own, with no name or date in it."""
    packer = zlib.compressobj(6, zlib.DEFLATED, 31)
    return packer.compress(piece) + packer.flush()


def compress(source: Path, target: Path) -> dict:
    """Gzip a file, several pieces at once. Returns the size and SHA-256 of both files.

    The pieces follow one another in one file, which gzip readers unpack as a whole. The same input
    always gives the same bytes. Level 6: level 9 saves 3% of a genome and takes over twice as long.
    """
    whole, packed = hashlib.sha256(), hashlib.sha256()
    size = size_gz = 0
    waiting: deque = deque()
    with ThreadPoolExecutor(WORKERS) as pool, open(source, "rb") as reading, open(target, "wb") as out:
        while True:
            piece = reading.read(PIECE)
            if piece:
                whole.update(piece)
                size += len(piece)
                waiting.append(pool.submit(_member, piece))
            while waiting and (not piece or len(waiting) > 2 * WORKERS):
                member = waiting.popleft().result()
                size_gz += len(member)
                if size_gz >= MAX_FILE:
                    for job in waiting:
                        job.cancel()
                    raise SetupError(f"{target.name} would be {size_text(MAX_FILE)} or more, and GitHub takes release files under that size")
                packed.update(member)
                out.write(member)
            if not piece:
                break
    return {"size": size, "size_gz": size_gz, "sha256": whole.hexdigest(), "sha256_gz": packed.hexdigest()}


def _add(work: Path, path: Path, asset: str, recorded: dict | None) -> dict:
    """Compress one file into the pack. recorded is the manifest's note of it, or None for a file made here."""
    began = time.time()
    facts = compress(path, work / f"{asset}.gz")
    if recorded is not None and (recorded.get("size"), recorded.get("sha256")) != (facts["size"], facts["sha256"]):
        raise SetupError(f"{path.name} isn't the file that was installed: its size or SHA-256 differs from the manifest's; to check the folder: varshift doctor verify")
    print(f"  {asset}.gz: {size_text(facts['size'])} to {size_text(facts['size_gz'])}, {time.time() - began:.0f} s", flush=True)
    return {"asset": f"{asset}.gz", **facts}


class _Data:
    """The data folder a pack is made from, read once and never changed."""

    def __init__(self, folder: Path, build: str):
        self.folder = Path(folder)
        if not (self.folder / MANIFEST).is_file():
            raise SetupError(f"{folder} has no installed data")
        self.manifest = read_manifest(self.folder / MANIFEST)
        if self.manifest.get("schema") != SCHEMA_VERSION:
            raise SetupError(f"{folder} uses data layout {self.manifest.get('schema')}, but this version makes packs of layout {SCHEMA_VERSION}")
        self.build = build

    def entry(self, name: str) -> dict:
        return self.manifest["files"].get(name) or {}

    def database(self, name: str) -> Path:
        path = db_path(self.folder, name, self.entry(name))
        if name not in self.manifest["files"] or not path.is_file():
            raise SetupError(f"{name} isn't installed in {self.folder}, so the pack would lack it")
        return path

    def genome(self) -> Path:
        name = f"genome.{self.build}"
        if self.entry(name).get("slice"):
            raise SetupError(f"{self.folder} has only the quick-start genome for {self.build}; a pack is made from the full one")
        path = named_file(self.folder, GENOME_DIR, f"{self.build}.fa", self.entry(name))
        if name not in self.manifest["files"] or not path.is_file():
            raise SetupError(f"{name} isn't installed in {self.folder}, so the pack would lack it")
        return path

    def recorded(self, name: str, path: Path) -> dict:
        return (self.entry(name).get("files") or {}).get(path.name) or {}


def _check_words(build: str, release: str, run_url: str) -> None:
    if build not in BUILDS:
        raise SetupError(f"build={build}: a pack is for one of {', '.join(BUILDS)}")
    if not re.fullmatch(r"data-\d{4}-(0[1-9]|1[0-2])", release):
        raise SetupError(f"release={release}: a release is named after its month, as in data-2027-01")
    if run_url and not run_url.startswith("https://github.com/"):
        raise SetupError(f"run_url={run_url}: this is the address of the GitHub run that made the pack")


def _check_out(data_dir: Path, out_dir: Path) -> None:
    if out_dir.resolve().is_relative_to(data_dir.resolve()):
        raise SetupError(f"{out_dir} is inside the data folder, which this only reads; choose another")
    if out_dir.exists() and not out_dir.is_dir():
        raise SetupError(f"{out_dir} is a file, not a folder")
    if out_dir.is_dir() and any(out_dir.iterdir()):
        raise SetupError(f"{out_dir} isn't empty, and everything in it would be uploaded; choose a new folder")


def build_pack(data_dir: Path, out_dir: Path, build: str, release: str, run_url: str = "") -> dict:
    """Write the pack's files and pack-BUILD.json into out_dir. Returns what pack-BUILD.json holds."""
    data_dir, out_dir = Path(data_dir), Path(out_dir)
    _check_words(build, release, run_url)
    data = _Data(data_dir, build)
    _check_out(data_dir, out_dir)
    catalog = load_catalog()
    genome = data.genome()
    quick, left_out = [], []
    for name in quick_databases(build):
        source = unshared(catalog, name)
        if source is None:
            quick.append((name, data.database(name)))
        else:
            left_out.append((name, source))
    rest = []
    if set(BUILDS) <= set(data.manifest.get("builds", [])):
        for name in mappings():
            source = unshared(catalog, name)
            if source is None:
                rest.append((name, data.database(name)))
            else:
                left_out.append((name, source))
    regions_from = data.database(f"transcripts.{build}"), data.database(f"clinvar.{build}")
    if source := unshared(catalog, f"genome.{build}"):
        raise SetupError(f"sources.json doesn't say {source} may be shared, and a pack is nothing without its genome")

    out_dir.parent.mkdir(parents=True, exist_ok=True)
    # Beside the output folder, so that finishing is one rename. Removed whatever stops the run.
    work = Path(tempfile.mkdtemp(prefix=f"{out_dir.name}-unfinished-", dir=out_dir.parent))
    try:
        files: dict[str, dict] = {}

        def add(name: str, part: str, path: Path, asset: str, entry: dict, database: str | None = None, made_here: bool = False) -> None:
            database = database or name
            item = {"part": part, "database": database, "release": release}
            item.update(_add(work, path, asset, None if made_here else data.recorded(database, path)))
            taken = None
            if entry["kind"] == "genome":
                index = Path(f"{path}.fai")
                item["index"] = _add(work, index, f"{asset}.fai", None if made_here else data.recorded(database, index))
            elif entry["kind"] not in FIXED_KINDS:
                taken = data.entry(database).get("fingerprint") or fingerprint(path)
            files[name] = {**item, "fingerprint": taken, "entry": entry}

        def shared_entry(name: str) -> dict:
            return {key: data.entry(name)[key] for key in ENTRY_KEYS if key in data.entry(name)}

        print(f"Building the {build} pack for {release}", flush=True)
        for name, path in quick:
            add(name, "quick", path, f"{name}.sqlite", shared_entry(name))
        cut = work / f"{build}.slice.fa"
        stats = cut_slice(genome, slice_regions(*regions_from), cut)
        entry = {**shared_entry(f"genome.{build}"), "slice": True, "stats": {"windows": stats["windows"], "bases": stats["bases"]}}
        entry.pop("build_seconds", None)
        add(f"genome.{build}.slice", "quick", cut, cut.name, entry, database=f"genome.{build}", made_here=True)
        cut.unlink()
        Path(f"{cut}.fai").unlink()
        for name, path in rest:
            add(name, "rest", path, f"{name}.sqlite", shared_entry(name))
        add(f"genome.{build}", "rest", genome, f"{build}.fa", shared_entry(f"genome.{build}"))

        pack = {
            "schema": PACK_SCHEMA,
            "data_schema": SCHEMA_VERSION,
            "varshift_version": __version__,
            "build": build,
            "created": utc_now(),
            "release": release,
            "run_url": run_url,
            "files": files,
            "deltas": {},
        }
        (work / f"pack-{build}.json").write_text(json.dumps(pack, indent=2) + "\n", encoding="ascii", newline="\n")
        if os.name != "nt":
            work.chmod(0o755)  # a temporary folder is made for its owner only
        if out_dir.is_dir():
            out_dir.rmdir()  # empty, as checked above; a folder something was put in since then stops this
        work.rename(out_dir)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    for name, source in left_out:
        print(f"Left out: {name}, because the terms for sharing {source} aren't confirmed in sources.json. A setup builds it from its sources.")
    for part in ("quick", "rest"):
        items = [asset for item in files.values() if item["part"] == part for asset in (item, item.get("index")) if asset]
        print(f"{part}: {size_text(sum(i['size_gz'] for i in items))} to download, {size_text(sum(i['size'] for i in items))} on disk, {len(items)} files")
    print(f"Wrote {out_dir / f'pack-{build}.json'}")
    return pack


def main(argv: list[str] | None = None) -> int:
    folders, words = [], {}
    for word in sys.argv[1:] if argv is None else argv:
        key, equals, value = word.partition("=")
        if equals and key in ("build", "release", "run_url"):
            words[key] = value
        else:
            folders.append(word)
    if len(folders) != 2 or not {"build", "release"} <= set(words):
        print(f"Usage: {USAGE}", file=sys.stderr)
        return 2
    try:
        build_pack(Path(folders[0]), Path(folders[1]), **words)
    except (VarShiftError, OSError) as exc:
        print(f"No pack was made: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
