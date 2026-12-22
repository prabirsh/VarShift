"""DNA helpers and the genetic code."""

from __future__ import annotations

_COMPLEMENT = str.maketrans("ACGTNacgtn", "TGCANtgcan")

AA3 = {
    "A": "Ala", "R": "Arg", "N": "Asn", "D": "Asp", "C": "Cys", "Q": "Gln", "E": "Glu",
    "G": "Gly", "H": "His", "I": "Ile", "L": "Leu", "K": "Lys", "M": "Met", "F": "Phe",
    "P": "Pro", "S": "Ser", "T": "Thr", "W": "Trp", "Y": "Tyr", "V": "Val", "U": "Sec",
    "O": "Pyl", "*": "Ter", "X": "Xaa",
}  # fmt: skip
AA1 = {three: one for one, three in AA3.items()}

_BASES = "TCAG"
_AMINO = "FFLLSSSSYY**CC*WLLLLPPPPHHQQRRRRIIIMTTTTNNKKSSRRVVVVAAAADDEEGGGG"
CODON_TABLE = {
    a + b + c: _AMINO[16 * i + 4 * j + k]
    for i, a in enumerate(_BASES)
    for j, b in enumerate(_BASES)
    for k, c in enumerate(_BASES)
}


class _ByLetters(dict):
    """The genetic code keyed by a codon's three letters. Anything else, such as a codon with N, reads as X."""

    def __missing__(self, letters):
        return "X"


_BY_LETTERS = _ByLetters({tuple(codon): aa for codon, aa in CODON_TABLE.items()})
_FIRST_BLOCK = 64 * 3  # bases; each block after it is twice as long


def reverse_complement(seq: str) -> str:
    return seq.translate(_COMPLEMENT)[::-1]


def _translate_all(cds: str) -> str:
    # zip takes three letters at a time and drops a last codon that isn't whole; the loop runs in C.
    letters = iter(cds)
    return "".join(map(_BY_LETTERS.__getitem__, zip(letters, letters, letters)))


def translate(cds: str, to_stop: bool = True) -> str:
    """Translate from the first base. With to_stop, the result ends at and includes the first *."""
    if not to_stop:
        return _translate_all(cds)
    # In growing blocks, so a frameshift that stops early doesn't translate the rest of the transcript.
    parts, start, size = [], 0, _FIRST_BLOCK
    while start < len(cds) - 2:
        part = _translate_all(cds[start : start + size])
        stop = part.find("*")
        if stop >= 0:
            parts.append(part[: stop + 1])
            break
        parts.append(part)
        start += size
        size *= 2
    return "".join(parts)


def aa_three(protein: str) -> str:
    return "".join(AA3[aa] for aa in protein)


def codons_for(amino_acid: str) -> list[str]:
    return [codon for codon, aa in CODON_TABLE.items() if aa == amino_acid]


def is_dna(seq: str) -> bool:
    return bool(seq) and not set(seq) - set("ACGTN")
