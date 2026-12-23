"""Random access to reference FASTA files through a memory map.

Only the pages that are read come into memory, which is what lets a whole genome be used on a
machine with less RAM than the genome is long.

A FASTA record named like ``chr7:140400001-140630000`` is treated as a window of that contig. The
bundled demo data uses this, so it can hold real sequence at real coordinates without 3 GB of genome.

The quick-start genome, a slice, is made of windows too. There, a read that isn't covered stops with
OutsideSlice: with bases missing, the answer could differ from the whole genome's without anyone knowing.
"""

from __future__ import annotations

import mmap
import os
import re
from bisect import bisect_right
from pathlib import Path
from typing import NamedTuple

from .builds import HG19_RCRS, contig_length
from .errors import DataError, OutsideSlice

_WINDOW_RE = re.compile(r"^(.+):(\d+)-(\d+)$")


def _window(name: str) -> tuple[str, int]:
    """The contig a record belongs to, and where on it the record starts, counted from 0."""
    window = _WINDOW_RE.match(name)
    return (window[1], int(window[2]) - 1) if window else (name, 0)


class _Segment(NamedTuple):
    start: int  # 0-based position of the first base on the contig
    length: int
    offset: int  # byte offset of the first base in the file
    line_bases: int
    line_bytes: int


class FastaFile:
    """One FASTA file plus its .fai index."""

    def __init__(self, fasta: Path, slice: bool = False):
        self.path = Path(fasta)
        self.slice = slice  # a quick-start genome: windows cut from a whole one
        index = Path(str(fasta) + ".fai")
        if not self.path.is_file() or not index.is_file():
            raise DataError(f"reference {self.path} or its index is missing; run: varshift setup")
        self._lines: dict[str, list[str]] = {}
        self._segments: dict[str, list[_Segment]] = {}
        self._starts: dict[str, list[int]] = {}
        self._load_index(index)
        self._file = open(self.path, "rb")
        self._map = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)

    def _load_index(self, index: Path) -> None:
        """Sort the index's lines by contig, leaving their numbers for when a contig is first asked for.

        A slice has 170,000 lines, and reading the numbers in all of them takes longer than annotating a
        variant, which needs one chromosome's.
        """
        with open(index, encoding="ascii") as handle:
            for number, line in enumerate(handle, 1):
                if line.count("\t") < 4:
                    raise DataError(f"{index}: line {number} is not a valid .fai record")
                self._lines.setdefault(line.partition("\t")[0].partition(":")[0], []).append(line)

    def _on(self, contig: str) -> list[_Segment]:
        """A contig's segments, in order of their start. Empty when the file doesn't have it."""
        segments = self._segments.get(contig)
        if segments is None:
            # The lines are kept by what comes before a colon, so names such as HLA-A*01:01 share theirs.
            segments = []
            for line in self._lines.get(contig.partition(":")[0], ()):
                name, length, offset, line_bases, line_bytes = line.split("\t")[:5]
                name, start = _window(name)
                if name == contig:
                    segments.append(_Segment(start, int(length), int(offset), int(line_bases), int(line_bytes)))
            segments.sort()
            self._starts[contig] = [s.start for s in segments]
            self._segments[contig] = segments
        return segments

    def has(self, contig: str) -> bool:
        return bool(self._on(contig))

    def contigs(self) -> list[str]:
        names = (_window(line.partition("\t")[0])[0] for lines in self._lines.values() for line in lines)
        return list(dict.fromkeys(names))

    def windows(self, contig: str) -> list[tuple[int, int]]:
        """The stretches of a contig this file holds, in order. A whole contig is one."""
        return [(s.start, s.start + s.length) for s in self._on(contig)]

    def _holding(self, contig: str, position: int) -> _Segment | None:
        segments = self._on(contig)
        index = bisect_right(self._starts[contig], position) - 1
        if index < 0:
            return None
        segment = segments[index]
        return segment if position < segment.start + segment.length else None

    def first_missing(self, contig: str, start: int) -> int:
        """The first position from start on that this file doesn't hold."""
        segment = self._holding(contig, start)
        return segment.start + segment.length if segment else start

    def covers(self, contig: str, start: int, end: int) -> bool:
        segments = self._on(contig)
        if not segments or start < 0 or end < start:
            return False
        index = bisect_right(self._starts[contig], start) - 1
        if index < 0:
            return False
        segment = segments[index]
        return end <= segment.start + segment.length

    def fetch(self, contig: str, start: int, end: int) -> str:
        """Uppercase bases for the 0-based half-open range, clipped to the sequence ends."""
        segments = self._on(contig)
        if not segments:
            raise DataError(f"contig {contig} is not in {self.path.name}")
        index = bisect_right(self._starts[contig], max(start, 0)) - 1
        if index < 0:
            return ""
        segment = segments[index]
        begin = max(start - segment.start, 0)
        stop = min(end - segment.start, segment.length)
        if begin >= stop:
            return ""
        first = segment.offset + begin // segment.line_bases * segment.line_bytes + begin % segment.line_bases
        last = (
            segment.offset
            + (stop - 1) // segment.line_bases * segment.line_bytes
            + (stop - 1) % segment.line_bases
        )
        raw = self._map[first : last + 1]
        return raw.replace(b"\n", b"").replace(b"\r", b"").decode("ascii").upper()

    def fetch_behind(self, contig: str, start: int, end: int) -> str:
        """The bases that lead up to end, from start or from where the window holding them begins."""
        segment = self._holding(contig, end - 1)
        return self.fetch(contig, max(start, segment.start), end) if segment else ""

    def close(self) -> None:
        self._map.close()
        self._file.close()


NEEDS_HG38_FOR_RCRS = "the mitochondrial rCRS sequence (NC_012920.1) comes with the hg38 reference; to add it: varshift setup build=hg38"


def slice_name(build: str) -> str:
    """The file a build's quick-start genome is kept in, beside where the whole one goes."""
    return f"{build}.slice.fa"


class Genome:
    """Reference bases for one build, including the rCRS special case on hg19."""

    def __init__(self, build: str, fasta: Path, rcrs: FastaFile | None = None, owns_rcrs: bool = False, slice: bool = False):
        self.build = build
        self.slice = slice
        self._fasta = FastaFile(fasta, slice)
        self._rcrs = rcrs
        self._owns_rcrs = owns_rcrs

    @property
    def path(self) -> Path:
        return self._fasta.path

    def _file(self, contig: str) -> tuple[FastaFile | None, str]:
        return (self._rcrs, "chrM") if contig == HG19_RCRS else (self._fasta, contig)

    def has(self, contig: str) -> bool:
        if contig == "chrMT":
            return self._rcrs is not None and self._rcrs.has("chrM")
        return self._fasta.has(contig)

    def covers(self, contig: str, start: int, end: int) -> bool:
        if contig == "chrMT":
            return self._rcrs is not None and self._rcrs.covers("chrM", start, end)
        return self._fasta.covers(contig, start, end)

    def fetch(self, contig: str, start: int, end: int) -> str:
        """The bases asked for, clipped to the sequence ends. On a slice, all of them or OutsideSlice."""
        if contig == "chrMT":
            if self._rcrs is None:
                raise DataError(NEEDS_HG38_FOR_RCRS)
            self.need(contig, start, end)
            return self._rcrs.fetch("chrM", start, end)
        if self.slice:
            self.need(contig, start, end)
        return self._fasta.fetch(contig, start, end)

    def ahead(self, contig: str, start: int, end: int) -> str:
        """The bases from start on, as far as end or as far as they go.

        For reading ahead in blocks. A caller that runs out calls need for the next base before it stops.
        """
        file, name = self._file(contig)
        return file.fetch(name, start, end) if file else ""

    def behind(self, contig: str, start: int, end: int) -> str:
        """The bases that lead up to end, from start or from as far back as they go. See ahead."""
        file, name = self._file(contig)
        return file.fetch_behind(name, start, end) if file else ""

    def need(self, contig: str, start: int, end: int, repeat: bool = False) -> None:
        """On a slice, stop with OutsideSlice when it lacks any of these bases. Otherwise do nothing.

        Positions beyond a chromosome's ends don't count: the whole genome has no bases there either.
        repeat says that a repeat led here from the change itself, which can be hundreds of bases away.
        """
        file, name = self._file(contig)
        if file is None or not file.slice:
            return
        start, length = max(start, 0), contig_length(contig, self.build)
        if length is not None:
            end = min(end, length)
        if start < end and not file.covers(name, start, end):
            why = ", which the repeat around this change runs on to," if repeat else ""
            raise OutsideSlice(f"{contig}:{file.first_missing(name, start) + 1}{why}")

    def require(self, contig: str) -> None:
        """Say plainly when a contig's sequence comes from a build that isn't installed.

        On hg19, the rCRS (chrMT, NC_012920.1) is read from the hg38 file. Without it, a position there
        would otherwise be reported as not covered, which doesn't say what to do.
        """
        if contig == "chrMT" and not self.has(contig):
            raise DataError(NEEDS_HG38_FOR_RCRS)

    def close(self) -> None:
        self._fasta.close()
        if self._owns_rcrs and self._rcrs is not None:
            self._rcrs.close()


def open_build_genome(genome_dir: Path, build: str) -> Genome:
    """Open one build for a builder. On hg19 the hg38 file, if present, supplies the rCRS sequence.

    A quick-start hg38 does as well, as a slice has the whole of chrM.
    """
    rcrs = None
    if build == "hg19":
        for name, sliced in (("hg38.fa", False), (slice_name("hg38"), True)):
            if rcrs is None and (Path(genome_dir) / name).is_file():
                rcrs = FastaFile(Path(genome_dir) / name, sliced)
    return Genome(build, Path(genome_dir) / f"{build}.fa", rcrs, owns_rcrs=True)


def write_fai(fasta: Path) -> int:
    """Write the .fai index for a FASTA file and return the number of records.

    The file is scanned in binary with a small buffer, so memory stays flat however large it is.
    """
    index_path = Path(str(fasta) + ".fai")
    tmp_path = index_path.with_suffix(".fai.tmp")
    records = 0
    with open(fasta, "rb") as handle, open(tmp_path, "w", encoding="ascii", newline="\n") as out:
        name = None
        length = offset = line_bases = line_bytes = 0
        position = 0
        short_line_seen = False
        for line in handle:
            size = len(line)
            if line.startswith(b">"):
                if name is not None:
                    out.write(f"{name}\t{length}\t{offset}\t{line_bases}\t{line_bytes}\n")
                    records += 1
                name = line[1:].split(None, 1)[0].decode("ascii")
                length = line_bases = line_bytes = 0
                offset = position + size
                short_line_seen = False
            elif name is None:
                raise DataError(f"{fasta}: sequence found before the first header")
            else:
                bases = len(line.rstrip(b"\r\n"))
                if bases:
                    if short_line_seen:
                        raise DataError(f"{fasta}: uneven line length in {name}, cannot index")
                    if line_bases == 0:
                        line_bases, line_bytes = bases, size
                    elif bases > line_bases:
                        raise DataError(f"{fasta}: uneven line length in {name}, cannot index")
                    elif bases < line_bases:
                        short_line_seen = True
                    length += bases
            position += size
        if name is not None:
            out.write(f"{name}\t{length}\t{offset}\t{line_bases}\t{line_bytes}\n")
            records += 1
    os.replace(tmp_path, index_path)
    return records
