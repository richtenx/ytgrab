"""Append-only CSV log of every download attempt."""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

from ytgrab.downloader import ItemResult
from ytgrab.formats import DownloadChoices

LOG_FILENAME = "download_log.csv"
COLUMNS = [
    "timestamp", "title", "channel", "url", "type", "quality_or_format",
    "file_size_bytes", "output_path", "status", "error",
]


def log_row(result: ItemResult, choices: DownloadChoices, now: datetime | None = None) -> dict[str, str]:
    stamp = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
    return {
        "timestamp": stamp,
        "title": result.title,
        "channel": result.channel,
        "url": result.url,
        "type": choices.mode.value,
        "quality_or_format": choices.quality_label,
        "file_size_bytes": "" if result.filesize is None else str(result.filesize),
        "output_path": result.filepath,
        "status": result.status,
        "error": result.error.replace("\r", " ").replace("\n", " "),
    }


def append_log(destination: str | Path, row: dict[str, str]) -> Path:
    """Append ``row`` to download_log.csv, writing a header only for a new file.

    The file is only ever opened for appending, so existing rows are never lost.
    A UTF-8 BOM is written at the start of a new file so Excel shows non-ASCII
    titles correctly.
    """
    path = Path(destination) / LOG_FILENAME
    is_new = not path.exists() or path.stat().st_size == 0
    with open(path, "a", encoding="utf-8-sig" if is_new else "utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        if is_new:
            writer.writeheader()
        writer.writerow(row)
    return path
