"""Weekly deltas: the changes that turn one release of ClinVar into the next.

Most records stay as they are from one release to the next, so an update needs a small download and
not the whole database. tools/build_delta.py makes a delta from two releases, and apply_deltas applies
one or more to a copy of the installed database.

A delta is a SQLite file, and only its rows are used. Its tables must be exactly the ones listed
here, every statement is put together from the names listed here, and the copy must end with the
content fingerprint the pack gives for the new release. Otherwise the copy is deleted, and the
caller fetches the whole file.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from .. import progress
from ..errors import DataError, SetupError
from ..store import SCHEMA_VERSION, open_readonly, readonly_uri
from .fetch import CHUNK, NoSpace, check_free_space
from .fingerprint import fingerprint

# The tables a delta covers, with the columns builders.build_clinvar gives them. A table with a key
# has its rows replaced one by one. One without has all the rows of a group replaced together.
DELTA_TABLES = {
    "clinvar": {
        "columns": {
            "contig": "TEXT",
            "pos": "INT",
            "ref": "TEXT",
            "alt": "TEXT",
            "variation_id": "INT",
            "rsid": "TEXT",
            "classification": "TEXT",
            "review_status": "TEXT",
            "condition": "TEXT",
            "gene": "TEXT",
            "molecular_consequence": "TEXT",
            "origin": "TEXT",
            "hgvs_g": "TEXT",
            "af_exac": "REAL",
            "af_esp": "REAL",
            "af_tgp": "REAL",
            "oncogenicity": "TEXT",
            "somatic_impact": "TEXT",
        },
        "key": ("contig", "pos", "ref", "alt"),
    },
    "clinvar_names": {
        "columns": {
            "variation_id": "INT",
            "transcript": "TEXT",
            "gene": "TEXT",
            "hgvs_c": "TEXT",
            "hgvs_p": "TEXT",
            "protein_style": "TEXT",
        },
        "group": "variation_id",
    },
}
DETAILS = {"name", "data_schema", "from", "to"}
SPARE = 64 * 1024**2


class DeltaMismatch(SetupError):
    """A delta that can't be used here, or that doesn't lead to the release it should."""


def layout() -> dict[str, str]:
    """The tables of a delta file, each with the exact statement that makes it.

    - delta_meta: the database's name, its data layout, and the fingerprints it starts from and ends at;
    - TABLE_add: the rows that are new or changed, whole;
    - TABLE_del: the keys of the rows removed, for a table with a key;
    - TABLE_groups: the groups to replace with what TABLE_add has of them, for a table without one.
    """
    made = {"delta_meta": "CREATE TABLE delta_meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID"}
    for table, shape in DELTA_TABLES.items():
        columns = shape["columns"]
        parts = {f"{table}_add": columns}
        if "key" in shape:
            parts[f"{table}_del"] = {name: columns[name] for name in shape["key"]}
        else:
            parts[f"{table}_groups"] = {shape["group"]: columns[shape["group"]]}
        for part, held in parts.items():
            made[part] = f"CREATE TABLE {part}({', '.join(f'{name} {kind}' for name, kind in held.items())})"
    return made


def apply_deltas(current: Path, deltas: list[Path], out: Path, expected: str) -> None:
    """Write to `out` what the database at `current` becomes once every delta is applied, in order.

    `expected` is the fingerprint the result must have. `current` is only read. Whatever goes wrong,
    `out` isn't left behind. Raises DeltaMismatch when the whole file is needed instead, and NoSpace
    when there is no room for the copy.
    """
    if out.resolve() == current.resolve():
        raise ValueError(f"{out} is the database in use, which is never written to")
    name = _check_chain(deltas, expected)
    out.unlink(missing_ok=True)  # a copy that a stopped run left would count against the room there is
    size = sum(path.stat().st_size for path in (current, *deltas))
    check_free_space(out.parent, size, f"an updated copy of {name}", margin=max(size // 10, SPARE))
    try:
        _copy(current, out)
        with progress.current().step(f"applying changes to {name}", len(deltas), unit="input") as step:
            for path in deltas:
                _apply(out, path)
                step.add(1)
        with progress.current().step(f"checking the content of {name}", None, unit="input") as step:
            found = fingerprint(out, step)
        if found != expected:
            raise DeltaMismatch(f"the changes to {name} don't give the release they should from the copy installed here")
    except BaseException as exc:
        out.unlink(missing_ok=True)
        if isinstance(exc, sqlite3.Error):
            if "disk is full" in str(exc):
                raise NoSpace(f"the disk filled up while {name} was being updated") from exc
            raise DeltaMismatch(f"the changes to {name} could not be applied: {exc}") from exc
        raise


def _check_chain(deltas: list[Path], expected: str) -> str:
    """Check that these are deltas this VarShift can apply, each starting where the last one ended. Returns the database's name."""
    if not deltas:
        raise DeltaMismatch("there are no changes to apply")
    reached = None
    for path in deltas:
        details = _details(path)
        if details["data_schema"] != str(SCHEMA_VERSION):
            raise DeltaMismatch(f"{path.name} is for data layout {details['data_schema']}, and this VarShift uses layout {SCHEMA_VERSION}")
        if reached not in (None, details["from"]):
            raise DeltaMismatch(f"{path.name} doesn't follow on from the changes before it")
        reached = details["to"]
    if reached != expected:
        raise DeltaMismatch(f"{deltas[-1].name} doesn't lead to the release wanted")
    return details["name"]


def _details(path: Path) -> dict[str, str]:
    """What a delta says of itself, once its tables are known to be the ones listed here and no others."""
    try:
        with closing(open_readonly(path)) as con:
            # The text of each statement is compared too, so a column, a type, a view or a trigger can't differ.
            if {name: sql for name, sql in con.execute("SELECT name, sql FROM sqlite_master")} != layout():
                raise DeltaMismatch(f"{path.name} isn't laid out as this VarShift expects")
            details = dict(map(tuple, con.execute("SELECT key, value FROM delta_meta")))
    except (sqlite3.Error, DataError) as exc:
        raise DeltaMismatch(f"{path.name} can't be read: {exc}") from exc
    if set(details) != DETAILS:
        raise DeltaMismatch(f"{path.name} doesn't say what it is for")
    return details


def _copy(source: Path, target: Path) -> None:
    with progress.current().step(f"copying {source.name}", source.stat().st_size, unit="input") as step, open(source, "rb") as reading, open(target, "wb") as out:
        while block := reading.read(CHUNK):
            out.write(block)
            step.add(len(block))


def _apply(copy: Path, path: Path) -> None:
    """Apply one delta to the copy, in one transaction. A copy this fails on is deleted, so it needs no journal."""
    with closing(sqlite3.connect(f"{copy.resolve().as_uri()}?mode=rw", uri=True, isolation_level=None)) as con:
        for setting in ("trusted_schema=OFF", "journal_mode=OFF", "synchronous=OFF", "temp_store=MEMORY", "cache_size=-64000"):
            con.execute("PRAGMA " + setting)
        con.execute("ATTACH DATABASE ? AS delta", (readonly_uri(path),))
        con.execute("BEGIN")
        for table, shape in DELTA_TABLES.items():
            columns = ", ".join(shape["columns"])
            if "key" in shape:
                key = ", ".join(shape["key"])
                con.execute(f"DELETE FROM main.{table} WHERE ({key}) IN (SELECT {key} FROM delta.{table}_del)")
                con.execute(f"INSERT OR REPLACE INTO main.{table}({columns}) SELECT {columns} FROM delta.{table}_add")
            else:
                group = shape["group"]
                con.execute(f"DELETE FROM main.{table} WHERE {group} IN (SELECT {group} FROM delta.{table}_groups)")
                con.execute(f"INSERT INTO main.{table}({columns}) SELECT {columns} FROM delta.{table}_add")
        con.execute("COMMIT")
