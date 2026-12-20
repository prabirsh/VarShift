"""A log file for every setup, update and add, so a run that failed can be looked into afterwards.

Each run writes `reports/{action}-{stamp}.log` in the data folder: what ran, on what, and every
step VarShift logs. A failure's traceback goes into the file and never onto the screen, where the
error's own message says what happened. Only the last KEEP_LOGS logs are kept.

The log holds what setup and update do: servers, files, sizes and databases. Annotation logs
nothing here, so no variant ever reaches it.
"""

from __future__ import annotations

import logging
import os
import platform
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .. import __version__

KEEP_LOGS = 20
REPORT_DIR = "reports"
_LOGGER = logging.getLogger("varshift")
# The log files open now, with their paths. A run inside another, as in a test, writes to both.
_open: list[tuple[logging.Handler, Path]] = []


@contextmanager
def run_log(data_dir: Path, action: str) -> Iterator[Path | None]:
    """Log this run to a new file in the data folder's reports, and give its path.

    An exception leaving the block is written to the file with its traceback, and carries the
    file's path as `log_path` for the message on screen. A folder that can't hold the log gives
    None, and the run goes on without one.
    """
    data_dir = Path(data_dir)
    try:
        path = _new_log(data_dir / REPORT_DIR, action)
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError:
        path = handler = None
    if handler is None:
        yield None
        return
    handler.setFormatter(_Private("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    # Every step is wanted in the file, however little the screen shows.
    level = _LOGGER.level
    if _LOGGER.getEffectiveLevel() > logging.INFO:
        _LOGGER.setLevel(logging.INFO)
    _open.append((handler, path))
    try:
        # No computer name, and the home folder written as ~ (see _Private): people send these logs with their reports.
        wsl = f", WSL {os.environ['WSL_DISTRO_NAME']}" if os.environ.get("WSL_DISTRO_NAME") else ""
        for line in (
            f"VarShift {__version__} {action}",
            f"Python {platform.python_version()}",
            f"System {platform.platform()}{wsl}",
            f"Data folder {data_dir}",
            f"Times are this computer's, {_utc_offset()}",
        ):
            handler.handle(_record(logging.INFO, line))
        _LOGGER.addHandler(handler)
        try:
            yield path
        except KeyboardInterrupt:
            handler.handle(_record(logging.WARNING, "stopped with Ctrl+C"))
            raise
        except BaseException as exc:
            handler.handle(_record(logging.ERROR, f"{action} stopped: {type(exc).__name__}: {exc}", exc))
            try:
                exc.log_path = path
            except AttributeError:
                pass  # an exception that takes no attributes; the screen then has no path
            raise
        handler.handle(_record(logging.INFO, f"{action} finished"))
    finally:
        _LOGGER.removeHandler(handler)
        _open.remove((handler, path))
        _LOGGER.setLevel(level)
        handler.close()
        _prune(data_dir / REPORT_DIR)


def trace(message: str, exc: BaseException) -> None:
    """Write `message` and the traceback of `exc` to the run logs open now, and not to the screen.

    For a failure that is caught and reported in a word, such as one database of several. With no
    log open it does nothing.
    """
    for handler, _ in list(_open):
        handler.handle(_record(logging.ERROR, message, exc))


def note(message: str) -> None:
    """Write a line to the run logs open now, and not to the screen, which shows it another way."""
    for handler, _ in list(_open):
        handler.handle(_record(logging.INFO, message))


def current() -> str | None:
    """The path of the log this run is writing, for its report, or None."""
    return str(_open[-1][1]) if _open else None


class _Private(logging.Formatter):
    """Writes the home folder as ~, so a log sent with a report doesn't carry the user's name."""

    def __init__(self, *args):
        super().__init__(*args)
        try:
            self._home = str(Path.home())
        except (KeyError, RuntimeError):
            self._home = ""
        if len(self._home) < 3:  # "/" or nothing: no name in it, and replacing it would mangle every path
            self._home = ""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return text.replace(self._home, "~") if self._home else text


def _utc_offset() -> str:
    offset = datetime.now().astimezone().utcoffset()
    minutes = int(offset.total_seconds() // 60) if offset is not None else 0
    sign = "-" if minutes < 0 else "+"
    return f"UTC{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def _record(level: int, message: str, exc: BaseException | None = None) -> logging.LogRecord:
    info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    return _LOGGER.makeRecord(_LOGGER.name, level, __file__, 0, message, (), info)


def _new_log(folder: Path, action: str) -> Path:
    """A log file of its own, made here; two runs in one second get two."""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for number in range(1, 1000):
        path = folder / (f"{action}-{stamp}.log" if number == 1 else f"{action}-{stamp}-{number}.log")
        try:
            with open(path, "x", encoding="utf-8"):
                return path
        except FileExistsError:
            continue
    raise FileExistsError(f"{folder} has too many logs from this second")


def _prune(folder: Path) -> None:
    """Keep the newest KEEP_LOGS logs. One still open elsewhere is left for next time."""
    try:
        found = sorted(folder.glob("*.log"), key=_age_key, reverse=True)
    except OSError:
        return
    for path in found[KEEP_LOGS:]:
        try:
            path.unlink()
        except OSError:
            pass


def _age_key(path: Path) -> tuple[int, str]:
    try:
        return path.stat().st_mtime_ns, path.name
    except OSError:
        return 0, path.name
