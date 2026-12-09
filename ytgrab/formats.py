"""Download choices and the yt-dlp arguments they translate to."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class Mode(str, Enum):
    VIDEO = "video"
    AUDIO = "audio"

    @property
    def label(self) -> str:
        return {"video": "Video with audio", "audio": "Audio only"}[self.value]


class AudioFormat(str, Enum):
    M4A = "m4a"
    MP3 = "mp3"
    OPUS = "opus"

    @property
    def label(self) -> str:
        return {"m4a": "M4A (AAC)", "mp3": "MP3", "opus": "Opus"}[self.value]


# Maximum video heights offered to the user, lowest first.
VIDEO_QUALITIES: tuple[int, ...] = (144, 360, 720, 1080, 1440, 2160)


class Speed(str, Enum):
    UNCAPPED = "uncapped"
    MBPS_12 = "12M"
    MBPS_3 = "3M"

    @property
    def label(self) -> str:
        return {"uncapped": "Uncapped", "12M": "12 MB/s", "3M": "3 MB/s"}[self.value]

    @property
    def limit_rate(self) -> str | None:
        """Value for yt-dlp ``--limit-rate`` or ``None`` for no limit."""
        return None if self is Speed.UNCAPPED else self.value


class Subtitles(str, Enum):
    OFF = "off"
    UPLOADED = "uploaded"  # only subtitles the uploader provided
    ANY = "any"  # uploaded, or YouTube's auto-generated captions as a fallback

    @property
    def label(self) -> str:
        return {
            "off": "No subtitles",
            "uploaded": "Uploaded subtitles only",
            "any": "Uploaded, or auto-generated if there are none",
        }[self.value]


MAX_FRAGMENTS = 4  # cap for -N: more connections mean more risk of being throttled

# Browsers yt-dlp can read cookies from on Windows, most reliable first.
# (Chrome and Edge encrypt cookies in ways yt-dlp often cannot read while they run.)
COOKIE_BROWSERS: tuple[str, ...] = ("firefox", "chrome", "edge", "brave", "opera", "vivaldi", "chromium")

# Delays used for playlists and channels to stay under YouTube's rate limits.
SLEEP_INTERVAL = 3
MAX_SLEEP_INTERVAL = 10
SLEEP_REQUESTS = 1

DEFAULT_SUB_LANG = "en"
_SUB_LANG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


def validate_sub_lang(text: str) -> str:
    """Return a cleaned subtitle language code such as ``en`` or ``pt-BR``. Raises ValueError."""
    code = text.strip()
    # "all" would make yt-dlp fetch every language.
    if not _SUB_LANG.match(code) or code.lower() == "all":
        raise ValueError("Enter a language code such as en, de, es or pt-BR.")
    return code


@dataclass(frozen=True)
class DownloadChoices:
    mode: Mode
    quality: int = 1080  # max height, used for VIDEO only
    audio_format: AudioFormat = AudioFormat.M4A  # used for AUDIO only
    speed: Speed = Speed.UNCAPPED
    subtitles: Subtitles = Subtitles.OFF  # used for VIDEO only
    sub_lang: str = DEFAULT_SUB_LANG
    fragments: int = 1  # concurrent fragments (-N), 1..MAX_FRAGMENTS

    def __post_init__(self) -> None:
        if self.mode is Mode.VIDEO and self.quality not in VIDEO_QUALITIES:
            raise ValueError(f"Unsupported video quality: {self.quality!r}")
        validate_sub_lang(self.sub_lang)
        if not isinstance(self.fragments, int) or isinstance(self.fragments, bool) \
                or not 1 <= self.fragments <= MAX_FRAGMENTS:
            raise ValueError(f"Concurrent fragments must be 1 to {MAX_FRAGMENTS}, not {self.fragments!r}")

    @property
    def wants_subtitles(self) -> bool:
        return self.mode is Mode.VIDEO and self.subtitles is not Subtitles.OFF

    @property
    def quality_label(self) -> str:
        """Human-readable quality / format, as written to the log."""
        if self.mode is Mode.AUDIO:
            return self.audio_format.label
        return f"{self.quality}p"


def format_args(choices: DownloadChoices, pinned_format: str | None = None) -> list[str]:
    """Return the yt-dlp arguments that select and convert formats.

    ``pinned_format`` (e.g. ``"137+140"``) replaces the format selector so a
    resumed download fetches exactly the same streams and can continue their
    .part files instead of picking a different format and starting over.
    """
    if choices.mode is Mode.VIDEO:
        args = video_format_args(choices.quality)
    else:
        args = audio_format_args(choices.audio_format)
    if pinned_format:
        args[args.index("-f") + 1] = pinned_format
    return args


def video_format_args(max_height: int) -> list[str]:
    """Best video+audio no taller than ``max_height``, preferring MP4.

    ``-S res:N`` makes yt-dlp pick the largest resolution that is <= N and,
    only if nothing that small exists, the smallest one above it. "res" is the
    smaller side of the frame, so vertical Shorts are treated sensibly.
    ``ext:mp4:m4a`` prefers MP4 video and M4A audio at equal resolution, and
    the result is merged/remuxed into an MP4 container.
    """
    if max_height not in VIDEO_QUALITIES:
        raise ValueError(f"Unsupported video quality: {max_height!r}")
    return [
        "-f", "bv*+ba/b",
        "-S", f"res:{max_height},ext:mp4:m4a",
        "--merge-output-format", "mp4",
        "--remux-video", "mp4",
    ]


def audio_format_args(audio_format: AudioFormat) -> list[str]:
    """Best audio converted to ``audio_format``.

    The format selector prefers a source stream that already matches the
    target codec, so M4A and Opus are usually copied without re-encoding.
    """
    selectors = {
        AudioFormat.M4A: "ba[ext=m4a]/ba/b",
        AudioFormat.MP3: "ba/b",
        AudioFormat.OPUS: "ba[acodec=opus]/ba/b",
    }
    args = ["-f", selectors[audio_format], "-x", "--audio-format", audio_format.value]
    if audio_format is AudioFormat.MP3:
        args += ["--audio-quality", "0"]  # best VBR
    return args


def speed_args(speed: Speed) -> list[str]:
    limit = speed.limit_rate
    return ["--limit-rate", limit] if limit else []


def fragment_args(fragments: int) -> list[str]:
    """``-N`` for concurrent fragments. Only DASH/HLS downloads are split into
    fragments; most YouTube downloads are single streams and are unaffected."""
    if not 1 <= fragments <= MAX_FRAGMENTS:
        raise ValueError(f"Concurrent fragments must be 1 to {MAX_FRAGMENTS}")
    return ["-N", str(fragments)] if fragments > 1 else []


def rate_limit_args(batch: bool) -> list[str]:
    """Polite delays for playlists and channels: a random 3-10 s pause before
    each video and 1 s between the requests yt-dlp makes to look a video up."""
    if not batch:
        return []
    return [
        "--sleep-interval", str(SLEEP_INTERVAL),
        "--max-sleep-interval", str(MAX_SLEEP_INTERVAL),
        "--sleep-requests", str(SLEEP_REQUESTS),
    ]


def validate_browser(name: str) -> str:
    """Return a supported browser name (lower-case) or "" for none. Raises ValueError."""
    browser = (name or "").strip().lower()
    if browser and browser not in COOKIE_BROWSERS:
        raise ValueError(f"Unsupported browser {name!r}. Choose one of: {', '.join(COOKIE_BROWSERS)}.")
    return browser


def cookie_args(browser: str) -> list[str]:
    """Use the cookies of a browser the user is signed in with, so videos their
    own account may watch (age-restricted, members-only) can be downloaded.
    This only passes the user's own session; it does not get around DRM or
    any restriction the account itself is subject to."""
    browser = validate_browser(browser)
    return ["--cookies-from-browser", browser] if browser else []


def metadata_args() -> list[str]:
    """Embed title, channel, upload date and the thumbnail into the file.

    ``--embed-metadata`` writes the title and the date. The upload date is
    passed as YYYY-MM-DD, which MP4, ID3 (MP3) and Vorbis (Opus) tags all
    accept; yt-dlp's raw YYYYMMDD ends up as just the year in MP3s. The
    channel name is copied into the "artist" tag, which players show for both
    video and audio. Thumbnails are converted to JPEG, the most widely
    supported cover-art format in MP4/M4A/MP3/Opus.
    """
    return [
        "--embed-metadata",
        "--parse-metadata", "%(channel,uploader|)s:%(meta_artist)s",
        "--parse-metadata", "%(upload_date>%Y-%m-%d|)s:%(meta_date)s",
        "--embed-thumbnail",
        "--convert-thumbnails", "jpg",
    ]


def subtitle_args(choices: DownloadChoices) -> list[str]:
    """Download and embed subtitles in the chosen language (video only).

    The language is matched exactly: yt-dlp matches case-insensitively, so a
    pattern like "en-.." would also pull YouTube's machine translations such
    as "en-ja" (English from Japanese). Enter "en-GB" etc. for a regional
    variant. If both exist, uploaded subtitles win over auto-generated ones.
    Subtitles are embedded into the MP4; ``no-keep-subs`` then deletes the
    separate subtitle files.
    """
    if not choices.wants_subtitles:
        return []
    args = ["--write-subs", "--sub-langs", re.escape(choices.sub_lang), "--embed-subs",
            "--compat-options", "no-keep-subs"]
    if choices.subtitles is Subtitles.ANY:
        args.insert(1, "--write-auto-subs")
    return args
