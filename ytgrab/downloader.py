"""Download one item with yt-dlp and report progress."""

from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Callable, Sequence, TextIO

from ytgrab.formats import DownloadChoices, format_args, fragment_args, metadata_args, speed_args, subtitle_args
from ytgrab.keys import KeySource, NoKeys
from ytgrab.organize import read_archive
from ytgrab.resolver import Entry
from ytgrab.ytdlp import (
    COMMON_ARGS,
    clean_error,
    is_cookie_error,
    is_extractor_error,
    is_network_error,
    is_rate_limited,
    is_user_interrupt,
    subprocess_env,
    unavailable_reason,
)

# Windows-safe output name: "<title> [<video id>].<ext>". yt-dlp replaces
# characters that are illegal on Windows and avoids reserved names like CON.
OUTPUT_TEMPLATE = "%(title)s [%(id)s].%(ext)s"
MAX_FILENAME_CHARS = 120

_P = "YTGRAB_P|"
_PP = "YTGRAB_PP|"
_INFO = "YTGRAB_INFO "
_FILE = "YTGRAB_FILE "

PROGRESS_TEMPLATE = (
    "download:" + _P + "%(info.vcodec)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(progress.status)s"
)
POSTPROCESS_TEMPLATE = "postprocess:" + _PP + "%(progress.postprocessor)s|%(progress.status)s"

PAUSE_KEY = "p"
RESUME_KEY = "r"
POLL_SECONDS = 0.1
PAUSED_MESSAGE = "PAUSED - press R to resume, Ctrl+C to stop (progress is kept)"
FORMAT_UNAVAILABLE = "Requested format is not available"
ALREADY_ARCHIVED = "Already in download archive"

# Post-processors that run *before* the download; they must not block pausing.
_PRE_DOWNLOAD_PPS = {"MetadataParser", "ThumbnailsConvertor", "FFmpegThumbnailsConvertor"}


@dataclass(frozen=True)
class Progress:
    stream: str  # "video" or "audio"
    downloaded: int | None
    total: int | None
    speed: float | None
    eta: int | None
    status: str

    @property
    def percent(self) -> float | None:
        if self.downloaded is None or not self.total:
            return None
        return min(100.0, 100.0 * self.downloaded / self.total)


@dataclass
class ItemResult:
    url: str
    title: str
    channel: str
    status: str  # "success", "failed" or "skipped"
    filepath: str = ""
    filesize: int | None = None
    error: str = ""
    cancelled: bool = False  # stopped with Ctrl+C
    network_error: bool = False  # failed because the connection dropped
    format_id: str = ""  # format yt-dlp selected, e.g. "137+140"
    pauses: int = 0
    skip_reason: str = ""  # set when status == "skipped"
    rate_limited: bool = False  # YouTube answered 429 / "confirm you're not a bot"
    cookie_error: bool = False  # the browser's cookies could not be read
    extractor_error: bool = False  # looks like yt-dlp is out of date


def build_command(
    ytdlp_cmd: list[str],
    url: str,
    choices: DownloadChoices,
    destination: str | Path,
    pinned_format: str | None = None,
    filename_prefix: str = "",
    archive: str | Path | None = None,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """The full yt-dlp command for one video.

    ``extra_args`` carries per-run options: cookies and rate-limit delays.
    """
    archive_args = ["--download-archive", str(archive)] if archive else []
    return [
        *ytdlp_cmd,
        *COMMON_ARGS,
        "--no-playlist",
        "--continue",  # resume .part files; never restart from zero
        # Report errors but don't let an optional extra (a subtitle or the
        # thumbnail) fail the whole download. Real failures still exit non-zero.
        "--ignore-errors",
        "--newline",
        "--progress",
        "--progress-template", PROGRESS_TEMPLATE,
        "--progress-template", POSTPROCESS_TEMPLATE,
        "--print", "video:" + _INFO + "%(.{title,channel,uploader,format_id})j",
        "--print", "after_move:" + _FILE + "%(filepath)s",
        "--windows-filenames",
        "--trim-filenames", str(MAX_FILENAME_CHARS),
        "-P", str(destination),
        "-o", filename_prefix.replace("%", "%%") + OUTPUT_TEMPLATE,
        *archive_args,
        *format_args(choices, pinned_format),
        *metadata_args(),
        *subtitle_args(choices),
        *speed_args(choices.speed),
        *fragment_args(choices.fragments),
        *extra_args,
        url,
    ]


def parse_progress(line: str) -> Progress | None:
    if not line.startswith(_P):
        return None
    parts = line[len(_P):].split("|")
    if len(parts) != 7:
        return None
    vcodec, downloaded, total, estimate, speed, eta, status = parts
    return Progress(
        stream="audio" if vcodec in ("none", "NA", "") else "video",
        downloaded=_to_int(downloaded),
        total=_to_int(total) or _to_int(estimate),
        speed=_to_float(speed),
        eta=_to_int(eta),
        status=status,
    )


def download_item(
    entry: Entry,
    choices: DownloadChoices,
    destination: str | Path,
    ytdlp_cmd: list[str],
    on_progress: Callable[[Progress], None] | None = None,
    on_status: Callable[[str], None] | None = None,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    *,
    keys: KeySource | None = None,
    pinned_format: str | None = None,
    on_format: Callable[[str], None] | None = None,
    stop: Callable[[subprocess.Popen], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    filename_prefix: str = "",
    archive: str | Path | None = None,
    extra_args: Sequence[str] = (),
) -> ItemResult:
    """Download one item. Pressing P pauses, R resumes.

    Pausing stops the yt-dlp process (and its children); resuming starts it
    again with ``--continue`` and the format chosen the first time, so it picks
    up the existing .part files. Ctrl+C stops yt-dlp and returns a result with
    ``cancelled=True``; the .part files stay on disk for a later resume.
    """
    keys = keys or NoKeys()
    stop = stop or stop_process_tree
    status = on_status or (lambda _text: None)
    result = ItemResult(entry.url, entry.title, entry.channel or "", "failed")
    fmt = pinned_format
    retried_without_pin = False

    def remember_format(format_id: str) -> None:
        nonlocal fmt
        result.format_id = format_id
        if format_id and format_id != fmt:
            fmt = format_id
            if on_format:
                on_format(format_id)

    try:
        while True:
            cmd = build_command(
                ytdlp_cmd, entry.url, choices, destination, fmt, filename_prefix, archive, extra_args
            )
            outcome, returncode, other_lines = _run_once(
                cmd, popen, keys, stop, result, on_progress, status, remember_format
            )
            if outcome == "paused":
                result.pauses += 1
                status(PAUSED_MESSAGE)
                _wait_for_resume(keys, sleep)
                status("resuming...")
                continue
            if returncode == 0 and result.filepath:
                result.status = "success"
                break
            if returncode == 0 and archive and entry.video_id in read_archive(Path(archive)):
                # yt-dlp skipped it because the archive already lists it.
                result.status = "skipped"
                result.skip_reason = result.error = ALREADY_ARCHIVED
                break
            error = clean_error("\n".join(other_lines)) if other_lines else f"yt-dlp exited with code {returncode}"
            if fmt and FORMAT_UNAVAILABLE in error and not retried_without_pin:
                # The saved format disappeared; let yt-dlp choose again.
                retried_without_pin = True
                fmt = None
                continue
            result.error = error
            if is_user_interrupt(error):
                raise KeyboardInterrupt
            _classify_failure(result, error, "\n".join(other_lines))
            break
    except KeyboardInterrupt:
        result.status = "failed"
        result.cancelled = True
        result.error = "Interrupted by user"
        return result

    if result.filepath and os.path.isfile(result.filepath):
        result.filesize = os.path.getsize(result.filepath)
    return result


def _classify_failure(result: ItemResult, error: str, full_output: str) -> None:
    """Decide what kind of failure this was. Order matters: a block by YouTube
    can be worded like "Video unavailable", so it is checked first, and the
    whole output is searched because the block may be reported in a warning
    before a different final error."""
    result.extractor_error = is_extractor_error(error)
    if is_rate_limited(full_output):
        result.rate_limited = True
    elif is_cookie_error(full_output):
        result.cookie_error = True
    elif reason := unavailable_reason(error):
        result.status = "skipped"
        result.skip_reason = reason
    else:
        result.network_error = is_network_error(error)


def _run_once(
    cmd: list[str],
    popen: Callable[..., subprocess.Popen],
    keys: KeySource,
    stop: Callable[[subprocess.Popen], None],
    result: ItemResult,
    on_progress: Callable[[Progress], None] | None,
    status: Callable[[str], None],
    remember_format: Callable[[str], None],
) -> tuple[str, int | None, list[str]]:
    """Run yt-dlp once. Returns ("paused", None, lines) or ("exited", code, lines)."""
    other_lines: list[str] = []
    try:
        proc = popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=subprocess_env(),
            **_own_process_group(),
        )
    except OSError as exc:
        return "exited", None, [f"ERROR: Could not run yt-dlp: {exc}"]

    lines: queue.Queue[str | None] = queue.Queue()
    reader = threading.Thread(target=_read_lines, args=(proc.stdout, lines), daemon=True)
    reader.start()
    postprocessing = False
    try:
        while True:
            key = keys.poll()
            if key == PAUSE_KEY:
                if postprocessing:
                    status("finishing up - this step cannot be paused...")
                elif proc.poll() is None:
                    stop(proc)
                    reader.join(timeout=5)
                    return "paused", None, other_lines
            try:
                raw = lines.get(timeout=POLL_SECONDS)
            except queue.Empty:
                continue
            if raw is None:  # end of output
                return "exited", proc.wait(), other_lines
            line = raw.rstrip("\r\n")
            progress = parse_progress(line)
            if progress is not None:
                if on_progress:
                    on_progress(progress)
            elif line.startswith(_PP):
                pp_name, _, pp_status = line[len(_PP):].partition("|")
                if pp_status == "started" and pp_name not in _PRE_DOWNLOAD_PPS:
                    postprocessing = True
                    status(_postprocessor_label(pp_name))
            elif line.startswith(_INFO):
                _apply_info(result, line[len(_INFO):], remember_format)
            elif line.startswith(_FILE):
                result.filepath = line[len(_FILE):].strip()
            elif line.strip():
                other_lines.append(line)
    except BaseException:
        stop(proc)
        raise


def _read_lines(stream: IO[str] | None, out: "queue.Queue[str | None]") -> None:
    try:
        if stream is not None:
            for line in stream:
                out.put(line)
    except (OSError, ValueError):
        pass
    finally:
        out.put(None)


def _wait_for_resume(keys: KeySource, sleep: Callable[[float], None]) -> None:
    while keys.poll() != RESUME_KEY:
        sleep(POLL_SECONDS)


def _own_process_group() -> dict[str, object]:
    """Start yt-dlp in its own process group, so Ctrl+C reaches only ytgrab,
    which then stops yt-dlp itself in an orderly way."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def stop_process_tree(proc: subprocess.Popen) -> None:
    """Stop yt-dlp and everything it started (helper processes, ffmpeg).

    The Windows yt-dlp.exe is a launcher that runs the real program as a child
    process, so killing only the top process would leave the download running.
    """
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
            )
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


class ProgressPrinter:
    """Single-line, in-place progress display for the current item."""

    def __init__(self, index: int, total: int, stream: TextIO | None = None) -> None:
        self.prefix = f"  [{index}/{total}]"
        self.stream = stream or sys.stdout
        self._last_len = 0

    def update(self, progress: Progress) -> None:
        pct = progress.percent
        pct_text = f"{pct:5.1f}%" if pct is not None else "  ?  %"
        size = f"{human_size(progress.downloaded)} of {human_size(progress.total)}" if progress.total else human_size(progress.downloaded)
        speed = f"{human_size(progress.speed)}/s" if progress.speed else "--/s"
        eta = format_eta(progress.eta)
        self._write(f"{self.prefix} {progress.stream}: {pct_text}  {size}  at {speed}  ETA {eta}")

    def status(self, text: str) -> None:
        self._write(f"{self.prefix} {text}")

    def finish(self) -> None:
        if self._last_len:
            self.stream.write("\r" + " " * self._last_len + "\r")
            self.stream.flush()
            self._last_len = 0

    def _write(self, text: str) -> None:
        width = max(20, shutil.get_terminal_size((100, 20)).columns - 1)
        text = text[:width]
        pad = max(0, self._last_len - len(text))
        self.stream.write("\r" + text + " " * pad)
        self.stream.flush()
        self._last_len = len(text)


def human_size(num: float | int | None) -> str:
    if num is None:
        return "?"
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def format_eta(seconds: int | None) -> str:
    if seconds is None:
        return "--:--"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def _postprocessor_label(name: str) -> str:
    labels = {
        "Merger": "merging video and audio...",
        "ExtractAudio": "converting audio...",
        "VideoRemuxer": "remuxing to MP4...",
        "MoveFiles": "finishing...",
        "Metadata": "adding metadata...",
        "FFmpegMetadata": "adding metadata...",
        "EmbedThumbnail": "embedding thumbnail...",
        "EmbedSubtitle": "embedding subtitles...",
    }
    return labels.get(name, "processing...")


def _apply_info(result: ItemResult, payload: str, remember_format: Callable[[str], None]) -> None:
    try:
        info = json.loads(payload)
    except ValueError:
        return
    if isinstance(info, dict):
        result.title = info.get("title") or result.title
        result.channel = info.get("channel") or info.get("uploader") or result.channel
        if info.get("format_id"):
            remember_format(str(info["format_id"]))


def _to_int(value: str) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _to_float(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
