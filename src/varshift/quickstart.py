"""The quick start: annotating with a slice of the genome while the whole one is still to come.

A setup from the ready-built pack installs the databases and a slice, which covers genes and ClinVar
positions, and leaves the whole genome to the background updater. The manifest's `pack_pending` lists
what is still to come. How far the download has got is kept in a small file of its own, written every
few seconds by the process that downloads, so any other VarShift can say it.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .errors import DataError
from .progress import duration_label
from .store import DOWNLOAD_DIR, MANIFEST, read_manifest

PROGRESS_FILE = "pack-progress.json"
# The download saves its progress every 10 seconds. One silent for this long has stopped.
STALE = 120.0
FINISH = "varshift update"


def pending(data_dir: Path) -> dict[str, dict]:
    """What a setup from the pack left for later, by database. Empty when nothing is, or there is no data yet."""
    try:
        return read_manifest(Path(data_dir) / MANIFEST).get("pack_pending") or {}
    except (OSError, DataError):
        return {}


def slices(manifest: dict) -> list[str]:
    """The builds that have only their quick-start genome."""
    return sorted(name.partition(".")[2] for name, entry in manifest.get("files", {}).items() if name.startswith("genome.") and entry.get("slice"))


def named(databases) -> str:
    """What a setup left for later, in words: the full hg19 genome."""
    builds = sorted(name.partition(".")[2] for name in databases if name.startswith("genome."))
    if not builds:
        return "the mapping between hg19 and hg38"
    return f"the full {' and '.join(builds)} genome{'s' if len(builds) > 1 else ''}"


def arrived(databases) -> str:
    """The good news, once what a setup left for later is here."""
    name = named(databases)
    if not any(database.startswith("genome.") for database in databases):
        return f"{_capital(name)} has arrived, so results can show a position on both builds."
    return f"{_capital(name)} {'have' if name.endswith('s') else 'has'} arrived, so every position can be annotated now."


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def progress_path(data_dir: Path) -> Path:
    return Path(data_dir) / DOWNLOAD_DIR / PROGRESS_FILE


def save_progress(data_dir: Path, done: int, total: int, per_second: float | None = None, at: float | None = None) -> None:
    """Note how far the download has got. It is only for messages, so a note that can't be written is left out."""
    target = progress_path(data_dir)
    temp = target.with_name(f"{PROGRESS_FILE}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(exist_ok=True)
        temp.write_text(json.dumps({"done": done, "total": total, "per_second": per_second, "at": time.time() if at is None else at}), encoding="utf-8")
        os.replace(temp, target)
    except OSError:  # on Windows, a reader can hold the file for a moment
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def stop_progress(data_dir: Path) -> None:
    """Keep how far it got, but as something that has stopped."""
    note = read_progress(data_dir)
    if note is not None:
        save_progress(data_dir, note["done"], note["total"], at=0.0)


def clear_progress(data_dir: Path) -> None:
    try:
        progress_path(data_dir).unlink(missing_ok=True)
    except OSError:
        pass


def read_progress(data_dir: Path) -> dict | None:
    """The last note, or None when there is none or it is damaged."""
    try:
        note = json.loads(progress_path(data_dir).read_text(encoding="utf-8"))
        done, total, at, speed = note["done"], note["total"], note["at"], note.get("per_second")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not all(isinstance(number, (int, float)) for number in (done, total, at, speed or 0)) or total <= 0:
        return None
    return {"done": done, "total": total, "at": at, "per_second": speed}


def under_way(data_dir: Path) -> bool:
    """Whether a process is downloading it now, going by when it last said so."""
    note = read_progress(data_dir)
    return note is not None and abs(time.time() - note["at"]) <= STALE


def follows(data_dir: Path, manifest: dict) -> str:
    """What is happening about the whole genome, in a sentence. For someone who has just been told it is needed."""
    if not manifest.get("pack_pending"):
        builds = slices(manifest)
        return "To get the full genome: varshift setup" + (f" build={builds[0] if len(builds) == 1 else 'both'}" if builds else "")
    note = read_progress(data_dir)
    if note is None:
        return f"The full genome is not here yet. It downloads after your next run, or now with: {FINISH}"
    share = min(int(note["done"] * 100 / note["total"]), 100)
    if not under_way(data_dir):
        return f"The full genome is not here yet ({share}% downloaded). It carries on after your next run, or now with: {FINISH}"
    if note["done"] >= note["total"]:
        return "The full genome has downloaded and is being unpacked."
    speed = note["per_second"]
    left = f", about {duration_label((note['total'] - note['done']) / speed)} left" if speed and speed > 0 else ""
    return f"The full genome is downloading in the background ({share}%{left})."
