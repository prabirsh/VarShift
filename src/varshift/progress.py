"""How far a long step has got, so that a slow step can't be taken for a stuck one.

At a terminal, one line on standard error is rewritten every second, naming each step under way.
Log messages printed meanwhile appear whole above it. Anywhere else, such as a log file, a pipe or
the background updater, the same text is logged every 10 seconds while it changes.

Downloads advance their steps by bytes. A build's step is told the size of its input files, and
every file opened with counted() while the build runs on that thread is counted as it is read, so
the step shows how far through its input the build is without the builders reporting anything.
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import sys
import threading
import time

log = logging.getLogger("varshift.progress")

LIVE_EVERY = 1.0
LOG_EVERY = 10.0
_LOG_TICK = 1.0

_local = threading.local()
_running: list[Progress] = []
_fallback: Progress | None = None
_fallback_lock = threading.Lock()


def duration_label(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def size_text(size: int) -> str:
    """A size as people read it: 3.2 GB, 412 MB, 4.7 MB, 58 KB."""
    megabytes = size / 1024**2
    if megabytes >= 1024:
        return f"{megabytes / 1024:.1f} GB"
    if megabytes >= 10:
        return f"{megabytes:,.0f} MB"
    if size >= 1000 * 1024:
        return f"{megabytes:.1f} MB"
    return f"{max(1, round(size / 1024))} KB"


def _speed_text(per_second: float) -> str:
    return f"{per_second / 1024**2:.1f} MB/s" if per_second >= 1024**2 else f"{per_second / 1024:.0f} KB/s"


def current() -> Progress:
    """The progress of the command running now, or, for code run without one, one that logs."""
    global _fallback
    if _running:
        return _running[-1]
    with _fallback_lock:
        if _fallback is None:
            _fallback = Progress(interactive=False)
        return _fallback


def counted(raw: io.RawIOBase) -> io.RawIOBase:
    """An input file, counted as it is read for the build step this thread is running, if any."""
    steps = getattr(_local, "steps", None)
    if not steps or steps[-1].unit != "input":
        return raw
    reader = _Counted(raw, steps[-1])
    steps[-1]._read_from(reader)
    return reader


class _Counted(io.RawIOBase):
    def __init__(self, raw: io.RawIOBase, step: Step):
        super().__init__()
        self._raw = raw
        self._step = step
        self.count = 0

    @property
    def name(self):
        return self._raw.name

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        count = self._raw.readinto(buffer)
        if count:
            self.count += count
            self._step._progress._moved()
        return count

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class Step:
    """One download or build under way. Use it in a with block, or call finish()."""

    def __init__(self, progress: Progress, label: str, total: int | None, unit: str, done: int):
        if unit not in ("bytes", "input"):
            raise ValueError(f"unit must be bytes or input, not {unit!r}")
        self.label = label
        self.total = total
        self.unit = unit
        self._progress = progress
        self._done = done
        self._baseline = done
        self._began = progress._clock()
        self._reader: _Counted | None = None
        self._read_before = 0

    @property
    def done(self) -> int:
        if self._reader is None:
            return self._done
        done = self._read_before + self._reader.count
        return min(done, self.total) if self.total else done

    def advance(self, done: int, total: int | None = None) -> None:
        if total is not None:
            self.total = total
        if done < self._done:
            # Started over, as when a server ignores a request to resume: measure speed from here.
            self._baseline = done
            self._began = self._progress._clock()
        self._done = done
        self._progress._moved()

    def add(self, count: int) -> None:
        self.advance(self._done + count)

    def finish(self) -> None:
        self._progress._end(self)

    def __enter__(self) -> Step:
        if not hasattr(_local, "steps"):
            _local.steps = []
        _local.steps.append(self)
        return self

    def __exit__(self, *exc) -> None:
        steps = getattr(_local, "steps", [])
        if self in steps:
            steps.remove(self)
        self.finish()

    def _read_from(self, reader: _Counted) -> None:
        if self._reader is not None:
            self._read_before += self._reader.count
        self._reader = reader

    def text(self, now: float) -> str:
        seconds = max(now - self._began, 0.001)
        done = self.done
        rate = (done - self._baseline) / seconds
        if self.unit == "bytes":
            if not self.total:
                return f"{self.label}: {size_text(done)} so far" + (f", {_speed_text(rate)}" if rate > 0 else "")
            parts = [f"{self.label}: {min(int(done * 100 / self.total), 100)}% of {size_text(self.total)}"]
            if rate > 0:
                parts += [_speed_text(rate), f"about {duration_label(max(self.total - done, 0) / rate)} left"]
            return ", ".join(parts)
        if self.total and done >= self.total:
            return f"{self.label}: finishing, {duration_label(seconds)} so far"
        if self.total and rate > 0:
            return f"{self.label}: {int(done * 100 / self.total)}%, about {duration_label((self.total - done) / rate)} left"
        return f"{self.label}: {duration_label(seconds)} so far"


class Progress:
    """The steps under way in one command, shown live at a terminal or logged elsewhere."""

    def __init__(self, stream=None, interactive: bool = False, width: int = 100, clock=time.monotonic, ticking: bool = True):
        self.stream = stream if stream is not None else sys.stderr
        self.interactive = interactive
        self.width = width
        self._clock = clock
        self._ticking = ticking
        self._lock = threading.RLock()
        self._steps: list[Step] = []
        self._thread: threading.Thread | None = None
        self._stop: threading.Event | None = None
        self._shown = 0
        self._line = ""
        self._said = ""
        self._said_at = 0.0
        self._live_handler: _LiveHandler | None = None
        self._taken: list[logging.Handler] = []

    @classmethod
    def for_terminal(cls, environ=None) -> Progress:
        """A live line when standard error is a terminal that can rewrite a line, else log lines."""
        environ = os.environ if environ is None else environ
        stream = sys.stderr
        try:
            interactive = stream.isatty()
        except (AttributeError, ValueError, OSError):
            interactive = False
        interactive = interactive and environ.get("TERM") != "dumb"
        return cls(stream, interactive, shutil.get_terminal_size((100, 24)).columns)

    def __enter__(self) -> Progress:
        _running.append(self)
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.close()
        finally:
            if self in _running:
                _running.remove(self)

    def step(self, label: str, total: int | None = None, unit: str = "bytes", done: int = 0) -> Step:
        step = Step(self, label, total, unit, done)
        with self._lock:
            first = not self._steps
            self._steps.append(step)
            if first:
                self._said_at = self._clock()
                self._said = ""
                if self.interactive:
                    self._take_over_logging()
                if self._ticking:
                    self._stop = threading.Event()
                    self._thread = threading.Thread(target=self._run, args=(self._stop,), name="varshift-progress", daemon=True)
                    self._thread.start()
        return step

    def close(self) -> None:
        for step in list(self._steps):
            step.finish()

    def tick(self) -> None:
        """Show the steps under way: redraw the live line, or log a line if one is due."""
        with self._lock:
            if not self._steps:
                return
            now = self._clock()
            text = "; ".join(step.text(now) for step in self._steps)
            if self.interactive:
                self._draw(text)
            elif now - self._said_at >= LOG_EVERY and text != self._said:
                self._said, self._said_at = text, now
                log.info("    %s", text)

    def _moved(self) -> None:
        if not self.interactive and self._clock() - self._said_at >= LOG_EVERY:
            self.tick()

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(LIVE_EVERY if self.interactive else _LOG_TICK):
            self.tick()

    def _end(self, step: Step) -> None:
        with self._lock:
            if step not in self._steps:
                return
            self._steps.remove(step)
            if self._steps:
                return
            thread, self._thread = self._thread, None
            if self._stop is not None:
                self._stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        with self._lock:
            if not self._steps:
                self._clear()
                self._give_back_logging()

    # the live line
    def _draw(self, text: str) -> None:
        limit = max(self.width - 1, 20)
        if len(text) > limit:
            text = text[: limit - 3] + "..."
        self._write("\r" + text + " " * max(self._shown - len(text), 0))
        self._shown = len(text)
        self._line = text

    def _clear(self) -> None:
        if self._shown:
            self._write("\r" + " " * self._shown + "\r")
        self._shown = 0
        self._line = ""

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            pass

    def _print_above(self, message: str) -> None:
        with self._lock:
            line = self._line
            self._clear()
            self._write(message + "\n")
            if line and self._steps:
                self._draw(line)

    def _take_over_logging(self) -> None:
        """Send log messages for this stream through the live line, so they never land in the middle of it."""
        if self._live_handler is not None:
            return  # still taken from a moment ago, when the last step ended as this one began
        root = logging.getLogger()
        taken = [h for h in root.handlers if isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is self.stream]
        if not taken:
            return
        self._taken = taken
        live = _LiveHandler(self)
        live.setLevel(self._taken[0].level)
        live.setFormatter(self._taken[0].formatter)
        for handler in self._taken:
            root.removeHandler(handler)
        root.addHandler(live)
        self._live_handler = live

    def _give_back_logging(self) -> None:
        root = logging.getLogger()
        if self._live_handler is not None:
            root.removeHandler(self._live_handler)
            self._live_handler = None
        for handler in self._taken:
            root.addHandler(handler)
        self._taken = []


class _LiveHandler(logging.Handler):
    def __init__(self, progress: Progress):
        super().__init__()
        self._progress = progress

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            self.handleError(record)
            return
        self._progress._print_above(message)
