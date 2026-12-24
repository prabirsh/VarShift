"""Read-only access to the local data folder.

Every database is opened read-only with parameterised queries. No statement here is built from
user text, and SQLite's extension loading and schema triggers stay off.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from functools import lru_cache
from pathlib import Path

from .bigwig import BigWig
from .errors import DataError, InputError
from .genome import FastaFile, Genome
from .transcripts import Transcript

MANIFEST = "manifest.json"
DB_DIR = "db"
GENOME_DIR = "genome"
SCORE_DIR = "scores"
DOWNLOAD_DIR = "downloads"
SCHEMA_VERSION = 1

# Answers kept in memory for the life of a DataStore. A store's view of the data is fixed when it opens:
# the manifest is read once, files open read-only and immutable, and a database found missing stays
# missing. So none of these can go stale. Each can be turned off, and tests/test_speed.py checks that
# the answers are the same either way. The one exception is a quick-start genome, which gives way to the
# whole one when that arrives: whole_genome_arrived forgets what it must.
CACHE_TRANSCRIPT_BINS = True  # the transcripts in each location bin, shared by neighbouring records
CACHE_GENE_ROWS = True  # gene and protein rows, shared by records in the same gene
CACHE_GENOME_CHECK = True  # whether a build's genome is installed, asked for every record
_BINS_KEPT = 256
_BINS_PER_QUERY = 16  # a longer span reads its bins in one query and keeps none of them
_NEIGHBOURS_BEFORE_KEEPING = 4  # lookups in a row in one 128 kb bin before its whole bins are read
_GENE_ROWS_KEPT = 4096
_ABSENT = object()
# With a quick-start genome open, a position outside it is a reason to look whether the whole one has
# arrived, but not more often than this many seconds: a VCF can hold a million such positions.
LOOK_AGAIN = 2.0


_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def named_file(data_dir: Path, folder: str, fixed: str, entry: dict | None) -> Path:
    """The data file in use: the one its manifest entry names, else the fixed name older folders use.

    A rebuilt file arrives under a new name, so a run that already has the old file open keeps it.
    """
    named = (entry or {}).get("file")
    if named is None:
        return Path(data_dir) / folder / fixed
    if not isinstance(named, str) or not _FILE_NAME.fullmatch(named) or Path(named).suffix != Path(fixed).suffix:
        raise DataError(f"the manifest in {data_dir} names {named!r} as a file in {folder}, which isn't a data file name; run: varshift setup rebuild")
    return Path(data_dir) / folder / named


def read_manifest(path: Path) -> dict:
    """The manifest, checked for the shape every reader relies on.

    VarShift writes it whole, so damage means a full disk, a copy cut short or a hand edit. Each
    reader would otherwise fail on it in its own way; this says once, plainly, what to do.
    """
    path = Path(path)
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        problem = _manifest_problem(manifest)
    except UnicodeDecodeError:
        problem = "it isn't text"
    except json.JSONDecodeError as exc:
        problem = f"it isn't valid JSON at line {exc.lineno}, column {exc.colno}"
    if problem:
        raise DataError(
            f"{path} is damaged ({problem}), so VarShift can't tell what is installed. To rebuild it, rename it to "
            f"{MANIFEST_DAMAGED} and run: varshift setup data={path.parent}"
        )
    return manifest


MANIFEST_DAMAGED = "manifest.damaged.json"


def _manifest_problem(manifest) -> str | None:
    if not isinstance(manifest, dict):
        return "it isn't a table of entries"
    files = manifest.get("files", {})
    if not isinstance(files, dict):
        return "files isn't a table"
    for name, entry in files.items():
        if not isinstance(entry, dict):
            return f"the entry for {name} is empty"
        for key, kind in (("history", list), ("files", dict), ("sources", dict), ("source", dict)):
            if entry.get(key) is not None and not isinstance(entry[key], kind):
                return f"{key} of {name} is the wrong kind"
        if not all(isinstance(old, dict) for old in entry.get("history") or []):
            return f"history of {name} holds something that isn't an entry"
        if not all(isinstance(record, dict) for record in (entry.get("files") or {}).values()):
            return f"the file list of {name} holds something that isn't a file record"
    for key in ("prepared", "rolled_back", "pack_pending"):
        table = manifest.get(key, {})
        if not isinstance(table, dict) or not all(isinstance(value, dict) for value in table.values()):
            return f"{key} isn't a table of entries"
    updates = manifest.get("updates", [])
    if not isinstance(updates, list) or not all(_is_run(run) for run in updates):
        return "updates isn't a list of runs, each with a stamp and the databases it changed"
    builds = manifest.get("builds", [])
    if not isinstance(builds, list) or not all(isinstance(build, str) for build in builds):
        return "builds isn't a list of build names"
    return None


def _is_run(run) -> bool:
    """An update as rollback reads it: its stamp, and a list of the databases it changed."""
    return (
        isinstance(run, dict)
        and isinstance(run.get("stamp"), str)
        and isinstance(run.get("artifacts"), list)
        and all(isinstance(name, str) for name in run["artifacts"])
    )


def db_path(data_dir: Path, name: str, entry: dict | None = None) -> Path:
    return named_file(data_dir, DB_DIR, f"{name}.sqlite", entry)


def ucsc_bin(start: int, end: int) -> int:
    """Smallest UCSC bin holding a 0-based half-open range (Kent et al., 2002)."""
    start_bin, end_bin = start >> 17, max(end - 1, start) >> 17
    bin_offsets = (512 + 64 + 8 + 1, 64 + 8 + 1, 8 + 1, 1, 0)
    for offset in bin_offsets:
        if start_bin == end_bin:
            return offset + start_bin
        start_bin >>= 3
        end_bin >>= 3
    raise ValueError(f"range {start}-{end} is too large to bin")


def bins_for_range(start: int, end: int) -> list[int]:
    bins = []
    start_bin, end_bin = start >> 17, max(end - 1, start) >> 17
    for offset in (512 + 64 + 8 + 1, 64 + 8 + 1, 8 + 1, 1, 0):
        bins.extend(range(offset + start_bin, offset + end_bin + 1))
        start_bin >>= 3
        end_bin >>= 3
    return bins


def readonly_uri(path: Path) -> str:
    """How a database is opened, or attached, read-only: nothing writes to an installed file."""
    return f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1"


def open_readonly(path: Path) -> sqlite3.Connection:
    uri = readonly_uri(path)
    con = None
    try:
        con = sqlite3.connect(uri, uri=True)
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA cache_size=-16000")
        con.execute("PRAGMA mmap_size=268435456")
    except sqlite3.Error as exc:
        if con is not None:
            con.close()
        raise DataError(f"cannot open {path}: {exc}") from exc
    con.row_factory = sqlite3.Row
    return con


def encode_exons(exons) -> str:
    return ",".join(f"{start}-{end}" for start, end in exons)


def decode_exons(text: str) -> tuple[tuple[int, int], ...]:
    pairs = []
    for item in text.split(","):
        start, end = item.split("-")
        pairs.append((int(start), int(end)))
    return tuple(pairs)


def encode_blocks(blocks) -> str:
    return ",".join(f"{start}-{end}-{index}" for start, end, index in blocks)


def decode_blocks(text: str) -> tuple[tuple[int, int, int], ...]:
    return tuple(tuple(int(number) for number in item.split("-")) for item in text.split(",")) if text else ()


_IN_CHUNK = 500  # names per IN (...) query, well inside SQLite's limit on parameters


def _symbol_map(symbols, aliases) -> dict[str, str]:
    """Upper-case names to approved symbols, with gene_symbol's rules.

    aliases holds (alias, kind, approved symbol). An approved symbol wins, then a previous symbol, then
    an alias, and a name shared by several genes is left out.
    """
    named: dict[str, dict[str, set[str]]] = {"alias": {}, "previous": {}}
    for alias, kind, symbol in aliases:
        named["previous" if kind == "previous" else "alias"].setdefault(alias, set()).add(symbol)
    found: dict[str, str] = {}
    for kind in ("alias", "previous"):
        for alias, owners in named[kind].items():
            if len(owners) == 1:
                found[alias] = next(iter(owners))
            elif kind == "previous":
                found.pop(alias, None)
    found.update((symbol.upper(), symbol) for symbol in symbols)
    return found


def _like_prefix(prefix: str) -> str:
    """A LIKE pattern for names starting with prefix, where _ and % in the prefix are ordinary letters."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class DataStore:
    def __init__(self, data_dir: Path, overrides: dict[str, Path] | None = None):
        """overrides maps a database name to a file used in its place, for testing a new build."""
        self._overrides = overrides or {}
        self.data_dir = Path(data_dir).expanduser()
        path = self.data_dir / MANIFEST
        if not path.is_file():
            raise DataError(
                f"no VarShift data in {self.data_dir}; to set it up: varshift setup data={self.data_dir}. "
                "To try VarShift first, with no download: varshift demo"
            )
        self.manifest = read_manifest(path)
        if self.manifest.get("schema") != SCHEMA_VERSION:
            raise DataError(
                f"data in {self.data_dir} uses layout {self.manifest.get('schema')}, "
                f"but this version expects {SCHEMA_VERSION}; run: varshift setup"
            )
        self._connections: dict[str, sqlite3.Connection | None] = {}
        self._genomes: dict[str, Genome] = {}
        self._rcrs: FastaFile | None = None
        self._score_files: dict[str, BigWig] = {}
        self.sql_log: list | None = None
        self._transcript_cache: dict[tuple[str, str, str, int], Transcript] = {}
        self._bins: dict[tuple[str, str, int], tuple] = {}
        self._last_leaf: tuple[str, str, int] | None = None
        self._leaf_run = 0
        self._gene_rows: dict[tuple, object] = {}
        self._genome_checked: dict[str, bool] = {}
        self._looked = float("-inf")  # when whole_genome_arrived last read the manifest
        self.gene_symbol = lru_cache(maxsize=4096)(self._gene_symbol)
        self._approved: dict[str, str] | None = None

    # plumbing
    @property
    def builds(self) -> list[str]:
        return list(self.manifest.get("builds", []))

    def versions(self) -> dict[str, str]:
        out = {}
        for name, entry in self.manifest.get("files", {}).items():
            source = entry.get("source") or {}
            out[name] = source.get("version") or entry.get("built_at", "")[:10]
        return out

    def _db(self, name: str) -> sqlite3.Connection | None:
        if name not in self._connections:
            path = self._overrides.get(name) or db_path(self.data_dir, name, self.manifest.get("files", {}).get(name))
            self._connections[name] = open_readonly(path) if Path(path).is_file() else None
            if self.sql_log is not None and self._connections[name] is not None:
                # Used by "varshift explain" to show which query ran against which file.
                self._connections[name].set_trace_callback(lambda statement, db=name: self.sql_log.append((db, statement)))
        return self._connections[name]

    def has(self, name: str) -> bool:
        return self._db(name) is not None

    def has_genome(self, build: str) -> bool:
        if build in self._genomes:
            return True
        if CACHE_GENOME_CHECK and build in self._genome_checked:
            return self._genome_checked[build]
        # Every record asks, when lifting to the other build. On Windows each look at the disk costs 0.1 ms.
        found = self._genome_checked[build] = self._genome_file(build)[0].is_file()
        return found

    def _genome_file(self, build: str) -> tuple[Path, bool]:
        """The build's FASTA file, and whether it is a quick-start slice of the genome."""
        while True:
            entry = self.manifest.get("files", {}).get(f"genome.{build}")
            path, sliced = named_file(self.data_dir, GENOME_DIR, f"{build}.fa", entry), bool((entry or {}).get("slice"))
            # A slice is deleted once the whole genome has replaced it, which can be before this store first opens it.
            if not sliced or path.is_file() or not self.whole_genome_arrived(now=True):
                return path, sliced

    def whole_genome_arrived(self, now: bool = False) -> bool:
        """Change over to any whole genome that has replaced a quick-start one since this store opened.

        Returns whether there was one; the genomes then open again when next used. Answers given so
        far stand, as the slice's bases are the whole genome's. Unless `now`, it looks at most once
        every LOOK_AGAIN seconds.
        """
        files = self.manifest.get("files", {})
        waiting = [name for name, entry in files.items() if entry.get("slice")]
        if not waiting or (not now and time.monotonic() - self._looked < LOOK_AGAIN):
            return False
        self._looked = time.monotonic()
        try:
            latest = read_manifest(self.data_dir / MANIFEST)
        except (OSError, DataError):
            return False
        arrived = {name: entry for name in waiting if (entry := latest.get("files", {}).get(name)) and not entry.get("slice")}
        if not arrived:
            return False
        self.manifest = {**self.manifest, "files": {**files, **arrived}, "pack_pending": latest.get("pack_pending", {})}
        self._close_genomes()
        return True

    def genome(self, build: str) -> Genome:
        genome = self._genomes.get(build)
        if genome is None:
            fasta, sliced = self._genome_file(build)
            if not fasta.is_file():
                raise DataError(f"the {build} reference is not installed; run: varshift setup build={build}")
            rcrs = None
            if build == "hg19":
                hg38, hg38_sliced = self._genome_file("hg38")
                if hg38.is_file():
                    rcrs = self._rcrs or FastaFile(hg38, hg38_sliced)
                    self._rcrs = rcrs
            genome = Genome(build, fasta, rcrs, slice=sliced)
            self._genomes[build] = genome
        return genome

    def _close_genomes(self) -> None:
        for genome in self._genomes.values():
            genome.close()
        self._genomes.clear()
        if self._rcrs is not None:
            self._rcrs.close()
            self._rcrs = None
        self._genome_checked.clear()

    def close(self) -> None:
        for connection in self._connections.values():
            if connection is not None:
                connection.close()
        self._connections.clear()
        self._close_genomes()
        for reader in self._score_files.values():
            reader.close()
        self._score_files.clear()
        self._bins.clear()
        self._last_leaf, self._leaf_run = None, 0
        self._gene_rows.clear()
        self._transcript_cache.clear()

    # transcripts
    def _make_transcript(self, build: str, row: sqlite3.Row) -> Transcript:
        # A few RefSeq transcripts are placed twice on one chromosome, so the locus is part of the key.
        cache_key = (build, row["accession"], row["contig"], row["tx_low"])
        cached = self._transcript_cache.get(cache_key)
        if cached is not None:
            return cached
        tx = Transcript(
            accession=row["accession"],
            gene=row["gene"],
            contig=row["contig"],
            strand=row["strand"],
            exons=decode_exons(row["exons"]),
            cds_start=row["cds_start"],
            cds_end=row["cds_end"],
            biotype=row["biotype"],
            protein=row["protein"] or "",
            source=row["source"],
            gene_id=row["gene_id"] or "",
            hgnc_id=row["hgnc_id"] or "",
            mane=row["mane"] or "",
            mane_accession=row["mane_accession"] or "",
            refseq_select=bool(row["refseq_select"]),
            genome_note=row["genome_note"] or "",
            translation_exception=bool(row["translation_exception"]),
            # A database built before this column existed still reads, with the old numbering.
            blocks=decode_blocks(row["alignment"]) if "alignment" in row.keys() else (),
        )
        if len(self._transcript_cache) > 4096:
            self._transcript_cache.clear()
        self._transcript_cache[cache_key] = tx
        return tx

    def _transcripts_db(self, build: str) -> sqlite3.Connection:
        db = self._db(f"transcripts.{build}")
        if db is None:
            raise DataError(f"transcripts for {build} are not installed; run: varshift setup build={build}")
        return db

    def transcripts_at(
        self, build: str, contig: str, start: int, end: int, flank: int = 0, source: str | None = "RefSeq"
    ) -> list[Transcript]:
        """Transcripts near a span. RefSeq first; GENCODE only where RefSeq has nothing here."""
        db = self._transcripts_db(build)
        low = max(start - flank, 0)
        high = max(end + flank, low + 1)
        bins = bins_for_range(low, high)
        rows = None
        if CACHE_TRANSCRIPT_BINS and len(bins) <= _BINS_PER_QUERY:
            # Whole bins are worth reading only where records are close together: a sparse list would read
            # about 100 rows a record to use 8, and a few of its records share a 128 kb bin often enough,
            # by chance or in one gene. So bins are kept only after a run of lookups in the same 128 kb bin.
            leaf = (build, contig, low >> 17)
            self._leaf_run = self._leaf_run + 1 if leaf == self._last_leaf else 0
            self._last_leaf = leaf
            if self._leaf_run >= _NEIGHBOURS_BEFORE_KEEPING or all((build, contig, number) in self._bins for number in bins):
                # In the order the query below gives: by bin, then as stored.
                rows = [row for number in sorted(bins) for tx_low, tx_high, row in self._bin(build, contig, number) if tx_low < high and tx_high > low]
        if rows is None:
            rows = []
            for chunk_start in range(0, len(bins), 400):
                chunk = bins[chunk_start : chunk_start + 400]
                marks = ",".join("?" * len(chunk))
                rows.extend(
                    db.execute(
                        f"SELECT * FROM transcripts WHERE contig=? AND bin IN ({marks}) AND tx_low<? AND tx_high>?",
                        [contig, *chunk, high, low],
                    ).fetchall()
                )
        if source is not None:
            preferred = [row for row in rows if row["source"] == source]
            rows = preferred or rows
        return [self._make_transcript(build, row) for row in rows]

    def _bin(self, build: str, contig: str, number: int) -> tuple:
        """Every transcript in one location bin, as (tx_low, tx_high, row). VCF records near each other share bins."""
        key = (build, contig, number)
        found = self._bins.get(key)
        if found is None:
            if len(self._bins) >= _BINS_KEPT:
                self._bins.clear()
            rows = self._transcripts_db(build).execute(
                "SELECT * FROM transcripts WHERE contig=? AND bin=? ORDER BY rowid", (contig, number)
            ).fetchall()
            found = self._bins[key] = tuple((row["tx_low"], row["tx_high"], row) for row in rows)
        return found

    def transcript_versions(self, build: str, accession: str) -> list[Transcript]:
        """Every placed version of an accession. A versioned accession matches that version first."""
        db = self._transcripts_db(build)
        base = accession.split(".")[0]
        rows = db.execute(
            "SELECT * FROM transcripts WHERE base=? ORDER BY version DESC, contig", (base,)
        ).fetchall()
        return [self._make_transcript(build, row) for row in rows]

    def transcripts_for_protein(self, build: str, protein: str) -> list[Transcript]:
        db = self._transcripts_db(build)
        base = protein.split(".")[0]
        rows = db.execute(
            "SELECT * FROM transcripts WHERE protein_base=? ORDER BY version DESC, contig", (base,)
        ).fetchall()
        return [self._make_transcript(build, row) for row in rows]

    def transcripts_for_gene(self, build: str, gene: str) -> list[Transcript]:
        db = self._transcripts_db(build)
        rows = db.execute("SELECT * FROM transcripts WHERE gene=?", (gene,)).fetchall()
        return sorted((self._make_transcript(build, row) for row in rows), key=Transcript.default_rank)

    # genes
    def _gene_symbol(self, text: str) -> str | None:
        """Resolve a symbol, alias or previous symbol to the approved symbol. None if unknown."""
        db = self._db("genes")
        if db is None:
            return None
        upper = text.upper()
        row = db.execute("SELECT symbol FROM genes WHERE upper(symbol)=?", (upper,)).fetchone()
        if row:
            return row["symbol"]
        rows = db.execute(
            "SELECT DISTINCT g.symbol, a.kind FROM aliases a JOIN genes g ON g.hgnc_id=a.hgnc_id WHERE a.alias=?",
            (upper,),
        ).fetchall()
        symbols = sorted({r["symbol"] for r in rows if r["kind"] == "previous"}) or sorted({r["symbol"] for r in rows})
        if not symbols:
            return None
        if len(symbols) > 1:
            raise InputError(f"{text} is an alias of several genes ({', '.join(symbols)}); use the approved symbol")
        return symbols[0]

    def approved_symbols(self) -> dict[str, str]:
        """Every approved symbol, in upper case, mapped to itself as HGNC writes it. Read once per store.

        For spelling suggestions two edits away, which are too many names to look up one by one.
        Aliases are left out: two edits from an alias is too weak a match to offer.
        """
        if self._approved is None:
            self._approved = {}
            db = self._db("genes")
            if db is not None:
                cursor = db.cursor()
                cursor.row_factory = None  # plain tuples: 45,000 rows, and someone is waiting
                self._approved = {symbol.upper(): symbol for (symbol,) in cursor.execute("SELECT symbol FROM genes")}
        return self._approved

    def gene_symbols_for(self, names) -> dict[str, str]:
        """These names, in upper case, mapped to approved symbols, with gene_symbol's rules.

        Symbols, previous symbols and aliases count, through the indexes: quick for a few hundred names.
        """
        db = self._db("genes")
        if db is None:
            return {}
        wanted = sorted({name.upper() for name in names})
        cursor = db.cursor()
        cursor.row_factory = None
        symbols: list[str] = []
        aliases: list[tuple[str, str, str]] = []
        for start in range(0, len(wanted), _IN_CHUNK):
            chunk = wanted[start : start + _IN_CHUNK]
            marks = ",".join("?" * len(chunk))
            symbols += [symbol for (symbol,) in cursor.execute(f"SELECT symbol FROM genes WHERE upper(symbol) IN ({marks})", chunk)]
            aliases += cursor.execute(
                f"SELECT a.alias, a.kind, g.symbol FROM aliases a JOIN genes g ON g.hgnc_id=a.hgnc_id WHERE a.alias IN ({marks})", chunk
            ).fetchall()
        return _symbol_map(symbols, aliases)

    def _kept(self, key: tuple, read):
        """A gene or protein answer, read once for the genes seen most recently. Lists are kept as tuples."""
        if not CACHE_GENE_ROWS:
            return read()
        found = self._gene_rows.get(key, _ABSENT)
        if found is _ABSENT:
            if len(self._gene_rows) >= _GENE_ROWS_KEPT:
                self._gene_rows.clear()
            found = self._gene_rows[key] = read()
        return found

    def gene_info(self, symbol: str) -> sqlite3.Row | None:
        db = self._db("genes")
        if db is None:
            return None
        return self._kept(("gene", symbol), lambda: db.execute("SELECT * FROM genes WHERE symbol=?", (symbol,)).fetchone())

    def gene_rows(self, table: str, symbol: str) -> list[sqlite3.Row]:
        if table not in ("clingen_validity", "clingen_dosage", "constraint_metrics", "gene_diseases"):
            raise ValueError(f"unknown gene table {table}")
        db = self._db("genes")
        if db is None:
            return []
        # A new list each time, so a caller can change it without changing what is kept.
        return list(self._kept((table, symbol), lambda: tuple(db.execute(f"SELECT * FROM {table} WHERE symbol=?", (symbol,)))))

    # ClinVar
    def clinvar_row(self, build: str, contig: str, pos: int, ref: str, alt: str) -> sqlite3.Row | None:
        db = self._db(f"clinvar.{build}")
        if db is None:
            return None
        return db.execute(
            "SELECT * FROM clinvar WHERE contig=? AND pos=? AND ref=? AND alt=?", (contig, pos, ref, alt)
        ).fetchone()

    def clinvar_by_rsid(self, build: str, rsid: str) -> list[sqlite3.Row]:
        db = self._db(f"clinvar.{build}")
        return db.execute("SELECT * FROM clinvar WHERE rsid=?", (rsid,)).fetchall() if db else []

    def clinvar_by_protein(self, build: str, gene: str, style: str) -> list[sqlite3.Row]:
        db = self._db(f"clinvar.{build}")
        if db is None:
            return []
        return db.execute(
            "SELECT c.* FROM clinvar_names n JOIN clinvar c ON c.variation_id=n.variation_id "
            "WHERE n.gene=? AND n.protein_style=? ORDER BY c.contig, c.pos, c.ref, c.alt",
            (gene, style),
        ).fetchall()

    def clinvar_names(self, build: str, variation_id: int) -> list[sqlite3.Row]:
        db = self._db(f"clinvar.{build}")
        if db is None:
            return []
        # Ordered by what they say: a delta leaves changed names in another place than a build does.
        return db.execute("SELECT * FROM clinvar_names WHERE variation_id=? ORDER BY transcript, hgvs_c, hgvs_p", (variation_id,)).fetchall()

    def clinvar_changes_at(self, build: str, gene: str, prefix: str) -> list[tuple[str, str | None]]:
        """ClinVar's protein changes in a gene that start with a prefix such as p.Val600: (name, classification).

        One row per ClinVar record. The caller checks that the residue number ends where the prefix does.
        """
        db = self._db(f"clinvar.{build}")
        if db is None:
            return []
        rows = db.execute(
            "SELECT DISTINCT n.variation_id, n.protein_style, c.classification FROM clinvar_names n "
            "JOIN clinvar c ON c.variation_id=n.variation_id WHERE n.gene=? AND n.protein_style LIKE ? ESCAPE '\\' "
            "ORDER BY n.variation_id, n.protein_style",
            (gene, _like_prefix(prefix)),
        ).fetchall()
        return [(row["protein_style"], row["classification"]) for row in rows]

    def genes_with_change(self, build: str, protein_style: str) -> list[tuple[str, int]]:
        """Genes whose ClinVar names include this protein change, with how many names. Reads the whole table."""
        db = self._db(f"clinvar.{build}")
        if db is None:
            return []
        rows = db.execute(
            "SELECT gene, count(*) AS names FROM clinvar_names WHERE protein_style=? GROUP BY gene ORDER BY names DESC",
            (protein_style,),
        ).fetchall()
        return [(row["gene"], row["names"]) for row in rows if row["gene"]]

    def clinvar_count(self, build: str, gene: str) -> int:
        """How many ClinVar names a gene has, from the index alone."""
        db = self._db(f"clinvar.{build}")
        return db.execute("SELECT count(*) FROM clinvar_names WHERE gene=?", (gene,)).fetchone()[0] if db else 0

    # other evidence
    def uniprot_for_gene(self, symbol: str) -> sqlite3.Row | None:
        db = self._db("proteins")
        if db is None:
            return None
        return self._kept(
            ("uniprot", symbol), lambda: db.execute("SELECT * FROM uniprot WHERE gene=? ORDER BY reviewed DESC LIMIT 1", (symbol,)).fetchone()
        )

    def uniprot_pfam(self, accession: str) -> list[sqlite3.Row]:
        db = self._db("proteins")
        if db is None:
            return []
        return list(self._kept(("pfam", accession), lambda: tuple(db.execute("SELECT * FROM uniprot_pfam WHERE accession=?", (accession,)))))

    def pfam_regions_at(self, accession: str, residue: int) -> list[sqlite3.Row]:
        db = self._db("proteins")
        if db is None:
            return []
        return db.execute(
            "SELECT pfam, name, start, end FROM pfam_regions WHERE accession=? AND start<=? AND end>=?",
            (accession, residue, residue),
        ).fetchall()

    def uniprot_features_at(self, accession: str, residue: int) -> list[sqlite3.Row]:
        db = self._db("proteins")
        if db is None:
            return []
        return db.execute(
            "SELECT * FROM uniprot_features WHERE accession=? AND start<=? AND end>=?",
            (accession, residue, residue),
        ).fetchall()

    def civic_variants(self, gene: str, name: str) -> list[sqlite3.Row]:
        db = self._db("civic")
        if db is None or not name:
            return []
        return db.execute("SELECT * FROM civic_variants WHERE gene=? AND upper(variant)=?", (gene, name.upper())).fetchall()

    def civic_variants_at(self, gene: str, prefix: str) -> list[tuple[str, int]]:
        """CIViC's variants in a gene whose names start with a prefix such as V600: (name, evidence items)."""
        db = self._db("civic")
        if db is None or not prefix:
            return []
        rows = db.execute(
            "SELECT variant, evidence_items FROM civic_variants WHERE gene=? AND upper(variant) LIKE ? ESCAPE '\\'",
            (gene, _like_prefix(prefix.upper())),
        ).fetchall()
        return [(row["variant"], row["evidence_items"] or 0) for row in rows]

    def civic_genes_with(self, name: str) -> list[tuple[str, int]]:
        """Genes with a CIViC variant of this name, such as V600E, with their evidence items."""
        db = self._db("civic")
        if db is None or not name:
            return []
        rows = db.execute(
            "SELECT gene, sum(evidence_items) AS items FROM civic_variants WHERE upper(variant)=? GROUP BY gene",
            (name.upper(),),
        ).fetchall()
        return [(row["gene"], row["items"] or 0) for row in rows if row["gene"]]

    # advanced databases

    def installed(self) -> list[str]:
        return list(self.manifest.get("files", {}))

    def advanced_variant(self, name: str, build: str, contig: str, pos: int, ref: str, alt: str) -> sqlite3.Row | None:
        db = self._db(f"{name}.{build}")
        if db is None:
            return None
        return db.execute("SELECT * FROM variants WHERE contig=? AND pos=? AND ref=? AND alt=?", (contig, pos, ref, alt)).fetchone()

    def dbsnp_by_rsid(self, build: str, rsid: str) -> list[sqlite3.Row]:
        db = self._db(f"dbsnp.{build}")
        return db.execute("SELECT * FROM variants WHERE rsid=?", (rsid,)).fetchall() if db else []

    def advanced_sv(self, build: str, contig: str, pos: int, limit: int = 5) -> list[sqlite3.Row]:
        db = self._db(f"gnomad_sv.{build}")
        if db is None:
            return []
        bins = bins_for_range(pos - 1, pos)
        marks = ",".join("?" * len(bins))
        return db.execute(
            f"SELECT * FROM intervals WHERE contig=? AND bin IN ({marks}) AND start<=? AND end>=? AND filter='PASS' ORDER BY af DESC",
            [contig, *bins, pos, pos],
        ).fetchmany(limit)

    def advanced_hotspots(self, gene: str, residue: int) -> list[sqlite3.Row]:
        """Every hotspot covering this residue, most tumours first. One residue can be in several."""
        db = self._db("hotspots")
        if db is None:
            return []
        return db.execute("SELECT * FROM hotspots WHERE gene=? AND start<=? AND end>=? ORDER BY tumor_count DESC", (gene, residue, residue)).fetchall()

    def advanced_clingen(self, variation_id: int) -> sqlite3.Row | None:
        db = self._db("clingen_variants")
        return db.execute("SELECT * FROM classifications WHERE variation_id=?", (variation_id,)).fetchone() if db else None

    def advanced_gene(self, name: str, table: str, symbol: str) -> list[sqlite3.Row]:
        if (name, table) not in (("decipher", "genes"), ("decipher", "ddg2p"), ("cosmic_census", "genes"), ("cosmic_fusions", "fusions"), ("omim", "genes")):
            raise ValueError(f"unknown advanced table {name}.{table}")
        db = self._db(name)
        return db.execute(f"SELECT * FROM {table} WHERE symbol=?", (symbol,)).fetchall() if db else []

    def phylop(self, build: str, contig: str, position: int) -> float | None:
        reader = self._score_files.get(build)
        if reader is None:
            name = f"phylop.{build}"
            path = named_file(self.data_dir, SCORE_DIR, f"{name}.bw", self.manifest.get("files", {}).get(name))
            if not path.is_file():
                return None
            reader = BigWig(path)
            self._score_files[build] = reader
        return reader.value(contig, position)

    def liftover_db(self, source: str, target: str) -> sqlite3.Connection | None:
        return self._db(f"liftover.{source}_{target}")
