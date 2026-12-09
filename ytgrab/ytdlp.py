"""Shared helpers for running the yt-dlp program as a subprocess."""

from __future__ import annotations

import os
import re

# Force UTF-8 so non-ASCII titles and paths survive the pipe on Windows.
COMMON_ARGS: list[str] = ["--encoding", "utf-8", "--no-color", "--ignore-config"]


def subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def clean_error(text: str) -> str:
    """Turn yt-dlp's stderr output into a single readable line."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    chosen = errors[-1] if errors else (lines[-1] if lines else "Unknown error")
    if chosen.startswith("ERROR:"):
        chosen = chosen[len("ERROR:"):].strip()
    return chosen


# Messages that mean the connection failed rather than the video being
# unavailable. A download that fails like this is kept for resuming.
_NETWORK_ERROR = re.compile(
    r"timed out|getaddrinfo|urlopen error|Failed to resolve|Temporary failure in name resolution"
    r"|Name or service not known|Errno 11001|Connection (?:reset|refused|aborted|broken)"
    r"|ConnectionError|Failed to establish a new connection|RemoteDisconnected|Remote end closed"
    r"|IncompleteRead|Network is unreachable|No route to host|WinError 100(?:51|53|54|60|65)"
    r"|Giving up after \d+ retries|TransportError",
    re.IGNORECASE,
)


def is_network_error(message: str) -> bool:
    return bool(_NETWORK_ERROR.search(message or ""))


def is_user_interrupt(message: str) -> bool:
    return "interrupted by user" in (message or "").lower()


# Videos that can never be downloaded as things stand: skipped, not retried.
# Checked in order, most specific first. ytgrab never tries to get around
# these restrictions.
_UNAVAILABLE: list[tuple[str, re.Pattern[str]]] = [
    ("Private video", re.compile(r"private video|this video is private|\[Private video\]", re.I)),
    ("Region-blocked", re.compile(
        r"not available in your country|not made this video available in your country"
        r"|blocked it in your country|geo.?restrict", re.I)),
    ("Members-only", re.compile(r"members.only|join this channel to get access|channel's members", re.I)),
    ("Age-restricted (sign-in required)", re.compile(
        r"confirm your age|age.restricted|inappropriate for some users", re.I)),
    ("Blocked (copyright claim)", re.compile(r"copyright", re.I)),
    ("Deleted or removed", re.compile(
        r"removed by the uploader|has been removed|no longer available|account .*(terminated|closed)"
        r"|\[Deleted video\]|violating YouTube's", re.I)),
    ("Not available yet (premiere or upcoming live)", re.compile(
        r"premieres in|live event will begin|this live event", re.I)),
    ("Unavailable", re.compile(r"video unavailable|this video is unavailable|this video is not available", re.I)),
]


def unavailable_reason(message: str) -> str | None:
    """Short reason if ``message`` says the video itself cannot be downloaded."""
    for reason, pattern in _UNAVAILABLE:
        if pattern.search(message or ""):
            return reason
    return None


# YouTube is throttling us (not a problem with any one video). Must be checked
# before unavailable_reason(): the rate-limit message can start with
# "Video unavailable. This content isn't available, try again later."
_RATE_LIMITED = re.compile(
    r"HTTP Error 429|Too Many Requests|confirm you.re not a bot|not a bot"
    r"|rate.limited|isn.t available, try again later",
    re.IGNORECASE,
)


def is_rate_limited(message: str) -> bool:
    return bool(_RATE_LIMITED.search(message or ""))


# Problems reading cookies from the chosen browser. These affect every video,
# so the batch stops with advice instead of failing item after item.
_COOKIE_ERROR = re.compile(
    r"cookie database|cookies database|could not find .*cookies|failed to decrypt|DPAPI"
    r"|unsupported browser specified for cookies|failed to load cookies|cookies from browser",
    re.IGNORECASE,
)


def is_cookie_error(message: str) -> bool:
    return bool(_COOKIE_ERROR.search(message or ""))


# Signs that yt-dlp itself is out of date for the current YouTube site.
_EXTRACTOR_ERROR = re.compile(
    r"Unable to extract|nsig extraction failed|Signature extraction failed|n-parameter"
    r"|confirm you are on the latest version|please report this issue|Failed to parse JSON"
    r"|Unable to decode|ExtractorError",
    re.IGNORECASE,
)


def is_extractor_error(message: str) -> bool:
    return bool(_EXTRACTOR_ERROR.search(message or ""))


def friendly_hint(message: str) -> str | None:
    """A plain-English explanation for common low-level errors, or None."""
    text = message or ""
    if re.search(r"No space left on device|not enough space on the disk|Errno 28|WinError 112", text, re.I):
        return "The disk is full. Free up some space, then run ytgrab again to resume."
    if re.search(r"WinError 206|filename or extension is too long|File name too long", text, re.I):
        return "The file path is too long for Windows. Choose a destination folder with a shorter path."
    if re.search(r"Permission denied|Access is denied|WinError 5\b|Errno 13|WinError 32", text, re.I):
        return ("Windows refused access to a file. Close any program that has it open "
                "(e.g. a media player) and check the folder is not read-only.")
    if re.search(r"ffmpeg not found|ffprobe and ffmpeg not found|ffmpeg is not installed", text, re.I):
        return "ffmpeg is missing or not on PATH. Install it with: winget install Gyan.FFmpeg"
    return None
