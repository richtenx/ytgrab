"""Where files go: per-channel / per-playlist subfolders, numbering, archive."""

from __future__ import annotations

import re
from enum import Enum
from pathlib import Path

ARCHIVE_FILENAME = "download_archive.txt"
MAX_FOLDER_CHARS = 80

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class SourceKind(str, Enum):
    VIDEO = "video"
    PLAYLIST = "playlist"
    CHANNEL = "channel"


class SingleVideoFolder(str, Enum):
    ROOT = "root"
    CHANNEL = "channel"

    @property
    def label(self) -> str:
        return {"root": "Straight into the destination folder", "channel": "Into a subfolder named after the channel"}[self.value]


def safe_folder_name(name: str, fallback: str = "Untitled") -> str:
    """Make ``name`` usable as a single Windows folder name."""
    cleaned = _ILLEGAL.sub("_", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned[:MAX_FOLDER_CHARS].rstrip(" .")  # Windows drops trailing dots/spaces
    if not cleaned or set(cleaned) <= {"_", " "}:
        cleaned = fallback
    if cleaned.split(".")[0].upper() in _RESERVED:
        cleaned = "_" + cleaned
    return cleaned


def plan_layout(
    kind: SourceKind, title: str, channel: str, single_video: SingleVideoFolder
) -> tuple[str, bool]:
    """Return (subfolder, numbered) for a job.

    - channel  -> "<channel>/", files not numbered
    - playlist -> "<playlist title>/", files numbered by playlist position
    - video    -> destination folder, or "<channel>/" if that setting is chosen
    """
    if kind is SourceKind.PLAYLIST:
        return safe_folder_name(title, "Playlist"), True
    if kind is SourceKind.CHANNEL:
        return safe_folder_name(channel, "Channel"), False
    if single_video is SingleVideoFolder.CHANNEL:
        return safe_folder_name(channel, "Unknown channel"), False
    return "", False


def number_prefix(index: int, total: int) -> str:
    """File-name prefix for playlist position ``index`` of ``total``: "007 - "."""
    width = max(2, len(str(total)))
    return f"{index:0{width}d} - "


def read_archive(path: Path) -> set[str]:
    """Video IDs recorded in a yt-dlp download archive ("youtube <id>" lines)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return set()
    ids = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].lower() == "youtube":
            ids.add(parts[1])
    return ids
