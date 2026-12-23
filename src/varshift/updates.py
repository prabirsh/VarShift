"""The quick notice that says when newer database versions exist, and what a background update did.

Annotation must stay fast and must not depend on the network, so nothing here waits for a connection.
Reading the notice is one small file read. When the saved answer is over a day old, a separate
background process asks each source whether its file changed, and the answer is shown next time. Those
requests are headers only, except for the two sources found through a folder listing (GENCODE and MANE),
whose small listing page is read to learn the newest file name. They go to the sources' own servers and
carry nothing about any variant.

When `config updates` is on, the default, a run that finds something new waiting also starts the
background updater (pipeline/background.py), the same way and at most once an hour. `check` only
tells you, and `off` does neither. The same process also fetches what a setup from the ready-built
pack left for later, the whole genome. That is the rest of a setup you agreed to, not an update, so it
starts whatever `config updates` says.

What a background update did is kept in its own small file of events, apart from the check's answer,
so the two never write over each other. An update or a failure is told once; a build ready to switch
to is told on every run until it is used, and that comes from the manifest, not from an event.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import load_settings
from .errors import DataError
from .quickstart import arrived, clear_progress, named, pending, read_progress, save_progress, stop_progress, under_way
from .store import MANIFEST, read_manifest

STATUS_FILE = "update_status.json"
EVENTS_FILE = "update_events.json"
STARTED_FILE = "update_check.started"
UPDATE_STARTED_FILE = "update_run.started"
CHECK_EVERY = timedelta(hours=24)
RETRY_AFTER = timedelta(hours=1)
# Someone is waiting for the whole genome, so a download that was cut off starts again sooner than an update.
RETRY_GENOME = timedelta(minutes=10)
# A database whose background update failed isn't tried again for this long.
RETRY_FAILED = timedelta(hours=24)
OLD_DATA = timedelta(days=30)
# How long varshift status lists what background updates did; an event not yet told is kept until it is.
EVENTS_KEPT = timedelta(days=30)
# What a failure to fetch the whole genome is about: it isn't an update, so it is told in its own words.
GENOME = "genome"
REPORTS = "reports"
_STAMP = "%Y-%m-%dT%H:%M:%SZ"


def status_path(data_dir: Path) -> Path:
    return Path(data_dir) / STATUS_FILE


def read_status(data_dir: Path) -> dict:
    """What the last check found. A damaged file reads as no check yet, so the next one replaces it."""
    try:
        status = json.loads(status_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(status, dict):
        return {}
    if not isinstance(status.get("items", []), list):
        status["items"] = []
    return status


def write_status(data_dir: Path, items: list[dict]) -> None:
    body = {"checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "items": items}
    target = status_path(data_dir)
    # A name of its own: the daily check and the background updater can both save at once.
    temp = target.with_name(f"{STATUS_FILE}.{uuid.uuid4().hex[:8]}.tmp")
    temp.write_text(json.dumps(body, indent=1), encoding="utf-8")
    os.replace(temp, target)


def waiting_items(items: list, titles: dict) -> list[dict]:
    """What the notice lists, from a check or an update run: each database with a release not in use yet.

    `items` are UpdateItems. `ready` marks a release already built and waiting for your approval,
    and `undone` the release you went back from with varshift rollback; the updater leaves both.
    """
    waiting = []
    for item in items:
        if not item.changed or item.policy not in ("auto", "approval") or item.action == "updated":
            continue
        entry = {"artifact": item.artifact, "title": titles.get(item.artifact) or item.artifact, "policy": item.policy}
        if item.ready or item.action == "prepared":
            entry["ready"] = True
        if item.undone:
            entry["undone"] = True
        waiting.append(entry)
    return waiting


def clear_applied(data_dir: Path, applied: list[str]) -> None:
    """Drop databases that were just updated from the saved notice."""
    status = read_status(data_dir)
    if status:
        write_status(data_dir, [item for item in status.get("items", []) if item["artifact"] not in applied])


def _age(stamp: str | None, now: datetime) -> timedelta | None:
    if not stamp:
        return None
    try:
        return now - datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def notice_lines(data_dir: Path, manifest: dict, news: bool = True) -> list[str]:
    """The message to show before annotating. Empty when there is nothing to say.

    `news` tells what background updates did since the last run, once. varshift status turns it
    off, since it lists those itself and shouldn't use them up. With `config updates=off` it says
    nothing about updates, but still what became of a setup's download of the whole genome.
    """
    if manifest.get("demo"):
        return []
    if load_settings().get("updates") == "off":
        return _tell_news(data_dir, setup_only=True) if news else []
    now = datetime.now(timezone.utc)
    lines = _tell_news(data_dir) if news else []
    prepared = manifest.get("prepared", {})
    # A build ready to switch to says so itself, so the release it was built from isn't announced again.
    items = [item for item in read_status(data_dir).get("items", []) if item.get("artifact") not in prepared]
    automatic = sorted({item["title"] for item in items if item.get("policy") == "auto"})
    approval = sorted({item["title"] for item in items if item.get("policy") == "approval"})
    waiting = []
    if automatic:
        waiting.append(f"Update available: {', '.join(automatic)}. These results use your installed versions.")
        waiting.append("  To update: varshift update    To hide this: varshift config updates=off")
    waiting += [_ready_line(data_dir, name, entry) for name, entry in sorted(prepared.items())]
    if approval:
        waiting.append(f"New version available, your choice: {', '.join(approval)}. It can change c. and p. names.")
        waiting.append("  To apply: varshift update approve=transcripts")
    age = _age(manifest.get("updated"), now)
    if not waiting and age is not None and age > OLD_DATA:
        waiting.append(f"Your databases were last updated {age.days} days ago, and no check has been possible since.")
        waiting.append("  To update: varshift update")
    return lines + waiting


# What background updates did
def update_events(data_dir: Path, items: list, manifest: dict, titles: dict) -> list[dict]:
    """The events for one update run: one for everything switched in, one per build prepared or failure.

    `items` are the run's UpdateItems, `manifest` the manifest after it, and `titles` each
    database's title from the catalog. The numbers come from the summaries of what changed.
    """
    now = datetime.now(timezone.utc).strftime(_STAMP)
    files, prepared = manifest.get("files", {}), manifest.get("prepared", {})
    events: list[dict] = []
    switched = []
    for item in items:
        title = titles.get(item.artifact, item.artifact)
        if item.action == "updated" and item.artifact in files:
            entry = files[item.artifact]
            clinvar = _summary(data_dir, entry).get("clinvar") or {}
            switched.append({"artifact": item.artifact, "title": title, "version": entry.get("source", {}).get("version", ""), "reclassified": clinvar.get("reclassified")})
        elif item.action == "prepared" and item.artifact in prepared:
            entry = prepared[item.artifact]
            events.append(
                {
                    "kind": "prepared",
                    "time": now,
                    "artifact": item.artifact,
                    "title": title,
                    "version": entry.get("source", {}).get("version", ""),
                    "mane_genes": _mane_count(data_dir, entry),
                }
            )
        elif item.action in ("failed", "error"):
            events.append({"kind": "failed", "time": now, "artifact": item.artifact, "title": title, "reason": item.detail.removeprefix("kept the current data: ")})
    if switched:
        events.insert(0, {"kind": "switched", "time": now, "updates": switched})
    return events


def finished_event(databases: list[str]) -> dict:
    """The event for what a setup from the pack left for later, now that it is here."""
    return {"kind": "finished", "time": datetime.now(timezone.utc).strftime(_STAMP), "databases": sorted(databases)}


def record_events(data_dir: Path, events: list[dict]) -> None:
    """Add events, each not yet told, and forget those told more than 30 days ago."""
    now = datetime.now(timezone.utc)
    kept = [event for event in _read_events(data_dir) if not event.get("seen") or not _older(event, now)]
    kept += [{"id": uuid.uuid4().hex[:12], "seen": False, **event} for event in events]
    _write_events(data_dir, kept)


def record_once(data_dir: Path, event: dict, every: timedelta) -> bool:
    """Record an event unless one about the same thing, its `about`, is not yet told or came within `every`.

    For a problem with the whole run, such as low disk space, which would otherwise be told at
    every start.
    """
    now = datetime.now(timezone.utc)
    for earlier in _read_events(data_dir):
        if earlier.get("about") == event["about"] and (not earlier.get("seen") or _age(earlier["time"], now) < every):
            return False
    record_events(data_dir, [event])
    return True


def recent_failures(data_dir: Path) -> dict[str, str]:
    """Databases whose background update failed in the last day, each with why. They wait out the day."""
    now = datetime.now(timezone.utc)
    held = {}
    for event in sorted(_read_events(data_dir), key=lambda event: event["time"]):
        if event["kind"] == "failed" and event["artifact"] and _age(event["time"], now) < RETRY_FAILED:
            held[event["artifact"]] = f"the background update failed at {_local(event['time']):%Y-%m-%d %H:%M} ({event['reason']}); it tries again a day later"
    return held


def event_lines(data_dir: Path) -> list[str]:
    """What background updates did in the last 30 days, newest first, told or not. Marks nothing."""
    now = datetime.now(timezone.utc)
    recent = sorted((event for event in _read_events(data_dir) if not _older(event, now)), key=lambda event: event.get("time", ""), reverse=True)
    if not recent:
        return ["Background updates in the last 30 days: none"]
    lines = ["Background updates in the last 30 days:"]
    for event in recent:
        word = {"switched": "updated"}.get(event["kind"], event["kind"])
        lines.append(f"  {_local(event['time']):%Y-%m-%d %H:%M}  {word:9} {_event_text(event)}")
    return lines


def last_failure(data_dir: Path) -> str | None:
    """The newest failed background update of the last 30 days, in words with when and its log, or None."""
    now = datetime.now(timezone.utc)
    failed = [event for event in _read_events(data_dir) if event["kind"] == "failed" and not _older(event, now)]
    if not failed:
        return None
    event = max(failed, key=lambda event: event["time"])
    text = f"{local_time(event['time'])}, {_event_text(event).rstrip('.')}"
    return f"{text}. Log: {event['log']}" if isinstance(event.get("log"), str) and event["log"] else text


def local_time(stamp: str) -> str:
    """A saved UTC time as this computer's local time, to the minute; the text as saved if it isn't one."""
    try:
        return f"{_local(stamp):%Y-%m-%d %H:%M}"
    except ValueError:
        return stamp


def _tell_news(data_dir: Path, setup_only: bool = False) -> list[str]:
    """What arrived and what failed since the last run, then marked told. With `setup_only`, just what a setup left for later."""
    news = [event for event in _read_events(data_dir) if not event.get("seen") and event.get("kind") in ("switched", "failed", "finished")]
    if setup_only:
        news = [event for event in news if event["kind"] == "finished" or event.get("about") == GENOME]
    lines = []
    for event in sorted(news, key=lambda event: event.get("time", "")):
        if event["kind"] == "switched":
            day = _local(event["time"])
            lines.append(f"Updated in the background on {day.day} {day:%B}: {_event_text(event)}. See: varshift changes")
        elif event["kind"] == "finished":
            lines.append(arrived(event["databases"]))
        elif event.get("about") == GENOME:
            title = event["title"][:1].upper() + event["title"][1:]
            lines.append(f"{title} could not be downloaded in the background: {event['reason'].rstrip('.')}. {event.get('then', '')}".rstrip())
        else:
            then = event.get("then") or "It will try again tomorrow."
            lines.append(f"The background update of {_label(event['artifact'], event['title'])} failed: {event['reason']}. {then}")
    if news:
        told = {event.get("id") for event in news}
        try:
            # Read again just before writing: an update may have added an event since.
            _write_events(data_dir, [{**event, "seen": True} if event.get("id") in told else event for event in _read_events(data_dir)])
        except OSError:
            pass  # a folder that can't be written tells it again next time, which is better than stopping
    return lines


def _event_text(event: dict) -> str:
    if event["kind"] == "switched":
        return "; ".join(_switched_text(update) for update in event["updates"])
    if event["kind"] == "finished":
        return named(event["databases"])
    label = _label(event["artifact"], event["title"])
    if event["kind"] == "prepared":
        return f"{label} {event['version']}{_mane_text(event.get('mane_genes'))}".rstrip()
    return f"{label}: {event['reason']}"


def _switched_text(update: dict) -> str:
    text = f"{_label(update['artifact'], update['title'])} {update['version']}"
    count = update.get("reclassified")
    if count is not None:
        text += f", {count:,} variant{'' if count == 1 else 's'} reclassified"
    return text


def _ready_line(data_dir: Path, name: str, entry: dict) -> str:
    """Ready to switch: transcripts (hg19), MANE Select changes for 14 genes. To use it: ..."""
    label = _label(name, entry.get("title") or name)
    return f"Ready to switch: {label}{_mane_text(_mane_count(data_dir, entry))}. To use it: varshift update approve={name.split('.')[0]}"


def _mane_text(count: int | None) -> str:
    if count is None:
        return ""
    if count == 0:
        return ", no MANE Select changes"
    return f", MANE Select changes for {count:,} gene{'' if count == 1 else 's'}"


def _label(name: str, title: str) -> str:
    """The title, with the build when the title doesn't say it: ClinVar hg19, but transcripts (hg19)."""
    build = name.rsplit(".", 1)[1] if "." in name else ""
    return f"{title} {build}" if build and build not in title else title


def _summary(data_dir: Path, entry: dict) -> dict:
    """The saved summary of what a build changed, or nothing if there is none or it can't be read."""
    name = entry.get("changes")
    if not name or Path(name).name != name:
        return {}
    try:
        summary = json.loads((Path(data_dir) / REPORTS / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return summary if isinstance(summary, dict) else {}


def _mane_count(data_dir: Path, entry: dict) -> int | None:
    transcripts = _summary(data_dir, entry).get("transcripts")
    return len(transcripts.get("mane_genes", [])) if isinstance(transcripts, dict) else None


_FIELDS = {"switched": ("updates",), "prepared": ("artifact", "title", "version"), "failed": ("artifact", "title", "reason"), "finished": ("databases",)}


def _read_events(data_dir: Path) -> list[dict]:
    """The saved events. One that is damaged is left out, so it can never stop an annotation."""
    try:
        events = json.loads((Path(data_dir) / EVENTS_FILE).read_text(encoding="utf-8")).get("events", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [event for event in events if isinstance(event, dict) and _whole(event)] if isinstance(events, list) else []


def _whole(event: dict) -> bool:
    fields = _FIELDS.get(event.get("kind"))
    if fields is None or not all(event.get(field) is not None for field in fields) or _age(event.get("time"), datetime.now(timezone.utc)) is None:
        return False
    if event["kind"] == "switched":
        return isinstance(event["updates"], list) and all(isinstance(u, dict) and {"artifact", "title", "version"} <= u.keys() for u in event["updates"])
    if event["kind"] == "finished":
        return isinstance(event["databases"], list) and all(isinstance(name, str) for name in event["databases"])
    return True


def _write_events(data_dir: Path, events: list[dict]) -> None:
    target = Path(data_dir) / EVENTS_FILE
    # A name of its own, so two processes writing at once can't mix their files.
    temp = target.with_name(f"{EVENTS_FILE}.{uuid.uuid4().hex[:8]}.tmp")
    temp.write_text(json.dumps({"events": events}, indent=1), encoding="utf-8")
    os.replace(temp, target)


def _older(event: dict, now: datetime) -> bool:
    age = _age(event.get("time"), now)
    return age is not None and age > EVENTS_KEPT


def _local(stamp: str) -> datetime:
    return datetime.strptime(stamp, _STAMP).replace(tzinfo=timezone.utc).astimezone()


def _claim(data_dir: Path, marker_name: str, every: timedelta = RETRY_AFTER) -> bool:
    """Allow one start an hour, so a script calling varshift in a loop, or a computer offline, starts just one."""
    marker = Path(data_dir) / marker_name
    try:
        if marker.exists() and time.time() - marker.stat().st_mtime < every.total_seconds():
            return False
        marker.touch()
    except OSError:
        return False  # a data folder that can't be written couldn't save the answer either
    return True


def check_in_background(data_dir: Path, manifest: dict) -> bool:
    """Start the update check if it is due, and return at once. Never raises."""
    if manifest.get("demo") or load_settings().get("updates") == "off":
        return False
    checked = _age(read_status(data_dir).get("checked_at"), datetime.now(timezone.utc))
    if checked is not None and checked < CHECK_EVERY or not _claim(data_dir, STARTED_FILE):
        return False
    return _start_detached([sys.executable, "-m", "varshift.pipeline.updatecheck", str(data_dir)])


def update_in_background(data_dir: Path) -> bool:
    """Start the background updater if something is waiting for it, and return at once. Never raises.

    It runs only with `config updates` on, the default. Something is waiting when the last check
    found a release that isn't built and ready already, isn't one you went back from with varshift
    rollback, and didn't fail in the last day. A genome still to come from a setup is always waiting.
    """
    data_dir = Path(data_dir)
    try:
        manifest = read_manifest(data_dir / MANIFEST)
    except (OSError, DataError):
        return False
    if manifest.get("demo"):
        return False
    if manifest.get("pack_pending"):
        return not under_way(data_dir) and _claim(data_dir, UPDATE_STARTED_FILE, RETRY_GENOME) and _start_updater(data_dir)
    if load_settings().get("updates", "on") != "on":
        return False
    held = recent_failures(data_dir)
    items = read_status(data_dir).get("items", [])
    due = [item for item in items if isinstance(item, dict) and not item.get("ready") and not item.get("undone") and item.get("artifact") not in held]
    return bool(due) and _claim(data_dir, UPDATE_STARTED_FILE) and _start_updater(data_dir)


def finish_in_background(data_dir: Path) -> bool:
    """Start fetching what a setup from the pack just left for later, and return at once. Never raises.

    It doesn't matter when the updater last started: that was for something else, or was cut off.
    """
    data_dir = Path(data_dir)
    coming = pending(data_dir)
    if not coming:
        return False
    try:
        (data_dir / UPDATE_STARTED_FILE).touch()
    except OSError:
        return False
    # Its own first note comes seconds after it starts. Until then this says that it has.
    before, total = read_progress(data_dir), sum(item["size"] for item in coming.values())
    save_progress(data_dir, min(before["done"], total) if before else 0, total)
    if _start_updater(data_dir):
        return True
    if before:
        stop_progress(data_dir)
    else:
        clear_progress(data_dir)
    return False


def _start_updater(data_dir: Path) -> bool:
    return _start_detached([sys.executable, "-m", "varshift", "update", "background", f"data={data_dir}"])


def _start_detached(arguments: list[str]) -> bool:
    """Start a VarShift process apart from this one, with no window and nothing waiting for it."""
    environment = dict(os.environ)
    package_root = str(Path(__file__).resolve().parents[1])
    environment["PYTHONPATH"] = package_root
    options: dict = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    try:
        subprocess.Popen(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
            close_fds=True,
            **options,
        )
    except OSError:
        return False
    return True
