"""The content fingerprint of a database: a SHA-256 over what it holds, not over its file.

Two builds of the same release give the same fingerprint, though their files differ byte for byte
in page layout, free space, indexes or statistics. A weekly delta checks it before and after it is
applied, and a later proof of which data gave a result can build on it.

What goes in, in this order:

- the line `varshift fingerprint 1`, so a later way of taking it can't be mistaken for this one;
- for each table, by name, leaving out SQLite's own (`sqlite_stat1` and the rest): its name with its
  columns' names and declared types, then every row, then how many rows there were.

Rows are ordered by the table's primary key, then by every other column, so the order they were
written in doesn't matter. A table with no key is also ordered by every value's type, since rows
that compare equal may still differ in type, as 1 and 1.0 do.

Each row is written as `ascii()` writes a Python tuple, one row to a line: a value keeps its type,
so `1`, `'1'`, `1.0` and `None` differ, a float is written in the shortest form that reads back
exactly, and anything beyond ASCII is escaped by its code point, so every Python version and system
writes the same bytes. Indexes aren't read.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from ..store import readonly_uri

VERSION = "varshift fingerprint 1"
_BATCH = 5000


def fingerprint(db: Path, progress=None) -> str:
    """The fingerprint of the database at `db`, as "sha256:" and 64 hex digits.

    `progress`, a progress step, is told how many rows there are and how many are read. The file
    is opened read-only and is never changed.
    """
    con = sqlite3.connect(readonly_uri(db), uri=True)
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        tables = sorted(name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if not name.startswith("sqlite_"))
        if progress is not None:
            progress.advance(0, sum(con.execute(f"SELECT count(*) FROM {_quote(table)}").fetchone()[0] for table in tables))
        digest = hashlib.sha256(f"{VERSION}\n".encode("ascii"))
        for table in tables:
            _take_table(con, table, digest, progress)
        return f"sha256:{digest.hexdigest()}"
    finally:
        con.close()


def _take_table(con: sqlite3.Connection, table: str, digest, progress) -> None:
    columns = con.execute("SELECT name, type, pk FROM pragma_table_info(?)", (table,)).fetchall()
    names = [name for name, _, _ in columns]
    key = [name for name, _, pk in sorted(columns, key=lambda column: column[2]) if pk]
    digest.update(f"{ascii(('table', table, [(name, kind) for name, kind, _ in columns]))}\n".encode("ascii"))
    # SQLite reads a table in its key's order and skips terms after a key it knows is unique, so the
    # other columns cost nothing there. The types would make it sort every row again (40 s instead of
    # 29 for ClinVar hg19's main table), and only a table with no key needs them.
    order = [f"{_quote(name)} COLLATE BINARY" for name in key + [name for name in names if name not in key]]
    if not key:
        order += [f"typeof({_quote(name)})" for name in names]
    cursor = con.execute(f"SELECT {', '.join(map(_quote, names))} FROM {_quote(table)} ORDER BY {', '.join(order)}")
    rows = 0
    while batch := cursor.fetchmany(_BATCH):
        digest.update(("\n".join(map(ascii, batch)) + "\n").encode("ascii"))
        rows += len(batch)
        if progress is not None:
            progress.add(len(batch))
    digest.update(f"{ascii(('rows', rows))}\n".encode("ascii"))


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
