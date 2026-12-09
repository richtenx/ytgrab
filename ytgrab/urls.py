"""Offline validation and normalisation of YouTube URLs.

This only checks that a URL *looks* like a YouTube video, playlist or channel.
Whether it actually exists is checked later by asking yt-dlp to resolve it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from urllib.parse import parse_qs, urlsplit


class UrlKind(str, Enum):
    VIDEO = "video"
    PLAYLIST = "playlist"
    CHANNEL = "channel"
    # A watch URL that also carries a playlist (watch?v=...&list=...).
    VIDEO_IN_PLAYLIST = "video_in_playlist"


@dataclass(frozen=True)
class ParsedUrl:
    kind: UrlKind
    url: str  # normalised URL to hand to yt-dlp
    video_id: str | None = None
    playlist_id: str | None = None

    @property
    def video_url(self) -> str | None:
        return f"https://www.youtube.com/watch?v={self.video_id}" if self.video_id else None

    @property
    def playlist_url(self) -> str | None:
        return f"https://www.youtube.com/playlist?list={self.playlist_id}" if self.playlist_id else None


class InvalidUrlError(ValueError):
    """Raised when a string is not a supported YouTube URL."""


_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_PLAYLIST_ID = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_HANDLE = re.compile(r"^@[\w.\-·%]{1,200}$", re.UNICODE)  # % allows percent-encoded handles
_LEGACY_NAME = re.compile(r"^[\w.\-]{1,100}$", re.UNICODE)

_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_SHORT_HOSTS = {"youtu.be", "www.youtu.be"}

# Channel tabs that list videos directly. Anything else (home, featured, about,
# playlists, community...) is mapped to the "videos" tab.
_VIDEO_TABS = {"videos", "shorts", "streams"}

# Path prefixes whose next segment is a video ID.
_VIDEO_PATH_PREFIXES = {"shorts", "live", "embed", "v", "e"}


def parse_youtube_url(raw: str) -> ParsedUrl:
    """Validate ``raw`` and return a normalised :class:`ParsedUrl`.

    Raises :class:`InvalidUrlError` with a user-friendly message on failure.
    """
    text = (raw or "").strip().strip('"').strip("'").strip()
    if not text:
        raise InvalidUrlError("Please enter a URL.")
    if any(ch.isspace() for ch in text):
        raise InvalidUrlError("A URL cannot contain spaces.")
    if any(ord(ch) < 32 for ch in text):
        raise InvalidUrlError("That URL contains invalid characters.")
    if "://" not in text:
        text = "https://" + text

    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError as exc:  # e.g. "https://[::1" - malformed host
        raise InvalidUrlError("That URL is malformed. Copy it again from the browser's address bar.") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise InvalidUrlError("Only http:// or https:// URLs are supported.")
    path_segments = [seg for seg in parts.path.split("/") if seg]
    query = parse_qs(parts.query)

    if host in _SHORT_HOSTS:
        if not path_segments:
            raise InvalidUrlError("This youtu.be link has no video ID.")
        return _video(path_segments[0], query.get("list", [None])[0])

    if host not in _YOUTUBE_HOSTS:
        raise InvalidUrlError("That is not a YouTube URL (expected youtube.com or youtu.be).")

    if not path_segments:
        raise InvalidUrlError("That is the YouTube home page, not a video, playlist or channel.")

    first = path_segments[0]
    first_lower = first.lower()

    if first_lower == "watch":
        video_id = query.get("v", [None])[0]
        if not video_id:
            raise InvalidUrlError("This watch URL has no video ID (missing ?v=...).")
        return _video(video_id, query.get("list", [None])[0])

    if first_lower in _VIDEO_PATH_PREFIXES:
        if len(path_segments) < 2:
            raise InvalidUrlError("This URL has no video ID.")
        return _video(path_segments[1], query.get("list", [None])[0])

    if first_lower == "playlist":
        playlist_id = query.get("list", [None])[0]
        if not playlist_id or not _PLAYLIST_ID.match(playlist_id):
            raise InvalidUrlError("This playlist URL has no valid playlist ID (missing ?list=...).")
        return ParsedUrl(
            UrlKind.PLAYLIST,
            f"https://www.youtube.com/playlist?list={playlist_id}",
            playlist_id=playlist_id,
        )

    if first.startswith("@"):
        if not _HANDLE.match(first):
            raise InvalidUrlError("That channel handle does not look valid.")
        return _channel(first, path_segments[1:])

    if first_lower == "channel":
        if len(path_segments) < 2 or not _CHANNEL_ID.match(path_segments[1]):
            raise InvalidUrlError("That channel ID does not look valid (expected UC... with 24 characters).")
        return _channel(f"channel/{path_segments[1]}", path_segments[2:])

    if first_lower in ("c", "user"):
        if len(path_segments) < 2 or not _LEGACY_NAME.match(path_segments[1]):
            raise InvalidUrlError("That channel name does not look valid.")
        return _channel(f"{first_lower}/{path_segments[1]}", path_segments[2:])

    raise InvalidUrlError(
        "Unsupported YouTube URL. Paste a video, playlist or channel URL "
        "(e.g. https://www.youtube.com/watch?v=..., /playlist?list=..., /@channel)."
    )


def _video(video_id: str, playlist_id: str | None) -> ParsedUrl:
    if not _VIDEO_ID.match(video_id):
        raise InvalidUrlError("That video ID does not look valid (expected 11 characters).")
    if playlist_id and _PLAYLIST_ID.match(playlist_id):
        return ParsedUrl(
            UrlKind.VIDEO_IN_PLAYLIST,
            f"https://www.youtube.com/watch?v={video_id}&list={playlist_id}",
            video_id=video_id,
            playlist_id=playlist_id,
        )
    return ParsedUrl(UrlKind.VIDEO, f"https://www.youtube.com/watch?v={video_id}", video_id=video_id)


def _channel(base: str, rest: list[str]) -> ParsedUrl:
    tab = rest[0].lower() if rest else ""
    if tab not in _VIDEO_TABS:
        tab = "videos"
    return ParsedUrl(UrlKind.CHANNEL, f"https://www.youtube.com/{base}/{tab}")
