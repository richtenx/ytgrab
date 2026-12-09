"""State of an unfinished download job, saved in the destination folder.

The state file is written when a job starts and after every item, and is
deleted only when nothing is left to download. That way an interrupted job
(Ctrl+C, network drop, closed terminal, crash) can always be resumed, even
when ytgrab had no chance to save anything at the moment it stopped.
"""

from __future__ import annotations

import glob
import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from ytgrab.formats import DEFAULT_SUB_LANG, AudioFormat, DownloadChoices, Mode, Speed, Subtitles
from ytgrab.organize import SourceKind, number_prefix
from ytgrab.fsutil import atomic_write_text
from ytgrab.resolver import Entry, Resolved

STATE_FILENAME = "ytgrab_unfinished_job.json"
STATE_VERSION = 1
PARTIAL_SUFFIXES = (".part", ".ytdl")


class JobStateError(ValueError):
    """The state file exists but cannot be used."""


class ItemStatus(str, Enum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"  # unavailable (private, deleted...) or already in the archive


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class JobItem:
    url: str
    title: str
    video_id: str | None = None
    channel: str | None = None
    status: ItemStatus = ItemStatus.PENDING
    # Format yt-dlp picked on the first attempt, reused when resuming.
    format_id: str | None = None

    def to_entry(self) -> Entry:
        return Entry(self.url, self.title, self.video_id, self.channel)


@dataclass
class JobState:
    source_url: str
    title: str
    channel: str
    destination: str
    choices: DownloadChoices
    items: list[JobItem]
    created: str = field(default_factory=_now)
    updated: str = field(default_factory=_now)
    subfolder: str = ""  # relative to destination; "" = the destination itself
    numbered: bool = False  # prefix file names with the playlist position
    kind: SourceKind = SourceKind.VIDEO  # what the URL was: decides rate-limit delays

    @classmethod
    def new(
        cls,
        resolved: Resolved,
        choices: DownloadChoices,
        destination: str | Path,
        subfolder: str = "",
        numbered: bool = False,
        kind: SourceKind | None = None,
    ) -> JobState:
        items = [JobItem(e.url, e.title, e.video_id, e.channel) for e in resolved.entries]
        if kind is None:
            kind = SourceKind.PLAYLIST if resolved.is_playlist else SourceKind.VIDEO
        return cls(
            resolved.source_url, resolved.title, resolved.channel, str(destination), choices, items,
            subfolder=subfolder, numbered=numbered, kind=kind,
        )

    @property
    def is_batch(self) -> bool:
        """Playlists and channels get polite delays between videos."""
        return self.kind is not SourceKind.VIDEO

    @property
    def output_folder(self) -> Path:
        """Folder the media files go into (destination or a subfolder of it)."""
        return Path(self.destination) / self.subfolder if self.subfolder else Path(self.destination)

    def filename_prefix(self, index: int) -> str:
        return number_prefix(index, len(self.items)) if self.numbered else ""

    @property
    def pending(self) -> list[tuple[int, JobItem]]:
        """Items still to download, with their 1-based position in the job."""
        return [(i, item) for i, item in enumerate(self.items, start=1) if item.status is ItemStatus.PENDING]

    def count(self, status: ItemStatus) -> int:
        return sum(1 for item in self.items if item.status is status)

    @property
    def is_finished(self) -> bool:
        return self.count(ItemStatus.PENDING) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "source_url": self.source_url,
            "title": self.title,
            "channel": self.channel,
            "destination": self.destination,
            "choices": {
                "mode": self.choices.mode.value,
                "quality": self.choices.quality,
                "audio_format": self.choices.audio_format.value,
                "speed": self.choices.speed.value,
                "subtitles": self.choices.subtitles.value,
                "sub_lang": self.choices.sub_lang,
                "fragments": self.choices.fragments,
            },
            "subfolder": self.subfolder,
            "numbered": self.numbered,
            "kind": self.kind.value,
            "created": self.created,
            "updated": self.updated,
            "items": [
                {
                    "url": item.url, "title": item.title, "video_id": item.video_id,
                    "channel": item.channel, "status": item.status.value, "format_id": item.format_id,
                }
                for item in self.items
            ],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> JobState:
        try:
            if not isinstance(raw, dict):
                raise TypeError("not a JSON object")
            if raw.get("version") != STATE_VERSION:
                raise ValueError(f"unsupported version {raw.get('version')!r}")
            c = raw["choices"]
            choices = DownloadChoices(
                mode=Mode(c["mode"]),
                quality=int(c["quality"]),
                audio_format=AudioFormat(c["audio_format"]),
                speed=Speed(c["speed"]),
                subtitles=Subtitles(c.get("subtitles", Subtitles.OFF.value)),
                sub_lang=str(c.get("sub_lang", DEFAULT_SUB_LANG)),
                fragments=c.get("fragments", 1),
            )
            subfolder = str(raw.get("subfolder", ""))
            # No drive, no leading slash ("/etc" is not "absolute" on Windows), no "..".
            if Path(subfolder).anchor or ".." in Path(subfolder).parts:
                raise ValueError("subfolder must be inside the destination")
            items = [
                JobItem(
                    url=_req_str(i, "url"), title=str(i.get("title") or i["url"]),
                    video_id=_opt_str(i, "video_id"), channel=_opt_str(i, "channel"),
                    status=ItemStatus(i.get("status", "pending")), format_id=_opt_str(i, "format_id"),
                )
                for i in raw["items"]
            ]
            return cls(
                source_url=str(raw.get("source_url", "")),
                title=str(raw.get("title", "")),
                channel=str(raw.get("channel", "")),
                destination=_req_str(raw, "destination"),
                choices=choices,
                items=items,
                created=str(raw.get("created", "")),
                updated=str(raw.get("updated", "")),
                subfolder=subfolder,
                numbered=bool(raw.get("numbered", False)),
                # Files from before "kind" existed: guess from the number of videos.
                kind=SourceKind(raw.get("kind") or ("playlist" if len(items) > 1 else "video")),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise JobStateError(f"damaged job file ({exc})") from exc


def _opt_str(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    return value or None


def _req_str(raw: dict[str, Any], key: str) -> str:
    value = raw[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f"missing {key}")
    return value


def state_path(destination: str | Path) -> Path:
    return Path(destination) / STATE_FILENAME


def save_job(job: JobState) -> Path:
    job.updated = _now()
    path = state_path(job.destination)
    atomic_write_text(path, json.dumps(job.to_dict(), indent=2, ensure_ascii=False))
    return path


def load_job(destination: str | Path) -> JobState | None:
    """Return the unfinished job in ``destination``, or ``None`` if there is none.

    Raises :class:`JobStateError` if the file exists but is unreadable.
    """
    path = state_path(destination)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise JobStateError(f"cannot read {path}: {exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise JobStateError("damaged job file (not valid JSON)") from exc
    job = JobState.from_dict(raw)
    # Trust where the file was found over where it was first written, in
    # case the folder has been moved or renamed since.
    job.destination = str(Path(destination))
    return job


def delete_job(destination: str | Path) -> None:
    state_path(destination).unlink(missing_ok=True)


def partial_files(destination: str | Path, video_id: str | None) -> list[Path]:
    """Leftover partial-download files for one video (``*[<id>]*.part`` etc.)."""
    if not video_id:
        return []
    pattern = "*" + glob.escape(f"[{video_id}]") + "*"
    return sorted(
        p for p in Path(destination).glob(pattern)
        if p.is_file() and (p.suffix in PARTIAL_SUFFIXES or ".part-Frag" in p.name)
    )
