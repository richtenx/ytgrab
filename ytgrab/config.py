"""Remember the last-used choices in a small JSON file in the app-data folder."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from ytgrab.fsutil import atomic_write_text
from ytgrab.formats import (
    COOKIE_BROWSERS,
    DEFAULT_SUB_LANG,
    MAX_FRAGMENTS,
    VIDEO_QUALITIES,
    AudioFormat,
    Mode,
    Speed,
    Subtitles,
    validate_sub_lang,
)
from ytgrab.organize import SingleVideoFolder

APP_NAME = "ytgrab"
CONFIG_FILENAME = "config.json"


def default_destination() -> str:
    return str(Path.home() / "Downloads" / APP_NAME)


@dataclass
class Config:
    destination: str = ""
    mode: str = Mode.VIDEO.value
    audio_format: str = AudioFormat.M4A.value
    quality: int = 1080
    speed: str = Speed.UNCAPPED.value
    subtitles: str = Subtitles.OFF.value
    sub_lang: str = DEFAULT_SUB_LANG
    single_video_folder: str = SingleVideoFolder.ROOT.value
    cookies_browser: str = ""  # "" = no cookies
    # Browser whose cookies last passed the check. While it matches
    # cookies_browser, ytgrab doesn't offer to open the browser again.
    cookies_verified: str = ""
    fragments: int = 1

    def __post_init__(self) -> None:
        if not self.destination:
            self.destination = default_destination()


def config_dir(env: dict[str, str] | None = None, platform: str | None = None) -> Path:
    """Per-user config folder: %APPDATA%\\ytgrab on Windows."""
    env = dict(os.environ) if env is None else env
    platform = platform or sys.platform
    if platform == "win32":
        base = env.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_NAME


def default_config_path() -> Path:
    return config_dir() / CONFIG_FILENAME


def load_config(path: Path | None = None) -> Config:
    """Load the config, falling back to defaults for anything missing or invalid.

    Never raises for a missing, unreadable or corrupt file.
    """
    path = path or default_config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Config()
    except (OSError, ValueError):
        print(f"Warning: could not read settings from {path}; using defaults.", file=sys.stderr)
        return Config()
    if not isinstance(raw, dict):
        return Config()
    return _from_dict(raw)


def save_config(config: Config, path: Path | None = None) -> None:
    """Write the config atomically (temp file + rename)."""
    path = path or default_config_path()
    atomic_write_text(path, json.dumps(asdict(config), indent=2, ensure_ascii=False))


def _from_dict(raw: dict[str, Any]) -> Config:
    defaults = Config()
    values: dict[str, Any] = {}
    # Every check tests the type first: a hand-edited file may hold lists,
    # objects or numbers anywhere, and none of that may crash ytgrab.
    validators = {
        "destination": lambda v: isinstance(v, str) and v.strip() != "" and "\0" not in v,
        "mode": lambda v: _one_of(v, [m.value for m in Mode]),
        "audio_format": lambda v: _one_of(v, [a.value for a in AudioFormat]),
        "quality": lambda v: _is_int(v) and v in VIDEO_QUALITIES,
        "speed": lambda v: _one_of(v, [s.value for s in Speed]),
        "subtitles": lambda v: _one_of(v, [s.value for s in Subtitles]),
        "sub_lang": _is_sub_lang,
        "single_video_folder": lambda v: _one_of(v, [f.value for f in SingleVideoFolder]),
        "cookies_browser": lambda v: _one_of(v, ["", *COOKIE_BROWSERS]),
        "cookies_verified": lambda v: _one_of(v, ["", *COOKIE_BROWSERS]),
        "fragments": lambda v: _is_int(v) and 1 <= v <= MAX_FRAGMENTS,
    }
    for field in fields(Config):
        value = raw.get(field.name)
        values[field.name] = value if validators[field.name](value) else getattr(defaults, field.name)
    return Config(**values)


def _is_sub_lang(value: Any) -> bool:
    try:
        return isinstance(value, str) and validate_sub_lang(value) == value
    except ValueError:
        return False


def _one_of(value: Any, allowed: list[str]) -> bool:
    return isinstance(value, str) and value in allowed


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
