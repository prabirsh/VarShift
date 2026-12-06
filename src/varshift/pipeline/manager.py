"""First setup, weekly update and rollback of the local data.

The rule for every change: build beside the current data, test the new file, and only then switch.
A failed download, build or test leaves what is already installed untouched.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from .. import __version__
from ..builds import BUILDS, primary_contigs
from ..errors import DataError, SetupError
from ..genome import Genome, open_build_genome
from ..store import DB_DIR, GENOME_DIR, MANIFEST, SCHEMA_VERSION, DataStore, db_path, named_file
from ..advanced import ACCEPT, ALIAS, OWN_FILE, artifact_names, get_database
from . import advanced_builders, builders, changes
from .fetch import CHUNK, Fetcher, RemoteInfo, duration_label, md5_from_list

log = logging.getLogger("varshift.data")

SCORE_DIR = "scores"
SNAPSHOT_DIR = "snapshots"
DOWNLOAD_DIR = "downloads"
STAGING_DIR = "staging"
REPORT_DIR = "reports"
STILL_GOING_EVERY = 60
# Data folders updated by earlier versions kept the old files in snapshots/; they can still go back to them.
KEEP_SNAPSHOTS = 2
# Installed once and never updated, so they keep their fixed names. Everything else gets a new name per build.
FIXED_KINDS = ("genome", "liftover")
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


def download_total(items: list[UpdateItem]) -> tuple[int, bool]:
    """Bytes these updates download, a file two of them share counted once, and whether every size is known."""
    sizes = {source: size for item in items for source, size in item.sizes.items()}
    return sum(size for size in sizes.values() if size), all(sizes.values())


class LockHeld(SetupError):
    """Another setup or update is working in the data folder."""


class _Lock:
    """One setup or update at a time per data folder."""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if self._stale():
                self.path.unlink(missing_ok=True)
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            else:
                raise LockHeld(f"another setup or update is running in this data folder ({self.path})") from None
        with os.fdopen(descriptor, "w") as handle:
            handle.write(str(os.getpid()))
        return self

    def _stale(self) -> bool:
        try:
            pid = int(self.path.read_text().strip())
        except (OSError, ValueError):
            return True
        return not _process_alive(pid) or time.time() - self.path.stat().st_mtime > 3 * 86400

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def _process_alive(pid: int) -> bool:
    if os.name == "nt":
        # On Windows os.kill(pid, 0) would send a console Ctrl+C rather than test the process.
        import ctypes

        query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(query_limited_information, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class DataManager:
    def __init__(self, data_dir: Path, catalog: dict | None = None, fetcher: Fetcher | None = None):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.catalog = catalog or load_catalog()
        self.fetcher = fetcher or Fetcher(self.catalog["allowed_hosts"])
        self.manifest_path = self.data_dir / MANIFEST

    # manifest
    def load_manifest(self) -> dict:
        if self.manifest_path.is_file():
            with open(self.manifest_path, encoding="utf-8") as handle:
                return json.load(handle)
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
        """The files of an artifact. Given its manifest entry, a database is the file the entry names."""
        kind = self.catalog["artifacts"][name]["kind"]
        if kind == "genome":
            build = self.catalog["artifacts"][name]["build"]
            fasta = self.data_dir / GENOME_DIR / f"{build}.fa"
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
    def _download(self, source_id: str) -> tuple[Path, dict]:
        source = self.catalog["sources"][source_id]
        url = self._source_url(source_id)
        file_name = Path(urlsplit(url).path).name or source_id
        dest = self.data_dir / DOWNLOAD_DIR / f"{source_id}__{file_name}"
        meta_path = dest.with_name(dest.name + ".meta.json")
        remote = self.fetcher.head(url)
        if dest.is_file() and meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (meta.get("etag"), meta.get("last_modified")) == (remote.etag, remote.last_modified):
                log.info("  already downloaded: %s", source["name"])
                return dest, meta
        # A fixed archive such as Zenodo lists its checksum once, so it is kept in the catalog.
        expected = source.get("md5")
        if "md5_url" in source:
            fields = self.fetcher.read_text(source["md5_url"]).split()
            expected = fields[0].lower() if fields else None
        elif "md5_list" in source:
            expected = md5_from_list(self.fetcher.read_text(source["md5_list"]), file_name)
        log.info("  downloading %s (%s)", source["name"], _size_label(remote.size))
        meta = self.fetcher.download(url, dest, source["max_mb"] * 1024 * 1024, expected)
        meta["license"] = source.get("license", "")
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return dest, meta

    def _cleanup_downloads(self, shared_with: list[str]) -> None:
        folder = self.data_dir / DOWNLOAD_DIR
        needed = {source for name in shared_with for source in self.catalog["artifacts"][name]["sources"]}
        for path in folder.iterdir():
            source_id = path.name.split("__", 1)[0]
            if source_id not in needed:
                path.unlink(missing_ok=True)

    # build one artifact
    def _build(self, name: str, options: dict) -> dict:
        """Download inputs and build into staging. Returns the record for the manifest."""
        artifact = self.catalog["artifacts"][name]
        started = time.time()
        metas: dict[str, dict] = {}
        paths: dict[str, Path] = {}
        for source_id in artifact["sources"]:
            if self.catalog["sources"][source_id].get("stream"):
                continue
            paths[source_id], metas[source_id] = self._download(source_id)

        log.info("  building %s", name)
        building = time.time()
        with _still_going(f"building {name}"):
            files, stats = self._build_files(name, paths, metas, options)
        finished = time.time()
        return {
            "name": name,
            "files": files,
            "stats": stats,
            "metas": metas,
            "seconds": round(finished - started, 1),
            "build_seconds": round(finished - building, 1),
        }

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
        }

    def _publish(self, manifest: dict, built: dict, run: str | None = None) -> None:
        """Put a new build in place, then switch to it."""
        self._switch(manifest, built["name"], self._place(built), run)

    def _place(self, built: dict) -> dict:
        """Move a checked build out of staging, and return its manifest entry. Nothing uses it yet.

        A database gets a new file name, so nothing in use is moved or overwritten.
        """
        name = built["name"]
        entry = self._entry(built)
        if self.catalog["artifacts"][name]["kind"] in FIXED_KINDS:
            targets = self._artifact_paths(name)
        else:
            targets = [self._versioned_path(name, entry["source"]["version"])]
            entry["file"] = targets[0].name
        for source, target in zip(built["files"], targets):
            os.replace(source, target)
            if os.name != "nt":
                target.chmod(0o444 if target.suffix in (".sqlite", ".bw") else 0o644)
        entry["files"] = {t.name: {"size": t.stat().st_size, "sha256": _sha256(t)} for t in targets}
        return entry

    def _switch(self, manifest: dict, name: str, entry: dict, run: str | None = None) -> None:
        """Switch to a placed build by saving the manifest; a running annotation keeps its old file.

        The entry it replaces goes into the entry's history for rollback, and a build prepared for
        the same database is no longer needed, nor is a note that you went back from one of its
        releases. `run` names the update this is part of.
        """
        versioned = "file" in entry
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
    def setup(self, builds: list[str], options: dict | None = None, force: bool = False) -> list[dict]:
        options = options or {}
        self._prepare_folders()
        with _Lock(self.data_dir / ".lock"):
            manifest = self.load_manifest()
            manifest["builds"] = sorted(set(manifest.get("builds", [])) | set(builds))
            self._save_manifest(manifest)
            plan = self._plan(sorted(set(manifest["builds"])))
            began = time.monotonic()
            done = []
            for number, name in enumerate(plan, 1):
                if name in manifest["files"] and not force and all(p.exists() for p in self._artifact_paths(name, manifest["files"][name])):
                    log.info("[%d/%d] %s is already installed", number, len(plan), name)
                    continue
                log.info("[%d/%d] %s", number, len(plan), name)
                built = self._build(name, options)
                self._publish(manifest, built)
                log.info("  finished %s in %s", name, duration_label(built["seconds"]))
                done.append({"artifact": name, "stats": built["stats"], "seconds": built["seconds"]})
                self._cleanup_downloads(plan[number:])
            self._cleanup_downloads([])
            self._write_report("setup", {"builds": manifest["builds"], "installed": done})
            log.info("Setup finished in %s", duration_label(time.monotonic() - began))
            return done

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
        with _Lock(self.data_dir / ".lock"):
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
            self._write_report("add", {"database": database.name, "installed": done})
            return done

    def remove(self, name: str) -> list[str]:
        database = get_database(name)
        if database is None or database.access == ALIAS:
            raise SetupError(f"{name} is not an advanced database you can remove; see: varshift databases")
        with _Lock(self.data_dir / ".lock"):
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
                try:
                    url = self._source_url(source_id)
                    remote = self.fetcher.head(url)
                except SetupError as exc:
                    item.error = str(exc)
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
        hold = hold or {}
        self._prepare_folders()
        with _Lock(self.data_dir / ".lock"):
            items = self.check_updates()
            manifest = self.load_manifest()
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
            self._cleanup_downloads([])
            self._prune_snapshots()
            self._sweep(manifest)
            self._write_report("update", {"run": run, "items": [vars(i) for i in items]})
            return items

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
        with _Lock(self.data_dir / ".lock"):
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
                elif _sha256(target) != recorded.get("sha256"):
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


@contextmanager
def _still_going(what: str):
    """Some builds run for minutes with nothing to report. A line each minute shows they haven't stopped."""
    began = time.monotonic()
    finished = threading.Event()

    def speak():
        while not finished.wait(STILL_GOING_EVERY):
            log.info("    still %s, %s so far", what, duration_label(time.monotonic() - began))

    speaker = threading.Thread(target=speak, daemon=True)
    speaker.start()
    try:
        yield
    finally:
        finished.set()
        speaker.join()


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


def _sha256(path: Path) -> str:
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

