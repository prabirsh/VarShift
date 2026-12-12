"""What an update changes: the database in use compared with its new build, before the switch.

Every database gets its records gained and lost, per table. ClinVar also gets its variants added,
removed and reclassified, with a list of every reclassified variant, and transcripts get those added,
removed and given a new version, and the genes whose MANE Select transcript changes.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from ..links import build_links
from ..store import open_readonly, readonly_uri

GROUPS = ("Pathogenic or Likely pathogenic", "VUS", "Benign or Likely benign", "Conflicting", "Other")
TOP_GENES = 5
LIST_COLUMNS = ("gene", "variant", "old_classification", "new_classification", "old_review_status", "new_review_status", "clinvar_link")
# varshift changes names this many genes whose MANE Select transcript changes; the summary keeps them all.
SHOW_GENES = 10
# The new build is the main database and the one in use is attached as old. Every query is a fixed string.
_TABLES = {
    "old": "SELECT name FROM old.sqlite_master WHERE type = 'table' ORDER BY name",
    "new": "SELECT name FROM main.sqlite_master WHERE type = 'table' ORDER BY name",
}
# Only a plain lowercase name is counted, as VarShift's own builders name their tables; SQLite's own
# tables, such as sqlite_stat1, hold no records.
_PLAIN_TABLE = re.compile(r"(?!sqlite_)[a-z][a-z0-9_]*")
_ADDED = (
    "SELECT count(*) FROM main.clinvar n WHERE NOT EXISTS "
    "(SELECT 1 FROM old.clinvar o WHERE o.contig = n.contig AND o.pos = n.pos AND o.ref = n.ref AND o.alt = n.alt)"
)
_REMOVED = (
    "SELECT count(*) FROM old.clinvar o WHERE NOT EXISTS "
    "(SELECT 1 FROM main.clinvar n WHERE o.contig = n.contig AND o.pos = n.pos AND o.ref = n.ref AND o.alt = n.alt)"
)
_CHANGED = (
    "SELECT n.gene, n.contig, n.pos, n.ref, n.alt, n.variation_id, o.classification, n.classification, o.review_status, n.review_status "
    "FROM main.clinvar n JOIN old.clinvar o ON o.contig = n.contig AND o.pos = n.pos AND o.ref = n.ref AND o.alt = n.alt "
    "WHERE o.classification IS NOT n.classification ORDER BY n.gene, n.contig, n.pos"
)
_VERSIONS = {
    "old": "SELECT base, max(version) FROM old.transcripts GROUP BY base",
    "new": "SELECT base, max(version) FROM main.transcripts GROUP BY base",
}
_MANE_SELECT = {
    "old": "SELECT gene, accession FROM old.transcripts WHERE mane = 'MANE Select'",
    "new": "SELECT gene, accession FROM main.transcripts WHERE mane = 'MANE Select'",
}


def group_of(classification: str | None) -> str:
    """The group of a ClinVar classification, as the HTML report groups them."""
    text = (classification or "").lower()
    if "conflicting" in text:
        return "Conflicting"
    if "benign" in text and "pathogenic" not in text:
        return "Benign or Likely benign"
    if "pathogenic" in text:
        return "Pathogenic or Likely pathogenic"
    if "uncertain" in text:
        return "VUS"
    return "Other"


def compare(name: str, old_db: Path, new_db: Path, reports: Path, date: str, versions: tuple[str, str] = ("", "")) -> dict:
    """Compare two builds of one database, save the summary in `reports`, and return it.

    Both files are opened read-only in one connection, so neither changes. A summary made on a day
    that already has one for this database is saved beside it, never over it.
    """
    reports.mkdir(parents=True, exist_ok=True)
    stem = _free_stem(reports, f"changes-{date}-{name}")
    summary: dict = {
        "name": name,
        "date": date,
        "made_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "old": {"version": versions[0], "file": Path(old_db).name},
        "new": {"version": versions[1], "file": Path(new_db).name},
        "saved_as": f"{stem}.json",
    }
    con = open_readonly(new_db)
    try:
        con.execute("ATTACH DATABASE ? AS old", (readonly_uri(old_db),))
        summary["tables"] = _table_counts(con)
        kind = name.split(".")[0]
        if kind == "clinvar":
            summary["clinvar"] = _clinvar(con, reports / f"{stem}.tsv")
        elif kind == "transcripts":
            summary["transcripts"] = _transcripts(con)
    finally:
        con.close()
    (reports / summary["saved_as"]).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def latest_summaries(reports: Path, count: int = 10) -> list[dict]:
    """The newest saved summaries first. One that can't be read is passed over."""
    found = []
    for path in sorted(reports.glob("changes-*.json")) if reports.is_dir() else []:
        try:
            summary = json.loads(path.read_text(encoding="utf-8"))
            key = (str(summary["made_at"]), _repeat_of(path.name))
            # Kept only if it can be shown: a damaged one must not stop the others being listed.
            summary_lines(summary, "", reports)
            state_of(summary, {})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
            continue
        found.append((key, summary))
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [summary for _, summary in found[:count]]


def state_of(summary: dict, manifest: dict) -> str:
    """Whether the build a summary describes is in use, ready to switch to, or neither any more."""
    name, file = summary["name"], summary["new"]["file"]
    if manifest.get("files", {}).get(name, {}).get("file") == file:
        return "in use"
    if manifest.get("prepared", {}).get(name, {}).get("file") == file:
        return f"ready to switch: varshift update approve={name}"
    return "not in use"


def summary_lines(summary: dict, state: str, reports: Path) -> list[str]:
    """One summary as varshift changes prints it."""
    before, after = summary["old"].get("version") or "the earlier version", summary["new"].get("version") or "the new version"
    lines = [f"{summary['name']}, {before} to {after} ({state}); compared on {summary['date']}"]
    clinvar = summary.get("clinvar")
    if clinvar:
        lines.append(f"  Variants: {clinvar['added']:,} added, {clinvar['removed']:,} removed, {clinvar['reclassified']:,} reclassified")
        lines += [f"    {change['count']:,} {change['from']} to {change['to']}" for change in clinvar["directions"]]
        if clinvar["genes"]:
            lines.append("  Most reclassified: " + ", ".join(f"{gene['gene']} ({gene['count']:,})" for gene in clinvar["genes"]))
        if clinvar["reclassified"]:
            lines.append(f"  Every reclassified variant: {reports / clinvar['list']}")
    transcripts = summary.get("transcripts")
    if transcripts:
        lines.append(
            f"  Transcripts: {transcripts['added']:,} added, {transcripts['removed']:,} removed, {transcripts['new_versions']:,} given a new version"
        )
        genes = transcripts["mane_genes"]
        if genes:
            named = ", ".join(genes[:SHOW_GENES]) + (f" and {len(genes) - SHOW_GENES:,} more" if len(genes) > SHOW_GENES else "")
            lines.append(f"  MANE Select changes for {len(genes):,} gene{'' if len(genes) == 1 else 's'}: {named}")
        else:
            lines.append("  MANE Select: no changes")
    if summary.get("tables"):
        lines.append("  Records: " + ", ".join(_table_text(table, counts) for table, counts in summary["tables"].items()))
    return lines


def _free_stem(reports: Path, stem: str) -> str:
    """The stem itself, or with -2, -3 and so on when a summary of the same day already has it."""
    candidate, number = stem, 1
    while (reports / f"{candidate}.json").exists() or (reports / f"{candidate}.tsv").exists():
        number += 1
        candidate = f"{stem}-{number}"
    return candidate


def _repeat_of(file_name: str) -> int:
    """2 for changes-DATE-NAME-2.json, so two summaries made in the same instant still sort in order."""
    match = re.search(r"-(\d+)\.json$", file_name)
    return int(match.group(1)) if match else 1


def _table_counts(con: sqlite3.Connection) -> dict:
    counts: dict = {}
    for side in ("old", "new"):
        for (table,) in con.execute(_TABLES[side]).fetchall():
            if not _PLAIN_TABLE.fullmatch(table):
                continue
            if side == "old":
                count = con.execute(f"SELECT count(*) FROM old.{table}").fetchone()[0]
            else:
                count = con.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0]
            counts.setdefault(table, {"old": None, "new": None})[side] = count
    return counts


def _table_text(table: str, counts: dict) -> str:
    if counts["old"] is None:
        return f"{table} {counts['new']:,} (new table)"
    if counts["new"] is None:
        return f"{table} (table removed)"
    change = counts["new"] - counts["old"]
    return f"{table} {counts['new']:,} ({f'{change:+,}' if change else 'no change'})"


def _clinvar(con: sqlite3.Connection, tsv: Path) -> dict:
    """Variants added, removed and reclassified; a change within one group is not a reclassification."""
    added = con.execute(_ADDED).fetchone()[0]
    removed = con.execute(_REMOVED).fetchone()[0]
    changed = con.execute(_CHANGED)
    directions: Counter = Counter()
    genes: Counter = Counter()
    with open(tsv, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(LIST_COLUMNS)
        for gene, contig, pos, ref, alt, variation_id, old_class, new_class, old_review, new_review in changed:
            before, after = group_of(old_class), group_of(new_class)
            if before == after:
                continue
            directions[before, after] += 1
            if gene:
                genes[gene] += 1
            writer.writerow(
                [gene or "", f"{contig}:{pos} {ref}>{alt}", _readable(old_class), _readable(new_class), _readable(old_review), _readable(new_review), _clinvar_link(variation_id)]
            )
    order = sorted(directions.items(), key=lambda pair: (-pair[1], GROUPS.index(pair[0][0]), GROUPS.index(pair[0][1])))
    return {
        "added": added,
        "removed": removed,
        "reclassified": sum(directions.values()),
        "directions": [{"from": before, "to": after, "count": count} for (before, after), count in order],
        "genes": [{"gene": gene, "count": count} for gene, count in sorted(genes.items(), key=lambda pair: (-pair[1], pair[0]))[:TOP_GENES]],
        "list": tsv.name,
    }


def _transcripts(con: sqlite3.Connection) -> dict:
    """Transcripts by accession without its version, so a new version is a change, not one added and one removed."""

    def versions(side: str) -> dict:
        return dict(con.execute(_VERSIONS[side]).fetchall())

    def mane_select(side: str) -> dict:
        chosen: dict = {}
        for gene, accession in con.execute(_MANE_SELECT[side]):
            chosen.setdefault(gene or "", set()).add(accession)
        return chosen

    old, new = versions("old"), versions("new")
    old_mane, new_mane = mane_select("old"), mane_select("new")
    return {
        "added": len(new.keys() - old.keys()),
        "removed": len(old.keys() - new.keys()),
        "new_versions": sum(1 for base in new.keys() & old.keys() if new[base] != old[base]),
        "mane_genes": sorted(gene for gene in old_mane.keys() | new_mane.keys() if gene and old_mane.get(gene) != new_mane.get(gene)),
    }


def _readable(value: str | None) -> str:
    return str(value or "").replace("_", " ").replace(" ,", ",")


def _clinvar_link(variation_id) -> str:
    links = build_links({"clinvar_id": variation_id})
    return next((link["url"] for link in links if link["name"] == "ClinVar"), None) or ""
