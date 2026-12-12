"""Run VarShift end to end on the small real data set kept in demo/, with no download."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from ..annotate import Annotator
from ..answer import decide, render_answer
from ..batch import annotate_list, annotate_vcf, vcf_columns
from ..errors import DataError, VarShiftError
from ..genome import open_build_genome
from ..output import ReportContext, ReportFolder, open_file_sink
from ..store import DB_DIR, GENOME_DIR, MANIFEST, SCHEMA_VERSION, DataStore
from ..term import Terminal
from . import builders
from .selftest import run_selftest
from .manager import sha256_of, utc_now

BUILDS = ("hg19", "hg38")
# The demo opens with one variant written the way three sources write it.
THREE_NAMES = (
    ("BRAF V600E", "as a paper writes it"),
    ("NM_004333.6:c.1799T>A", "as a lab report writes it"),
    ("chr7-140453136-A-T", "as gnomAD writes it"),
)


def find_demo_dir(explicit: str | None = None) -> Path:
    candidates = [Path(explicit)] if explicit else []
    candidates += [Path(__file__).resolve().parents[3] / "demo", Path.cwd() / "demo"]
    for candidate in candidates:
        if (candidate / "sources").is_dir():
            return candidate
    raise DataError("cannot find the demo folder; run this from the VarShift repository, or add demodir=PATH")


def build_demo_store(demo_dir: Path, data_dir: Path) -> dict:
    """Build a complete data folder from demo/sources using the same builders as a real setup."""
    sources = demo_dir / "sources"
    db_dir = data_dir / DB_DIR
    genome_dir = data_dir / GENOME_DIR
    db_dir.mkdir(parents=True, exist_ok=True)
    genome_dir.mkdir(parents=True, exist_ok=True)
    provenance = json.loads((sources / "provenance.json").read_text(encoding="utf-8"))
    files: dict[str, dict] = {}

    def record(name: str, stats: dict, version_key: str) -> None:
        files[name] = {
            "policy": "demo",
            "kind": name.split(".")[0],
            "built_at": utc_now(),
            "source": {"version": provenance["versions"].get(version_key, provenance["date"]), "name": version_key},
            "stats": stats,
            "files": {},
        }

    for build in BUILDS:
        fasta = genome_dir / f"{build}.fa"
        stats = builders.build_genome(sources / f"{build}.windows.fa.gz", fasta)
        record(f"genome.{build}", stats, f"genome.{build}")
    manifest = {"schema": SCHEMA_VERSION, "builds": list(BUILDS), "created": utc_now(), "demo": True, "files": files}

    for build in BUILDS:
        stats = builders.build_transcripts(
            {"refseq": sources / f"refseq.{build}.gff.gz", "mane": sources / "mane.summary.txt.gz"},
            db_dir / f"transcripts.{build}.sqlite",
            build,
        )
        record(f"transcripts.{build}", stats, f"refseq.{build}")
        genome = open_build_genome(genome_dir, build)
        try:
            stats = builders.build_clinvar(
                sources / f"clinvar.{build}.vcf.gz",
                sources / "variant_summary.txt.gz",
                db_dir / f"clinvar.{build}.sqlite",
                build,
                genome,
            )
        finally:
            genome.close()
        record(f"clinvar.{build}", stats, f"clinvar.{build}")
    for source, target in (("hg19", "hg38"), ("hg38", "hg19")):
        stats = builders.build_liftover(sources / f"chain.{source}_{target}.gz", db_dir / f"liftover.{source}_{target}.sqlite", source, target)
        record(f"liftover.{source}_{target}", stats, f"chain.{source}_{target}")
    stats = builders.build_genes(
        {
            "hgnc": sources / "hgnc.txt.gz",
            "clingen_validity": sources / "clingen_validity.csv.gz",
            "clingen_dosage": sources / "clingen_dosage.tsv.gz",
            "gnomad_constraint": sources / "gnomad_constraint.tsv.gz",
            "hpo_diseases": sources / "hpo_diseases.txt.gz",
        },
        db_dir / "genes.sqlite",
    )
    record("genes", stats, "hgnc")
    with builders.open_text(sources / "pfam_regions.tsv.gz") as pfam:
        stats = builders.build_proteins(sources / "uniprot.dat.gz", pfam, db_dir / "proteins.sqlite")
    record("proteins", stats, "uniprot")
    stats = builders.build_civic(sources / "civic_variants.tsv.gz", sources / "civic_evidence.tsv.gz", db_dir / "civic.sqlite")
    record("civic", stats, "civic")
    for name, entry in files.items():
        if name.startswith("genome."):
            fasta = genome_dir / f"{name.split('.')[1]}.fa"
            paths = [fasta, Path(f"{fasta}.fai")]
        else:
            paths = [db_dir / f"{name}.sqlite"]
        # The same record as a real setup keeps, so varshift doctor verify can check the demo too.
        entry["files"] = {path.name: {"size": path.stat().st_size, "sha256": sha256_of(path)} for path in paths}
    manifest["updated"] = utc_now()
    (data_dir / MANIFEST).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def moment_lines(found: list[tuple[str, str, dict | None]]) -> list[str]:
    """The names with where each source writes them, then whether they really are one variant.

    Each entry is (name, label, best record), the record None when the name gave nothing. The claim
    is made only when every name lands on the same positions, so a data change can't make it false.
    """
    width = max(len(name) for name, _, _ in found)
    places = [_places(record) for _, _, record in found]
    lines = ["Three names people use for one variant:"]
    lines += [f"  {name.ljust(width)}   {label}" for name, label, _ in found]
    lines.append("")
    if len(set(places)) == 1 and places[0] != _NOT_PLACED:
        lines.append(f"All three are one variant: {places[0]}")
    else:
        lines.append("These names gave different variants:")
        lines += [f"  {name.ljust(width)}   {place}" for (name, _, _), place in zip(found, places)]
    return lines


_NOT_PLACED = "not placed"


def _places(record: dict | None) -> str:
    variant = (record or {}).get("variant") or {}
    found = [f"{variant[build]['key']} ({build})" for build in BUILDS if (variant.get(build) or {}).get("key")]
    return ", ".join(found) or _NOT_PLACED


def _show_moment(annotator: Annotator, term: Terminal) -> None:
    """Annotate the three names, say whether they agree, and show the first one's answer."""
    found, first = [], None
    for name, label in THREE_NAMES:
        try:
            answer = decide(annotator.annotate_text(name, "hg19"))
        except VarShiftError:
            found.append((name, label, None))
            continue
        found.append((name, label, answer.best or answer.records[0]))
        first = first or answer
    term.write("\n".join(moment_lines(found)) + "\n\n")
    if first is not None:
        term.write(render_answer(first, term, data_note="demo data"))


def run_demo(demo_dir_text: str | None, out: Path, force: bool = False) -> int:
    demo_dir = find_demo_dir(demo_dir_text)
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="varshift-demo-", dir=out))
    try:
        print(f"Building a small data set from {demo_dir / 'sources'}. Nothing is downloaded.")
        started = time.time()
        build_demo_store(demo_dir, work)
        print(f"  built in {time.time() - started:.1f} s\n")

        store = DataStore(work)
        try:
            annotator = Annotator(store)
            _show_moment(annotator, Terminal.detect())
            print()
            results = run_selftest(store)
            failed = [r for r in results if not r["passed"]]
            print(f"Known variants: {len(results) - len(failed)} of {len(results)} passed")
            for result in failed:
                print(f"  FAIL {result['name']}: {result['detail']}")

            installed, versions = store.installed(), store.versions()

            print("\nAnnotating demo/variants.txt (p., c., g. and rs inputs)")
            context = ReportContext(input_name="variants.txt", installed=installed, versions=versions)
            folder = ReportFolder(out / "variants", context, force)
            counts = annotate_list(annotator, demo_dir / "variants.txt", folder, None)
            folder.close()
            json_sink = open_file_sink(out / "variants" / "results.json", context, force)
            annotate_list(annotator, demo_dir / "variants.txt", json_sink, None)
            json_sink.close()
            print(f"  {counts['results']} results, {counts['errors']} not annotated. Open: {folder.paths[0]}")

            print("\nAnnotating demo/demo.hg19.vcf")
            vcf = demo_dir / "demo.hg19.vcf"
            context = ReportContext(input_name="demo.hg19.vcf", prefix=vcf_columns(vcf), installed=installed, versions=versions)
            folder = ReportFolder(out / "demo.hg19", context, force)
            counts = annotate_vcf(annotator, vcf, folder, None)
            folder.close()
            print(f"  {counts['annotated']} annotated, {counts['ref_mismatch']} REF mismatches on purpose. Open: {folder.paths[0]}")
        finally:
            store.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"\nDemo finished. To open the folder: {open_hint(out)}")
    return 1 if failed else 0


def open_hint(folder: Path, platform: str | None = None) -> str:
    """The command that opens a folder in this system's file manager, so the demo can say how, not only where."""
    platform = platform or _platform()
    try:
        relative = Path(os.path.relpath(folder))
        shown = folder if relative.parts[:1] == ("..",) else relative
    except ValueError:  # another drive on Windows
        shown = folder
    if platform == "wsl" and shown.anchor:
        # explorer.exe needs a Windows path for a folder it can't reach from where we are.
        return f"explorer.exe \"$(wslpath -w '{shown.as_posix()}')\""
    text = str(shown) if platform == "windows" else shown.as_posix()
    if " " in text:
        text = f'"{text}"'
    command = {"windows": "explorer", "wsl": "explorer.exe", "mac": "open"}.get(platform, "xdg-open")
    return f"{command} {text}"


def _platform() -> str:
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "mac"
    if os.environ.get("WSL_DISTRO_NAME"):
        return "wsl"
    try:
        return "wsl" if "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower() else "linux"
    except OSError:
        return "linux"



