"""The optional schedule: `varshift config autoupdate=weekly` (or daily, or off).

It registers one job that runs the background updater, `varshift update background`, for one data
folder, with the same priority, lock and checks as after a run. Nothing is registered until you
ask, because it changes your computer's schedule.

- Windows: a Task Scheduler task, set to run as soon as possible after a missed start.
- WSL: the same kind of task, which runs this Python inside this distribution through wsl.exe.
- Linux and other systems: one line in your crontab. Cron doesn't make up a missed run.

Only `schtasks.exe` and `crontab` are ever started, through run_program, which refuses anything else.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path

from .config import forget_setting, is_windows_mount, load_settings, save_setting
from .errors import InputError, SetupError
from .store import MANIFEST

PROGRAMS = ("schtasks.exe", "crontab")
FREQUENCIES = ("weekly", "daily")
TASK_NAME = "VarShift data update"
MARKER = "# VarShift data update"
HOUR = 12
WEEKDAY = "Monday"
SETTING = "autoupdate"
# The folder that holds the varshift package: started there, python -m varshift finds it.
PACKAGE_ROOT = str(Path(__file__).resolve().parents[1])
_TASK_XMLNS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_CRON_TIMES = {"weekly": "0 12 * * 1", "daily": "0 12 * * *"}
_WHEN = {"weekly": f"every {WEEKDAY} at {HOUR}:00", "daily": f"every day at {HOUR}:00"}

Runner = Callable[..., subprocess.CompletedProcess]


def run_program(command: list[str], input_text: str | None = None) -> subprocess.CompletedProcess:
    """Run schtasks.exe or crontab, and nothing else, with no shell."""
    if command[0] not in PROGRAMS:
        raise ValueError(f"schedule.py starts only {', '.join(PROGRAMS)}, not {command[0]}")
    return subprocess.run(command, input=input_text, capture_output=True, text=True, errors="replace", timeout=120)


def system_kind() -> str:
    """windows, wsl, or cron for everything else."""
    if os.name == "nt":
        return "windows"
    if os.environ.get("WSL_DISTRO_NAME") or "microsoft" in platform.uname().release.lower():
        return "wsl"
    return "cron"


def task_name(kind: str) -> str:
    """WSL gets a task of its own, so it never replaces the task of a Windows install."""
    if kind != "wsl":
        return TASK_NAME
    distribution = os.environ.get("WSL_DISTRO_NAME")
    return f"{TASK_NAME} (WSL {distribution})" if distribution else f"{TASK_NAME} (WSL)"


def plan(kind: str, frequency: str, task_file: str = "") -> list[list[str]]:
    """The exact commands that register (weekly, daily) or remove (off) the schedule."""
    if kind == "cron":
        return [["crontab", "-l"], ["crontab", "-"]]
    name = task_name(kind)
    if frequency == "off":
        return [["schtasks.exe", "/Query", "/TN", name], ["schtasks.exe", "/Delete", "/TN", name, "/F"]]
    return [["schtasks.exe", "/Create", "/TN", name, "/XML", task_file, "/F"]]


def updater_command(kind: str, data_dir: Path) -> tuple[str, list[str], str | None]:
    """What the job runs: the program, its arguments, and the folder to start in.

    The data folder is named because a scheduled job doesn't see your shell's VARSHIFT_DATA.
    """
    arguments = ["-m", "varshift", "update", "background", f"data={data_dir}"]
    if kind == "wsl":
        distribution = os.environ.get("WSL_DISTRO_NAME")
        chosen = ["-d", distribution] if distribution else []
        return "wsl.exe", [*chosen, "--cd", PACKAGE_ROOT, "-e", sys.executable, *arguments], None
    if kind == "windows":
        # pythonw.exe opens no window; python.exe if this Python has none.
        windowless = Path(sys.executable).with_name("pythonw.exe")
        return str(windowless if windowless.is_file() else sys.executable), arguments, PACKAGE_ROOT
    return sys.executable, arguments, PACKAGE_ROOT


def task_xml(frequency: str, program: str, arguments: list[str], start_in: str | None, today: date) -> str:
    """The Task Scheduler task. Only XML can say to run as soon as possible after a missed start."""
    ET.register_namespace("", _TASK_XMLNS)

    def add(parent, tag: str, text: str | None = None, **attributes) -> ET.Element:
        element = ET.SubElement(parent, f"{{{_TASK_XMLNS}}}{tag}", attributes)
        element.text = text
        return element

    task = ET.Element(f"{{{_TASK_XMLNS}}}Task", {"version": "1.2"})
    info = add(task, "RegistrationInfo")
    add(info, "Description", "Runs the VarShift background updater for one data folder. To remove it: varshift config autoupdate=off")
    trigger = add(add(task, "Triggers"), "CalendarTrigger")
    add(trigger, "StartBoundary", f"{today.isoformat()}T{HOUR:02d}:00:00")
    add(trigger, "Enabled", "true")
    if frequency == "daily":
        add(add(trigger, "ScheduleByDay"), "DaysInterval", "1")
    else:
        weekly = add(trigger, "ScheduleByWeek")
        add(add(weekly, "DaysOfWeek"), WEEKDAY)
        add(weekly, "WeeksInterval", "1")
    principal = add(add(task, "Principals"), "Principal", id="Author")
    add(principal, "LogonType", "InteractiveToken")
    add(principal, "RunLevel", "LeastPrivilege")
    settings = add(task, "Settings")
    for tag, value in (
        ("MultipleInstancesPolicy", "IgnoreNew"),
        # On battery it waits until you plug in, and an update already going isn't stopped.
        ("DisallowStartIfOnBatteries", "true"),
        ("StopIfGoingOnBatteries", "false"),
        ("StartWhenAvailable", "true"),
        ("RunOnlyIfNetworkAvailable", "true"),
        ("AllowStartOnDemand", "true"),
        ("Enabled", "true"),
        ("ExecutionTimeLimit", "PT6H"),
        ("Priority", "7"),
    ):
        add(settings, tag, value)
    action = add(add(task, "Actions", Context="Author"), "Exec")
    add(action, "Command", program)
    add(action, "Arguments", subprocess.list2cmdline(arguments))
    if start_in:
        add(action, "WorkingDirectory", start_in)
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(task, encoding="unicode")


def cron_line(frequency: str, program: str, arguments: list[str], start_in: str) -> str:
    """One crontab line: cd to the package folder, then the updater, every path quoted."""
    command = " ".join(shlex.quote(word) for word in [program, *arguments])
    # In a crontab an unescaped % ends the command, so a path holding one is escaped.
    line = f"{_CRON_TIMES[frequency]} cd {shlex.quote(start_in)} && {command} >/dev/null 2>&1".replace("%", "\\%")
    return f"{line} {MARKER}"


def check(kind: str, data_dir: Path) -> None:
    """Refuse a schedule that couldn't work, before anything is saved or registered."""
    text = str(data_dir)
    if any(ord(character) < 32 or ord(character) == 127 for character in text):
        # A crontab is one job per line, so a line break would start a second, different job.
        raise InputError(f"the data folder's name {text!r} holds a line break or another control character, which a schedule can't carry; rename it")
    expanded = re.search(r"%[^%\\/]+%", text) if kind != "cron" else None
    if expanded:
        raise InputError(
            f"the data folder's name holds {expanded.group()}, which Task Scheduler would replace with the setting of that name, "
            "so the updater would look in another folder; rename it"
        )
    if kind == "wsl" and is_windows_mount(data_dir):
        raise InputError(
            f"{data_dir} is a Windows drive, where building from WSL is slow and can run out of memory, so the updater won't build there. "
            "Run varshift config autoupdate=weekly from PowerShell instead, which uses the same folder."
        )
    if not (Path(data_dir) / MANIFEST).is_file():
        raise InputError(f"there is no VarShift data in {data_dir} to keep up to date; set it up first: varshift setup data={data_dir}")


def register(data_dir: Path, frequency: str, run: Runner = run_program, kind: str | None = None) -> str:
    """Register the schedule for this data folder, replacing an earlier one. Returns what was done, in words."""
    kind = kind or system_kind()
    data_dir = Path(data_dir).resolve()
    check(kind, data_dir)
    program, arguments, start_in = updater_command(kind, data_dir)
    if kind == "cron":
        lines = [line for line in _crontab(run) if not line.endswith(MARKER)]
        _call(run, ["crontab", "-"], "\n".join([*lines, cron_line(frequency, program, arguments, start_in)]) + "\n")
        words = (
            f"Added a line to your crontab: {_WHEN[frequency]} it runs the background updater for {data_dir}. "
            "Cron doesn't make up a run missed while the computer was off; the updater after each run covers that."
        )
    else:
        task_file = data_dir / f".varshift-schedule-{uuid.uuid4().hex[:8]}.xml"
        try:
            # UTF-16 with its byte order mark, as schtasks requires.
            task_file.write_text(task_xml(frequency, program, arguments, start_in, date.today()), encoding="utf-16")
            shown = _wsl_share_path(task_file) if kind == "wsl" else str(task_file)
            _call(run, plan(kind, frequency, shown)[0])
        finally:
            task_file.unlink(missing_ok=True)
        words = (
            f"Registered '{task_name(kind)}' in Task Scheduler: {_WHEN[frequency]}, or as soon as possible after a missed start, "
            f"it runs the background updater for {data_dir}."
        )
        if kind == "wsl":
            words += " A console window shows while it runs."
    save_setting(SETTING, {"frequency": frequency, "data": str(data_dir)})
    return f"{words} To remove it: varshift config autoupdate=off"


def remove(run: Runner = run_program, kind: str | None = None) -> str:
    """Remove the schedule, if there is one."""
    kind = kind or system_kind()
    if kind == "cron":
        lines = _crontab(run)
        kept = [line for line in lines if not line.endswith(MARKER)]
        if kept != lines:
            _call(run, ["crontab", "-"], "".join(f"{line}\n" for line in kept))
        words = "Removed the VarShift line from your crontab." if kept != lines else ""
    else:
        query, delete = plan(kind, "off")
        found = _quiet(run, query).returncode == 0
        if found:
            _call(run, delete)
        words = f"Removed '{task_name(kind)}' from Task Scheduler." if found else ""
    # Only now, with the job gone: a removal that failed leaves the setting to say what is still there.
    forget_setting(SETTING)
    return words or "No VarShift schedule was registered."


def describe(data_dir: Path, run: Runner = run_program, kind: str | None = None) -> str | None:
    """The schedule in words, for varshift status, or None if none was registered from here.

    Nothing is asked of the system unless a schedule was registered, so status stays quick.
    """
    saved = load_settings().get(SETTING)
    if not isinstance(saved, dict) or saved.get("frequency") not in FREQUENCIES:
        return None
    kind = kind or system_kind()
    frequency = saved["frequency"]
    if kind == "cron":
        try:
            line = next((line for line in _crontab(run) if line.endswith(MARKER)), None)
        except SetupError:
            line = None
        if line is not None:
            frequency = "daily" if line.split()[4] == "*" else "weekly"
        where, found = "in your crontab", line is not None
    else:
        try:
            found = _quiet(run, plan(kind, "off")[0]).returncode == 0
        except SetupError:
            found = False
        where = "in Task Scheduler"
    if not found:
        return f"{frequency} was registered, but it is no longer {where}; to add it again: varshift config autoupdate={frequency}"
    text = f"{frequency}, {_WHEN[frequency]}, {where}"
    folder = saved.get("data")
    if isinstance(folder, str) and folder and Path(folder).resolve() != Path(data_dir).resolve():
        text += f", for {folder}"
    return text


def last_update_run(data_dir: Path) -> str | None:
    """When an update last ran here, by hand, after a run or on the schedule: from its report."""
    reports = sorted((Path(data_dir) / "reports").glob("update-*.json"))
    if not reports:
        return None
    stamp = reports[-1].stem.removeprefix("update-")[:16]
    try:
        when = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).astimezone()
    except ValueError:
        return None
    return f"{when:%Y-%m-%d %H:%M}"


def status_line(data_dir: Path) -> str:
    """Schedule      weekly, every Monday at 12:00, in Task Scheduler; last update run 2026-12-06 11:12"""
    described = describe(data_dir)
    parts = [described or "none"]
    last = last_update_run(data_dir)
    if last:
        parts.append(f"last update run {last}")
    if described is None:
        parts.append("to add one: varshift config autoupdate=weekly")
    return f"{'Schedule':14}{'; '.join(parts)}"


def _crontab(run: Runner) -> list[str]:
    """The lines of your crontab; none when you have no crontab yet."""
    result = _quiet(run, ["crontab", "-l"])
    if result.returncode != 0:
        if "no crontab" in (result.stderr or "").lower():
            return []
        raise SetupError(f"could not read your crontab: {(result.stderr or '').strip() or 'crontab -l failed'}")
    return result.stdout.splitlines()


def _call(run: Runner, command: list[str], input_text: str | None = None) -> subprocess.CompletedProcess:
    result = _quiet(run, command, input_text)
    if result.returncode != 0:
        reason = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
        raise SetupError(f"{command[0]} {command[1]} failed: {reason}")
    return result


def _quiet(run: Runner, command: list[str], input_text: str | None = None) -> subprocess.CompletedProcess:
    """Run a command; a program that isn't there is explained, not a traceback."""
    try:
        return run(command, input_text)
    except FileNotFoundError:
        if command[0] == "crontab":
            raise SetupError("crontab isn't installed here, so there is no schedule to add; the updater after each run still keeps the data current") from None
        raise SetupError(f"{command[0]} can't be reached from here; in WSL, run varshift config autoupdate=weekly from PowerShell instead") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupError(f"{command[0]} could not run: {exc}") from None


def _wsl_share_path(path: Path) -> str:
    """The Windows name of a file inside this WSL distribution, for schtasks.exe to read."""
    distribution = os.environ.get("WSL_DISTRO_NAME")
    if not distribution:
        raise SetupError("can't tell which WSL distribution this is (WSL_DISTRO_NAME isn't set); run varshift config autoupdate=weekly from PowerShell instead")
    return f"\\\\wsl$\\{distribution}{path.as_posix()}".replace("/", "\\")
