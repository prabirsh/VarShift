"""Saved settings and where the data folder is."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .errors import InputError

_WINDOWS_PATH = re.compile(r"^([A-Za-z]):[\\/]*(.*)$")


def _config_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "varshift" / "config.json"


# The kind each saved setting must have. One of another kind, from a hand edit, reads as not saved.
_SETTING_KINDS = {"data_dir": str, "updates": str, "mode": str, "color": str, "autoupdate": dict}


def load_settings() -> dict:
    try:
        settings = json.loads(_config_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(settings, dict):
        return {}
    return {name: value for name, value in settings.items() if isinstance(value, _SETTING_KINDS.get(name, object))}


def save_setting(name: str, value) -> None:
    settings = load_settings()
    settings[name] = value
    _write_settings(settings)


def forget_setting(name: str) -> None:
    """Go back to the default for one setting."""
    settings = load_settings()
    if settings.pop(name, None) is not None:
        _write_settings(settings)


def _write_settings(settings: dict) -> None:
    target = _config_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")


def default_data_dir() -> Path:
    return Path.home() / "varshift-data"


def resolve_data_dir(explicit: str | None = None) -> Path:
    """The data= option, then $VARSHIFT_DATA, then the saved setting, then a default."""
    return data_dir_and_source(explicit)[0]


def data_dir_and_source(explicit: str | None = None) -> tuple[Path, str]:
    """The data folder, and which of data=, VARSHIFT_DATA, saved or default decided it."""
    if explicit:
        return _given_folder(explicit), "data="
    env = os.environ.get("VARSHIFT_DATA")
    if env:
        return _given_folder(env), "VARSHIFT_DATA"
    saved = load_settings().get("data_dir")
    if saved:
        return Path(saved).expanduser(), "saved"
    return default_data_dir(), "default"


def _given_folder(text: str) -> Path:
    """On Linux, I:\\data would quietly become a new folder of that odd name in the current directory."""
    windows = _WINDOWS_PATH.match(text) if os.name != "nt" else None
    if windows:
        drive, rest = windows.groups()
        raise InputError(
            f"{text} looks like a Windows folder, which only works in PowerShell or Command Prompt. "
            f"In WSL, write it like /mnt/{drive.lower()}/{rest.replace(chr(92), '/')}"
        )
    return Path(text).expanduser().resolve()


def is_windows_mount(path: Path) -> bool:
    """True for a Windows drive seen from WSL. SQLite and memory maps run far slower there."""
    if os.name == "nt":
        return False
    parts = Path(path).resolve().parts
    return len(parts) >= 3 and parts[1] == "mnt" and len(parts[2]) == 1
