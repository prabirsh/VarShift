"""The background updater: what `varshift update background` runs, started by updates.py after a run.

It does what varshift update does, unattended. Automatic updates are switched in, and those that wait
for your approval are built and checked ahead, ready to switch to in seconds. It runs at low priority,
gives way at once to a setup or update already running, and stops for now when the disk is short of
space. Each outcome is saved as an event, which the next run tells you about.

Before any update it finishes a setup from the ready-built pack: the whole genome, which that setup left
for later. The updates then wait for the next start, or, if the genome couldn't be had, go on without it.

It starts no programs itself: updates.py starts it, with fixed arguments.
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import updates
from ..config import is_windows_mount, load_settings
from ..errors import VarShiftError
from ..progress import size_text
from ..quickstart import named, pending
from . import runlog
from .manager import DataManager, LockHeld, UpdateItem, download_total

log = logging.getLogger("varshift.data")

# Windows: background mode lowers disk and memory priority, and below normal the processor's.
PROCESS_MODE_BACKGROUND_BEGIN = 0x00100000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
# Room left over beyond what an update needs, as a share of it.
SPACE_MARGIN = 0.1
# A problem with the whole run is told once, then again after this long, if it lasts: free space can
# change any day, but a data folder on a Windows drive stays there.
TELL_AGAIN = timedelta(days=1)
TELL_DRIVE_AGAIN = updates.EVENTS_KEPT
WHOLE_RUN = "your databases"
AGAIN = "It tries again after your next run."


def run_background(data_dir: Path, manager: DataManager | None = None) -> int:
    """Update the data folder unattended. Returns 0, or 1 when something failed.

    Nothing is on a screen, so the run's log, in the data folder's reports, is where to look
    afterwards; each failure it records names that log.
    """
    lower_priority()
    data_dir = Path(data_dir)
    with runlog.run_log(data_dir, "background") as log_path:
        return _run(data_dir, manager, str(log_path) if log_path else "")


def _run(data_dir: Path, manager: DataManager | None, log_path: str) -> int:
    if is_windows_mount(data_dir):
        _problem(
            data_dir,
            "windows drive",
            "the data folder is on a Windows drive, where building from WSL is slow and can run out of memory",
            "Update from PowerShell instead, which uses the same folder: varshift update",
            TELL_DRIVE_AGAIN,
            log_path,
        )
        return 1
    manager = manager or DataManager(data_dir)
    try:
        if pending(data_dir):
            finished = _finish_setup(data_dir, manager, log_path)
            if finished or load_settings().get("updates", "on") != "on":
                return 0 if finished else 1
    except LockHeld:
        log.info("a setup or update is already running here; this start does nothing")
        return 0  # the next start looks again
    # A genome that couldn't be had makes this a failed run, whatever comes of the updates.
    return max(_update(data_dir, manager, log_path), 1 if pending(data_dir) else 0)


def _finish_setup(data_dir: Path, manager: DataManager, log_path: str) -> bool:
    """Fetch what a setup from the pack left for later, and save what came of it. Returns whether all of it is here now."""
    coming = list(pending(data_dir))
    try:
        installed, failed = manager.finish_packs()
    except LockHeld:
        raise
    except (VarShiftError, OSError) as exc:
        runlog.trace("fetching the rest of the setup stopped", exc)
        installed, failed = [], {name: str(exc) for name in coming}
    if installed:
        updates.record_events(data_dir, [updates.finished_event(installed)])
    if failed:
        builds = sorted({build for name in failed for build in ("hg19", "hg38") if build in name})
        elsewhere = f"To get it from its original server instead: varshift setup from=sources build={builds[0] if len(builds) == 1 else 'both'}"
        reason = "; ".join(dict.fromkeys(reason.rstrip(".") for reason in failed.values()))
        _problem(data_dir, updates.GENOME, reason, f"{AGAIN} {elsewhere}", log_path=log_path, title=named(failed))
    return not failed


def _update(data_dir: Path, manager: DataManager, log_path: str) -> int:
    """Run the updates themselves, and save what came of them. Returns 0, or 1 when something failed."""

    def room_for(due: list[UpdateItem]) -> bool:
        needed, free = _space_needed(manager, due), shutil.disk_usage(manager.data_dir).free
        if free >= needed:
            return True
        _problem(data_dir, "space", f"not enough free space: it needs about {size_text(needed)}, and {size_text(free)} is free", AGAIN, log_path=log_path)
        return False

    try:
        items = manager.update(prepare=True, confirm=room_for, hold=updates.recent_failures(data_dir), keep_undone=True)
    except LockHeld:
        log.info("a setup or update is already running here; this start does nothing")
        return 0  # the next start looks again
    except (VarShiftError, OSError) as exc:
        runlog.trace("background update stopped", exc)
        _problem(data_dir, "error", str(exc), AGAIN, log_path=log_path)
        return 1
    titles = {name: artifact.get("title") or name for name, artifact in manager.catalog["artifacts"].items()}
    events = updates.update_events(data_dir, items, manager.load_manifest(), titles)
    for event in events:
        if event["kind"] == "failed" and log_path:
            event["log"] = log_path
    updates.record_events(data_dir, events)
    # What still waits, for the notice. A source that couldn't be reached keeps what the last check said.
    earlier = {entry.get("artifact"): entry for entry in updates.read_status(data_dir).get("items", []) if isinstance(entry, dict)}
    unreached = [earlier[item.artifact] for item in items if item.error and item.artifact in earlier]
    updates.write_status(data_dir, updates.waiting_items(items, titles) + unreached)
    return 1 if any(item.action in ("failed", "error") for item in items) else 0


def lower_priority(windows: bool = os.name == "nt") -> str:
    """Make this process give way to everything else on the computer. Returns what it managed."""
    if windows:
        try:
            kernel32 = _kernel32()
            process = kernel32.GetCurrentProcess()
            # Background mode lowers disk and memory priority, and the class lowers the processor's.
            background = kernel32.SetPriorityClass(process, PROCESS_MODE_BACKGROUND_BEGIN)
            below = kernel32.SetPriorityClass(process, BELOW_NORMAL_PRIORITY_CLASS)
        except (OSError, AttributeError):
            return "unchanged"
        return "background" if background else "below normal" if below else "unchanged"
    try:
        os.nice(19)
    except (OSError, AttributeError):
        return "unchanged"
    return "nice"


def _kernel32():
    """kernel32 with the two calls typed, so the process handle isn't cut to 32 bits."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.SetPriorityClass.restype = wintypes.BOOL
    return kernel32


def _space_needed(manager: DataManager, due: list[UpdateItem]) -> int:
    """Bytes these updates need: their downloads, and room for each new build beside the one in use."""
    downloads, _ = download_total(due)
    files = manager.load_manifest()["files"]
    builds = sum(info.get("size", 0) for item in due for info in files.get(item.artifact, {}).get("files", {}).values())
    return int((downloads + builds) * (1 + SPACE_MARGIN))


def _problem(data_dir: Path, about: str, reason: str, then: str, every: timedelta = TELL_AGAIN, log_path: str = "", title: str = WHOLE_RUN) -> None:
    """Save a problem with the whole run as a failed event, told once rather than at every start.

    `log_path` is the run's log, for varshift doctor, and `title` what the problem kept from being done.
    """
    log.error("background update stopped: %s", reason)
    event = {
        "kind": "failed",
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "artifact": "",
        "title": title,
        "about": about,
        "reason": reason,
        "then": then,
    }
    if log_path:
        event["log"] = log_path
    try:
        updates.record_once(data_dir, event, every)
    except OSError:
        pass  # a folder that can't be written can't be updated either; nothing more to do
