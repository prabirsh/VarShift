#!/usr/bin/env python3
"""Make a weekly delta: the changes from one release of a ClinVar database to the next.

    python tools/build_delta.py OLD.sqlite NEW.sqlite OUT.sqlite.gz name=clinvar.hg19

Maintainers only: the weekly workflow runs it on last week's database and this week's. Both are only
read. The delta is tried on a copy of the old one before it is written, and must give exactly what
the new one holds. What pack-BUILD.json lists of it is printed as JSON, and the rest goes to stderr.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

from build_pack import compress  # noqa: E402

from varshift.errors import SetupError, VarShiftError  # noqa: E402
from varshift.pipeline.delta import DELTA_TABLES, apply_deltas, layout  # noqa: E402
from varshift.pipeline.fingerprint import fingerprint  # noqa: E402
from varshift.pipeline.manager import BUILDS  # noqa: E402
from varshift.progress import size_text  # noqa: E402
from varshift.store import SCHEMA_VERSION, readonly_uri  # noqa: E402

USAGE = "python tools/build_delta.py OLD.sqlite NEW.sqlite OUT.sqlite.gz name=clinvar.hg19"


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _check(old_db: Path, new_db: Path, out: Path, name: str) -> None:
    if name not in [f"clinvar.{build}" for build in BUILDS]:
        raise SetupError(f"name={name}: only ClinVar has deltas, as {' or '.join(f'clinvar.{build}' for build in BUILDS)}")
    if not out.name.endswith(".sqlite.gz"):
        raise SetupError(f"{out.name}: a delta's name ends in .sqlite.gz")
    if out.exists():
        raise SetupError(f"{out} is there already; choose another name")
    for db in (old_db, new_db):
        if not db.is_file():
            raise SetupError(f"{db} isn't there")
        with closing(sqlite3.connect(readonly_uri(db), uri=True)) as con:
            for table, shape in DELTA_TABLES.items():
                found = dict(con.execute("SELECT name, type FROM pragma_table_info(?)", (table,)))
                if found != shape["columns"]:
                    raise SetupError(f"{db} isn't a ClinVar database of this version: its table {table} differs")


def _fill_keyed(con: sqlite3.Connection, table: str, shape: dict) -> None:
    """The rows whose key is new or whose other columns changed, and the keys that are gone."""
    key, others = shape["key"], [column for column in shape["columns"] if column not in shape["key"]]
    same = " AND ".join(f"o.{column} = n.{column}" for column in key)
    differs = " OR ".join(f"o.{column} IS NOT n.{column}" for column in others)
    in_order = ", ".join(f"n.{column}" for column in key)
    con.execute(
        f"INSERT INTO main.{table}_add SELECT n.* FROM new.{table} n LEFT JOIN old.{table} o ON {same} "
        f"WHERE o.{key[0]} IS NULL OR {differs} ORDER BY {in_order}"
    )
    con.execute(
        f"INSERT INTO main.{table}_del SELECT {', '.join(key)} FROM old.{table} o "
        f"WHERE NOT EXISTS (SELECT 1 FROM new.{table} n WHERE {same}) ORDER BY {', '.join(key)}"
    )


def _fill_grouped(con: sqlite3.Connection, table: str, shape: dict) -> None:
    """The groups whose rows changed, and all the rows they have now. Rows are counted, as one may be there twice."""
    columns, group = ", ".join(shape["columns"]), shape["group"]
    old, new = (f"SELECT {columns}, count(*) FROM {db}.{table} GROUP BY {columns}" for db in ("old", "new"))
    con.execute(
        f"INSERT INTO main.{table}_groups SELECT DISTINCT {group} "
        f"FROM (SELECT * FROM ({new} EXCEPT {old}) UNION ALL SELECT * FROM ({old} EXCEPT {new})) ORDER BY {group}"
    )
    con.execute(
        f"INSERT INTO main.{table}_add SELECT {columns} FROM new.{table} "
        f"WHERE {group} IN (SELECT {group} FROM main.{table}_groups) ORDER BY {columns}"
    )


def _compare(old_db: Path, new_db: Path, target: Path, details: dict[str, str]) -> dict[str, int]:
    """Write the delta file, and return how many rows each of its tables has."""
    with closing(sqlite3.connect(target.resolve().as_uri(), uri=True, isolation_level=None)) as con:
        # Counting the names sorts them on disk, by default on the system disk. Stay beside the output.
        folder = str(target.resolve().parent).replace("'", "''")
        con.execute(f"PRAGMA temp_store_directory='{folder}'")
        for setting in ("journal_mode=OFF", "synchronous=OFF", "temp_store=FILE", "cache_size=-256000"):
            con.execute("PRAGMA " + setting)
        for statement in layout().values():
            con.execute(statement)
        con.execute("ATTACH DATABASE ? AS old", (readonly_uri(old_db),))
        con.execute("ATTACH DATABASE ? AS new", (readonly_uri(new_db),))
        con.execute("BEGIN")
        con.executemany("INSERT INTO main.delta_meta VALUES(?, ?)", details.items())
        for table, shape in DELTA_TABLES.items():
            (_fill_keyed if "key" in shape else _fill_grouped)(con, table, shape)
        con.execute("COMMIT")
        return {table: con.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0] for table in layout()}


def build_delta(old_db: Path, new_db: Path, out: Path, name: str) -> dict:
    """Write the delta from old_db to new_db, gzipped, to `out`. Returns what pack-BUILD.json lists of it."""
    old_db, new_db, out = Path(old_db), Path(new_db), Path(out)
    _check(old_db, new_db, out, name)
    begins, ends = fingerprint(old_db), fingerprint(new_db)
    if begins == ends:
        raise SetupError(f"{old_db} and {new_db} hold the same, so there is nothing to make a delta of")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Beside the output, so that finishing is one rename. Removed whatever stops the run.
    work = Path(tempfile.mkdtemp(prefix="delta-unfinished-", dir=out.parent))
    try:
        made = work / out.name.removesuffix(".gz")
        rows = _compare(old_db, new_db, made, {"name": name, "data_schema": str(SCHEMA_VERSION), "from": begins, "to": ends})
        apply_deltas(old_db, [made], work / "tried.sqlite", ends)
        packed = work / out.name
        facts = {"asset": out.name, **compress(made, packed), "from": begins, "to": ends}
        packed.rename(out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _say(
        f"{name}: {rows['clinvar_add']:,} variants new or changed, {rows['clinvar_del']:,} removed; "
        f"names changed for {rows['clinvar_names_groups']:,}; {size_text(facts['size_gz'])} to download"
    )
    return facts


def main(argv: list[str] | None = None) -> int:
    paths, name = [], ""
    for word in sys.argv[1:] if argv is None else argv:
        if word.startswith("name="):
            name = word.removeprefix("name=")
        else:
            paths.append(Path(word))
    if len(paths) != 3 or not name:
        print(f"Usage: {USAGE}", file=sys.stderr)
        return 2
    try:
        facts = build_delta(*paths, name)
    except (VarShiftError, OSError, sqlite3.Error) as exc:
        print(f"No delta was made: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(facts, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
