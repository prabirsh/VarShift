"""One setup or update at a time per data folder.

The lock file says who holds it: the process, the system it runs on, and when. A lock is taken
over only when its holder is surely gone: its process has ended, the process with that number
started after the lock was written (so it is a later process given the same number), or the lock
is three days old. Taking one over goes through a second, short-lived file, so two processes that
find the same stale lock can't both take it and both go on.
"""

from __future__ import annotations

import json
import os
import platform
import time
from datetime import datetime, timezone
from pathlib import Path

from ..errors import SetupError

_ABANDONED = 3 * 86400  # a lock this old is taken over whoever holds it
_BEING_WRITTEN = 60  # an empty lock younger than this is a holder still writing its name
_GUARD_ABANDONED = 60  # a takeover never takes this long; a guard this old was left by a crash
_STARTED_AFTER = 10  # seconds of slack between a process starting and writing its lock


class LockHeld(SetupError):
    """Another setup or update is working in the data folder."""


def system_name() -> str:
    """Which system a process number belongs to. WSL and Windows share a computer name but not numbers."""
    if os.name == "nt":
        kind = "Windows"
    elif os.environ.get("WSL_DISTRO_NAME"):
        kind = f"WSL {os.environ['WSL_DISTRO_NAME']}"
    else:
        kind = "Linux" if os.path.isdir("/proc") else "this system"
    return f"{kind} on {platform.node()}"


class DataLock:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._guard = self.path.with_name(self.path.name + ".takeover")

    def __enter__(self):
        if self._create():
            return self
        holder = self._holder()
        if not self._gone(holder):
            raise LockHeld(self._busy(holder))
        self._take_over()
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)

    @classmethod
    def holder(cls, path: Path) -> dict | None:
        """What a lock file says of its holder, for varshift doctor, or None when there is no lock.

        `active` says whether the holder is still at work. A lock whose holder is gone is taken
        over by the next setup or update, so it needs nothing from you.
        """
        lock = cls(path)
        holder = lock._holder()
        if holder.get("gone"):
            return None
        return {**holder, "active": not lock._gone(holder)}

    def _create(self) -> bool:
        """Make the lock file, or return False if one is there."""
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        except PermissionError:
            if self.path.exists():
                return False  # on Windows, a lock that another process is deleting
            raise
        with os.fdopen(descriptor, "w") as handle:
            json.dump({"pid": os.getpid(), "system": system_name(), "since": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}, handle)
        return True

    def _take_over(self) -> None:
        try:
            guard = os.open(self._guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if _age(self._guard) > _GUARD_ABANDONED:
                self._guard.unlink(missing_ok=True)
            raise LockHeld(self._busy(self._holder())) from None
        except PermissionError:
            raise LockHeld(self._busy(self._holder())) from None
        os.close(guard)
        try:
            # Look again: another process may have taken it over between our look and our guard.
            holder = self._holder()
            if not self._gone(holder):
                raise LockHeld(self._busy(holder))
            try:
                self.path.unlink(missing_ok=True)
            except PermissionError:
                raise LockHeld(self._busy(holder)) from None
            if not self._create():
                raise LockHeld(self._busy(self._holder()))
        finally:
            self._guard.unlink(missing_ok=True)

    def _holder(self) -> dict:
        """What the lock file says. {} when it is empty or unreadable as written; busy when it can't be opened."""
        try:
            text = self.path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return {"gone": True}
        except OSError:
            return {"busy": True}
        if text.isdigit():
            return {"pid": int(text)}  # written by VarShift before this format
        try:
            holder = json.loads(text)
        except ValueError:
            return {}
        return holder if isinstance(holder, dict) else {}

    def _gone(self, holder: dict) -> bool:
        if holder.get("gone"):
            return True
        age = _age(self.path)
        if age > _ABANDONED:
            return True
        if holder.get("busy"):
            return False
        pid = holder.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool):
            return age > _BEING_WRITTEN
        system = holder.get("system")
        if system is not None and system != system_name():
            return False  # its process can't be looked up from here
        if not _process_alive(pid):
            return True
        started = _process_started(pid)
        return started is not None and started > time.time() - age + _STARTED_AFTER

    def _busy(self, holder: dict) -> str:
        who = ""
        if isinstance(holder.get("pid"), int):
            who = f" (process {holder['pid']}"
            who += f" on {holder['system']}" if holder.get("system") else ""
            who += f", since {holder['since']}" if holder.get("since") else ""
            who += ")"
        return f"another setup or update is running in this data folder{who}. If none is running, delete {self.path} and try again."


def _age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return float("inf")


def _process_alive(pid: int) -> bool:
    if os.name == "nt":
        # On Windows os.kill(pid, 0) would send a console Ctrl+C rather than test the process.
        import ctypes

        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ACCESS_DENIED  # there, but not ours to look at
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == _STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


_QUERY_LIMITED_INFORMATION, _ACCESS_DENIED, _STILL_ACTIVE = 0x1000, 5, 259
_KERNEL32 = None


def _kernel32():
    """kernel32 with its argument types declared, kept apart from ctypes.windll so no other code is affected."""
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        _KERNEL32 = kernel32
    return _KERNEL32


def _process_started(pid: int) -> float | None:
    """When a process started, as a Unix time, or None where that can't be read without other programs."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return None
            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return created / 10_000_000 - 11_644_473_600  # from 100 ns steps since 1601
        finally:
            kernel32.CloseHandle(handle)
    try:
        # Field 22 of /proc/PID/stat is the start in clock ticks after boot; the name before it may hold spaces.
        ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        booted = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
        return booted + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None
