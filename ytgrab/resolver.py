"""Ask yt-dlp what a URL points to (without downloading anything)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from ytgrab.ytdlp import COMMON_ARGS, clean_error, subprocess_env

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class Entry:
    url: str
    title: str
    video_id: str | None = None
    channel: str | None = None


@dataclass
class Resolved:
    is_playlist: bool
    title: str
    channel: str
    entries: list[Entry] = field(default_factory=list)
    source_url: str = ""

    @property
    def count(self) -> int:
        return len(self.entries)


class ResolveError(RuntimeError):
    pass


def resolve(
    url: str,
    ytdlp_cmd: list[str],
    run: Runner = subprocess.run,
    timeout: float = 600,
    extra_args: Sequence[str] = (),
) -> Resolved:
    """Resolve ``url`` to a title, channel and list of videos.

    ``extra_args`` is for options such as ``--cookies-from-browser``.
    """
    cmd = [*ytdlp_cmd, *COMMON_ARGS, "--flat-playlist", "--dump-single-json", "--no-warnings", *extra_args, url]
    try:
        result = run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=subprocess_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ResolveError("Timed out after 10 minutes while looking up the URL. Check your connection.") from exc
    except OSError as exc:
        raise ResolveError(f"Could not run yt-dlp: {exc}") from exc
    if result.returncode != 0:
        raise ResolveError(clean_error(result.stderr or result.stdout))
    try:
        info = json.loads(result.stdout)
    except ValueError as exc:
        raise ResolveError("yt-dlp returned unexpected output. Try updating it: yt-dlp -U") from exc
    if not isinstance(info, dict):
        raise ResolveError("yt-dlp returned unexpected output. Try updating it: yt-dlp -U")
    resolved = parse_info(info)
    resolved.source_url = url
    return resolved


def parse_info(info: dict[str, Any]) -> Resolved:
    """Convert yt-dlp's ``--flat-playlist -J`` JSON into a :class:`Resolved`."""
    channel = _channel_of(info)
    if info.get("_type") in ("playlist", "multi_video"):
        entries = list(_flatten(info.get("entries") or [], channel))
        return Resolved(True, info.get("title") or "(untitled playlist)", channel or "Unknown channel", entries)

    video_url = info.get("webpage_url") or info.get("original_url") or info.get("url") or ""
    title = info.get("title") or "(untitled video)"
    entry = Entry(video_url, title, info.get("id"), channel)
    return Resolved(False, title, channel or "Unknown channel", [entry])


def _channel_of(info: dict[str, Any]) -> str | None:
    return info.get("channel") or info.get("uploader") or info.get("playlist_uploader")


def _flatten(entries: list[Any], fallback_channel: str | None):
    for item in entries:
        if not isinstance(item, dict):
            continue
        if item.get("_type") == "playlist" and item.get("entries") is not None:
            yield from _flatten(item["entries"], _channel_of(item) or fallback_channel)
            continue
        video_id = item.get("id")
        url = item.get("url") or item.get("webpage_url")
        if video_id and (not url or not str(url).startswith("http")):
            url = f"https://www.youtube.com/watch?v={video_id}"
        if not url:
            continue
        yield Entry(url, item.get("title") or video_id or url, video_id, _channel_of(item) or fallback_channel)
