"""Errors that are shown to the user. Anything else is a bug and keeps its traceback."""

from __future__ import annotations


class VarShiftError(Exception):
    """Base class for expected failures."""


class InputError(VarShiftError):
    """The input could not be understood, or something needed is missing from it."""


class ReferenceMismatch(VarShiftError):
    """The stated reference allele is not what the genome or transcript has.

    position and transcript say where, when the mismatch is on a transcript: a residue number for a
    protein change, or the c. or n. position as text for a DNA change. Suggestions read them.
    """

    def __init__(self, message: str, expected: str = "", found: str = "", position: int | str | None = None, transcript: str = ""):
        super().__init__(message)
        self.expected = expected
        self.found = found
        self.position = position
        self.transcript = transcript


class ResolveError(VarShiftError):
    """A c. or p. description could not be placed on the genome.

    tried says, in words, what failed on each transcript; causes keeps those errors, in the same order.
    """

    def __init__(self, message: str, tried: list[str] | None = None, causes: list[VarShiftError] | None = None):
        super().__init__(message)
        self.tried = tried or []
        self.causes = causes or []


class DataError(VarShiftError):
    """Local data is missing, damaged or the wrong version."""


class OutsideSlice(DataError):
    """The answer needs bases that the quick-start genome doesn't hold. The whole genome has them.

    `place` says which bases, and `follows` what is happening about the whole genome, which changes
    by the minute. A report is read later, so it has `for_report` instead.
    """

    def __init__(self, place: str, follows: str = ""):
        self.place = place
        super().__init__(f"{self._where}." + (f" {follows}" if follows else ""))

    @property
    def _where(self) -> str:
        return f"{self.place} is outside the quick-start genome, which covers genes and ClinVar positions"

    @property
    def for_report(self) -> str:
        return f"{self._where}; annotate it again once the full genome is here"


class SetupError(VarShiftError):
    """Download or build of the local data failed."""
