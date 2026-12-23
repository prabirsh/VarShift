"""The quick-start genome: the parts of a genome that annotation is most often asked about.

A slice is a FASTA file whose records are windows of a chromosome, named like chr7:140400001-140630000,
which the genome reader already knows from the demo data. It covers every exon and every ClinVar
position, each with a flank, so VarShift can answer before the whole genome has arrived.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterable
from pathlib import Path

from ..builds import HG19_RCRS
from ..errors import DataError
from ..genome import FastaFile, write_fai
from ..store import decode_exons, open_readonly

EXON_FLANK = 200
CLINVAR_FLANK = 100
MERGE_GAP = 1000  # windows closer than this become one: many small windows cost more than the bases between
_LINE = 60
# Kept whole. It is 16,569 bases, and hg19 reads the rCRS (chrMT) from the hg38 file.
_WHOLE = "chrM"


def _merged(regions: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Regions in order of their start, with those that overlap or are closer than MERGE_GAP joined."""
    out: list[tuple[int, int]] = []
    for start, end in regions:
        if out and start - out[-1][1] < MERGE_GAP:
            if end > out[-1][1]:
                out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out


def slice_regions(transcripts_db: Path, clinvar_db: Path | None = None) -> dict[str, list[tuple[int, int]]]:
    """Contig to 0-based half-open regions: every exon, and every ClinVar position, with their flanks."""
    found: dict[str, list[tuple[int, int]]] = {}
    with contextlib.closing(open_readonly(transcripts_db)) as con:
        for contig, exons in con.execute("SELECT contig, exons FROM transcripts"):
            regions = found.setdefault(contig, [])
            regions.extend((max(start - EXON_FLANK, 0), end + EXON_FLANK) for start, end in decode_exons(exons))
    found = {contig: _merged(sorted(regions)) for contig, regions in found.items()}
    if clinvar_db is not None:
        with contextlib.closing(open_readonly(clinvar_db)) as con:
            contigs = [row[0] for row in con.execute("SELECT DISTINCT contig FROM clinvar")]
            for contig in contigs:
                rows = con.execute("SELECT pos, length(ref) FROM clinvar WHERE contig=? ORDER BY pos", (contig,))
                # Merged as they are read, so millions of positions are never held at once.
                near = _merged((max(pos - 1 - CLINVAR_FLANK, 0), pos - 1 + size + CLINVAR_FLANK) for pos, size in rows)
                found[contig] = _merged(sorted(found.get(contig, []) + near))
    found.pop(HG19_RCRS, None)  # not in hg19's own file
    return {contig: found[contig] for contig in sorted(found)}


def cut_slice(genome_fa: Path, regions: dict[str, list[tuple[int, int]]], out_fa: Path) -> dict:
    """Write the regions as windows, with their index. The mitochondrial genome is always kept whole.

    A region is kept only where the genome has bases, so one that runs past a chromosome's end stops there.
    """
    genome_fa, out_fa = Path(genome_fa), Path(out_fa)
    part = out_fa.with_name(out_fa.name + ".tmp")
    windows = bases = 0
    with contextlib.closing(FastaFile(genome_fa)) as genome:
        missing = [contig for contig in regions if not genome.has(contig)]
        if missing:
            raise DataError(f"{genome_fa.name} has no {', '.join(missing[:5])}, so a slice cut from it would leave them out")
        with open(part, "w", encoding="ascii", newline="\n") as out:
            for contig in genome.contigs():
                parts = genome.windows(contig)
                wanted = parts if contig == _WHOLE else regions.get(contig, [])
                for start, end in _overlaps(wanted, parts):
                    sequence = genome.fetch(contig, start, end)
                    out.write(f">{contig}:{start + 1}-{end}\n")
                    out.writelines(f"{sequence[at : at + _LINE]}\n" for at in range(0, len(sequence), _LINE))
                    windows += 1
                    bases += len(sequence)
    part.replace(out_fa)
    write_fai(out_fa)
    return {"windows": windows, "bases": bases, "bytes": out_fa.stat().st_size}


def _overlaps(wanted: list[tuple[int, int]], parts: list[tuple[int, int]]) -> Iterable[tuple[int, int]]:
    """Where two ordered lists of regions overlap."""
    index = 0
    for start, end in wanted:
        while index < len(parts) and parts[index][1] <= start:
            index += 1
        for low, high in parts[index:]:
            if low >= end:
                break
            yield max(start, low), min(end, high)
