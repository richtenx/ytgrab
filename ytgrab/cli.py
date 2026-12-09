"""Interactive command-line flow for ytgrab."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Sequence, TypeVar

from ytgrab import __version__
from ytgrab.browsers import YOUTUBE_URL, browser_name, open_browser
from ytgrab.config import Config, config_dir, load_config, save_config
from ytgrab.cookies import CookieStatus, check_cookies
from ytgrab.csvlog import LOG_FILENAME, append_log, log_row
from ytgrab.deps import (
    UPDATE_AFTER_DAYS,
    check_dependencies,
    js_runtime_warning,
    manual_update_hint,
    update_ytdlp,
    version_age_days,
    ytdlp_version,
)
from ytgrab.downloader import ALREADY_ARCHIVED, ItemResult, ProgressPrinter, download_item, human_size
from ytgrab.formats import (
    MAX_FRAGMENTS,
    MAX_SLEEP_INTERVAL,
    SLEEP_INTERVAL,
    VIDEO_QUALITIES,
    AudioFormat,
    DownloadChoices,
    Mode,
    Speed,
    Subtitles,
    cookie_args,
    rate_limit_args,
    validate_sub_lang,
)
from ytgrab.jobstate import (
    ItemStatus,
    JobItem,
    JobState,
    JobStateError,
    delete_job,
    load_job,
    partial_files,
    save_job,
    state_path,
)
from ytgrab.keys import KeySource, key_listener
from ytgrab.organize import ARCHIVE_FILENAME, SingleVideoFolder, SourceKind, plan_layout, read_archive
from ytgrab.prompts import ask_text, choose, confirm
from ytgrab.ratelimit import Backoff, format_wait
from ytgrab.resolver import ResolveError, Resolved, resolve
from ytgrab.urls import ParsedUrl, UrlKind, parse_youtube_url
from ytgrab.ytdlp import friendly_hint, is_cookie_error, is_extractor_error, is_rate_limited

LARGE_BATCH = 10  # ask for confirmation above this many videos
MAX_ATTEMPTS = 3  # 1 try + 2 retries per item for ordinary failures
RETRY_DELAY_SECONDS = 5  # multiplied by the attempt number: 5 s, then 10 s
MAX_LISTED = 15  # failures listed one by one in the summary

# Placeholder titles yt-dlp gives unavailable playlist entries.
_PLACEHOLDER_TITLES = {"[Private video]": "Private video", "[Deleted video]": "Deleted or removed"}
# Skip reasons that the user's own signed-in account might get past.
_SIGN_IN_REASONS = {"Members-only", "Age-restricted (sign-in required)"}

_BROWSER_LABELS = {
    "": "No cookies (fine for normal public videos)",
    "firefox": "Firefox (most reliable on Windows)",
    "chrome": "Chrome (close Chrome first)",
    "edge": "Edge (close Edge first)",
    "brave": "Brave (close it first)",
    "opera": "Opera (close it first)",
    "vivaldi": "Vivaldi (close it first)",
    "chromium": "Chromium (close it first)",
}

EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_MISSING_DEPS = 2
EXIT_BLOCKED = 3
EXIT_UNEXPECTED = 4
EXIT_CANCELLED = 130


def main() -> int:
    _make_console_safe()
    print(f"ytgrab {__version__} - download YouTube video or audio with yt-dlp")
    print("Press Ctrl+C at any time to quit.\n")
    try:
        return run()
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        return EXIT_CANCELLED
    except Exception as exc:  # last resort: never end with a bare traceback
        report = _save_crash_report(exc)
        print(f"\nytgrab hit an unexpected problem: {type(exc).__name__}: {exc}")
        if report:
            print(f"Technical details were saved to: {report}")
        print("Any unfinished download was saved; run ytgrab again to resume it.")
        return EXIT_UNEXPECTED


def run() -> int:
    deps = check_dependencies()
    if not deps.ok:
        print("ytgrab cannot start because something it needs is missing:\n")
        for problem in deps.problems:
            print(problem + "\n")
        return EXIT_MISSING_DEPS
    assert deps.ytdlp_cmd is not None
    version = ytdlp_version(deps.ytdlp_cmd)
    print(f"Found yt-dlp {version or '(version unknown)'} and ffmpeg.")
    if deps.js_runtime is None:
        print(js_runtime_warning())
    offer_update(deps.ytdlp_cmd, version)

    config = load_config()

    # An unfinished job in the last-used folder?
    last_folder = Path(config.destination)
    if last_folder.is_dir():
        job = offer_unfinished_job(last_folder)
        if job is not None:
            return run_job(job, deps.ytdlp_cmd, config, ask_cookies(config, deps.ytdlp_cmd))

    # 1. Destination
    destination = ask_text("\n1. Destination folder", prepare_destination, default=config.destination)
    print(f"  Saving to: {destination}")
    if not _same_folder(destination, last_folder):
        job = offer_unfinished_job(destination)
        if job is not None:
            return run_job(job, deps.ytdlp_cmd, config, ask_cookies(config, deps.ytdlp_cmd))

    # 2. Cookies (asked before the URL: private playlists need them to be listed)
    cookies = ask_cookies(config, deps.ytdlp_cmd)

    # 3. URL
    resolved, kind, cookies = ask_for_url(deps.ytdlp_cmd, cookies, config)

    # 4. Type (+ audio format)
    mode = choose(
        "4. What do you want to download?",
        [(m, m.label) for m in Mode],
        default=_enum_or_none(Mode, config.mode),
    )
    audio_format = _enum_or_none(AudioFormat, config.audio_format) or AudioFormat.M4A
    quality = config.quality
    if mode is Mode.AUDIO:
        audio_format = choose(
            "   Audio format:", [(a, a.label) for a in AudioFormat], default=audio_format
        )
    else:
        # 5. Quality
        quality = choose(
            "5. Maximum video quality (falls back to the best lower quality):",
            [(q, f"{q}p") for q in VIDEO_QUALITIES],
            default=quality,
        )

    # 6. Speed and parallel fragments
    speed = choose(
        "6. Download speed:", [(s, s.label) for s in Speed], default=_enum_or_none(Speed, config.speed)
    )
    fragments = choose(
        "   Parallel fragment downloads per video (-N). Only speeds up videos YouTube sends in\n"
        "   fragments, and more connections make rate limiting more likely:",
        [(n, "1 (recommended)" if n == 1 else str(n)) for n in range(1, MAX_FRAGMENTS + 1)],
        default=config.fragments,
    )

    # 7. Subtitles (video only: the audio formats cannot carry them)
    subtitles = _enum_or_none(Subtitles, config.subtitles) or Subtitles.OFF
    sub_lang = config.sub_lang
    if mode is Mode.VIDEO:
        subtitles = choose(
            "7. Subtitles (embedded in the MP4 when available):",
            [(s, s.label) for s in Subtitles],
            default=subtitles,
        )
        if subtitles is not Subtitles.OFF:
            sub_lang = ask_text(
                "   Subtitle language code (e.g. en, de, es, pt-BR)", validate_sub_lang, default=sub_lang
            )

    # 8. Where a single video goes
    single_video: SingleVideoFolder | None = None
    if kind is SourceKind.VIDEO:
        single_video = choose(
            "8. Where should single videos be saved?",
            [(f, f.label) for f in SingleVideoFolder],
            default=_enum_or_none(SingleVideoFolder, config.single_video_folder),
        )

    choices = DownloadChoices(
        mode=mode, quality=quality, audio_format=audio_format, speed=speed,
        subtitles=subtitles if mode is Mode.VIDEO else Subtitles.OFF, sub_lang=sub_lang,
        fragments=fragments,
    )
    _save_choices(config, destination, choices, single_video, remember_subtitles=mode is Mode.VIDEO)
    subfolder, numbered = plan_layout(
        kind, resolved.title, resolved.channel, single_video or SingleVideoFolder.ROOT
    )
    job = JobState.new(resolved, choices, destination, subfolder=subfolder, numbered=numbered, kind=kind)
    return run_job(job, deps.ytdlp_cmd, config, cookies)


def offer_update(ytdlp_cmd: list[str], version: str | None) -> None:
    """Offer ``yt-dlp -U`` when the installed version is getting old."""
    age = version_age_days(version)
    if age is None or age < UPDATE_AFTER_DAYS:
        return
    print(f"\nYour yt-dlp ({version}) is {age} days old. YouTube changes often and older")
    print("versions stop working, so updating is recommended.")
    if not confirm("Update yt-dlp now (runs yt-dlp -U)?", default=True):
        print(f"  Skipped. You can update later with: {manual_update_hint(ytdlp_cmd)}")
        return
    print("  Updating yt-dlp...")
    ok, output = update_ytdlp(ytdlp_cmd)
    for line in output.splitlines()[-8:]:
        print(f"    {line}")
    if ok:
        print(f"  yt-dlp is now {ytdlp_version(ytdlp_cmd) or 'updated'}.")
    else:
        print(f"  The update did not work. Update by hand with: {manual_update_hint(ytdlp_cmd)}")


def ask_cookies(config: Config, ytdlp_cmd: list[str]) -> str:
    """Ask whether to use a browser's cookies, set them up and check them.

    Returns the browser to use ("" = no cookies) and saves it as the default.
    """
    print("\n2. Use cookies from your web browser?")
    print("   Only needed for videos your own YouTube account is allowed to watch but that")
    print("   require signing in (age-restricted, members-only, your private playlists).")
    print("   You sign in on youtube.com in the browser itself; ytgrab never asks for or")
    print("   stores your password. This does not get around DRM or any restriction on your")
    print("   account; it just lets yt-dlp use your own session.")
    options: list[tuple[tuple[str, bool], str]] = [((b, False), label) for b, label in _BROWSER_LABELS.items()]
    verified = config.cookies_verified
    if verified and verified == config.cookies_browser:
        options.append(((verified, True), f"{browser_name(verified)} - sign in again (opens {browser_name(verified)})"))
    browser, sign_in_again = choose("   Which browser?", options, default=(config.cookies_browser, False))
    if not browser:
        _remember_cookies(config, "", config.cookies_verified)
        return ""
    # Offer to open the browser the first time, after a failed check, or on request.
    return setup_cookies(config, browser, ytdlp_cmd, sign_in=sign_in_again or verified != browser)


def setup_cookies(config: Config, browser: str, ytdlp_cmd: list[str], sign_in: bool) -> str:
    """Help the user sign in, check the cookies, and on failure offer to retry,
    pick another browser or go on without cookies. Returns the browser to use."""
    while True:
        if sign_in:
            sign_in_step(browser)
        print(f"  Checking {browser_name(browser)}'s cookies...")
        check = check_cookies(browser, ytdlp_cmd)
        if check.ok:
            print(f"  OK: {check.message}")
            _remember_cookies(config, browser, browser)
            return browser

        print(f"  Problem: {check.message}")
        if check.detail and check.status is not CookieStatus.FAILED:
            print(f"  (yt-dlp said: {check.detail})")
        _remember_cookies(config, browser, "")  # ask to open the browser next time
        name = browser_name(browser)
        options = [
            ("retry", f"Try again (offers to open {name} so you can sign in)"),
            ("other", "Pick a different browser"),
            ("none", "Continue without cookies"),
        ]
        if check.status is CookieStatus.UNCONFIRMED:
            options.insert(0, ("anyway", f"Use {name}'s cookies anyway"))
        action = choose("  What do you want to do?", options, default=options[0][0])
        if action == "anyway":
            _remember_cookies(config, browser, "")
            return browser
        if action == "none":
            _remember_cookies(config, "", "")
            return ""
        if action == "other":
            others = [(b, label) for b, label in _BROWSER_LABELS.items() if b and b != browser]
            browser = choose("  Which browser?", others, default="firefox" if browser != "firefox" else None)
        sign_in = True


def sign_in_step(browser: str) -> None:
    """Offer to open the browser at YouTube, then wait while the user signs in
    and closes it (yt-dlp can only read the cookies once they're on disk)."""
    name = browser_name(browser)
    if confirm(f"  Open {name} now so you can sign in to YouTube?", default=True):
        if not open_browser(browser, YOUTUBE_URL):
            print(f"  Could not find {name} on this PC (looked in the usual install folders and the")
            print(f"  Windows registry). Install {name}, or pick another browser. Checking cookies anyway...")
            return
        print(f"  Opened {name} at {YOUTUBE_URL}")
    print("  Sign in to YouTube in the browser, then CLOSE the browser completely (including the system")
    print("  tray), and press Enter here.")
    input("  Press Enter when done... ")


def _remember_cookies(config: Config, browser: str, verified: str) -> None:
    if (config.cookies_browser, config.cookies_verified) != (browser, verified):
        config.cookies_browser = browser
        config.cookies_verified = verified
        _save_config_quietly(config)


def prepare_destination(text: str) -> Path:
    """Validate the destination folder, creating it if needed. Raises ValueError."""
    cleaned = text.strip().strip('"').strip("'").strip()
    if not cleaned:
        raise ValueError("Please enter a folder path.")
    try:
        path = Path(os.path.expandvars(os.path.expanduser(cleaned)))
        if sys.platform == "win32":
            bad = sorted({ch for part in path.parts[1 if path.anchor else 0:] for ch in part if ch in '<>:"|?*'})
            if bad:
                raise ValueError(f"Folder names cannot contain {' '.join(bad)} on Windows. Please choose another name.")
        if not path.is_absolute():
            path = Path.cwd() / path
        if path.exists() and not path.is_dir():
            raise ValueError(f"{path} exists but is a file, not a folder.")
        created = not path.exists()
        path.mkdir(parents=True, exist_ok=True)
        if created:
            print(f"  Created folder {path}")
        # Make sure we can actually write there.
        with tempfile.TemporaryFile(dir=path):
            pass
        return path.resolve()
    except OSError as exc:
        raise ValueError(f"Cannot use that folder: {exc.strerror or exc}. Check the path and try again.") from exc
    except ValueError as exc:
        if "exists but is a file" in str(exc) or "Folder names cannot contain" in str(exc):
            raise
        # e.g. an embedded NUL character
        raise ValueError("That folder path contains characters Windows does not allow.") from exc


def ask_for_url(ytdlp_cmd: list[str], cookies: str, config: Config) -> tuple[Resolved, SourceKind, str]:
    """Ask for a URL until it resolves. Returns (resolved, kind, cookies) - the
    cookie choice can change if reading the browser's cookies fails."""
    while True:
        parsed: ParsedUrl = ask_text("\n3. YouTube video, playlist or channel URL", parse_youtube_url)
        url = parsed.url
        kind = {
            UrlKind.VIDEO: SourceKind.VIDEO,
            UrlKind.PLAYLIST: SourceKind.PLAYLIST,
            UrlKind.CHANNEL: SourceKind.CHANNEL,
        }.get(parsed.kind, SourceKind.VIDEO)
        if parsed.kind is UrlKind.VIDEO_IN_PLAYLIST:
            url = choose(
                "   This link is a video inside a playlist. Download:",
                [(parsed.video_url, "Just this video"), (parsed.playlist_url, "The whole playlist")],
                default=parsed.video_url,
            )
            kind = SourceKind.PLAYLIST if url == parsed.playlist_url else SourceKind.VIDEO
        elif parsed.kind is UrlKind.CHANNEL:
            print(f"  Using the channel's tab: {url}")

        print("  Looking it up (large channels can take a while)...")
        try:
            resolved = resolve(url, ytdlp_cmd, extra_args=cookie_args(cookies))
        except ResolveError as exc:
            message = str(exc)
            print(f"  Could not open that URL: {message}")
            if is_cookie_error(message) and cookies:
                for line in cookie_advice(cookies, message):
                    print(f"  {line}")
                _remember_cookies(config, cookies, "")  # check them again next time
                if confirm("  Continue without cookies for now?", default=True):
                    cookies = ""
                    _remember_cookies(config, "", "")
            elif is_rate_limited(message):
                print("  YouTube is temporarily limiting requests from your connection. Wait a while")
                print("  (often up to an hour), or restart ytgrab and use your browser's cookies at step 2.")
            elif is_extractor_error(message):
                print(f"  This usually means yt-dlp needs updating: {manual_update_hint(ytdlp_cmd)}")
            print("  Please try again, or enter another URL.")
            continue

        if resolved.count == 0:
            print("  No downloadable videos were found there. Please try another URL.")
            continue

        label = {SourceKind.VIDEO: "Video", SourceKind.PLAYLIST: "Playlist", SourceKind.CHANNEL: "Channel"}[kind]
        print(f"\n  {label}: {resolved.title}")
        print(f"  Channel: {resolved.channel}")
        print(f"  Videos:  {resolved.count}")
        if resolved.count > LARGE_BATCH and not confirm(
            f"  That is {resolved.count} videos (ones already downloaded will be skipped). Continue?",
            default=False,
        ):
            continue
        return resolved, kind, cookies


def offer_unfinished_job(folder: Path) -> JobState | None:
    """If ``folder`` holds an unfinished job, offer to resume or discard it.

    Returns the job to resume, or ``None`` to carry on with a new download.
    """
    try:
        job = load_job(folder)
    except JobStateError as exc:
        print(f"\nFound an unfinished-download file in {folder}, but it cannot be used: {exc}")
        if confirm("  Delete it?", default=True):
            try:
                delete_job(folder)
            except OSError as err:
                print(f"  Could not delete it: {err.strerror or err}")
        return None
    if job is None:
        return None
    if job.is_finished:
        try:
            delete_job(folder)
        except OSError:
            pass
        return None

    done, failed, left = (job.count(s) for s in (ItemStatus.DONE, ItemStatus.FAILED, ItemStatus.PENDING))
    print(f"\nFound an unfinished download in {folder}:")
    print(f"  {job.title}  ({job.channel})")
    print(f"  {_describe(job.choices)}, speed: {job.choices.speed.label}")
    print(f"  {done} done, {failed} failed, {left} left of {len(job.items)}  (started {job.created})")
    action = choose(
        "What do you want to do with it?",
        [("resume", "Resume it"), ("discard", "Discard it (deletes its partial downloads)")],
        default="resume",
    )
    if action == "resume":
        return job
    discard_job(job)
    return None


def discard_job(job: JobState) -> None:
    """Delete the job's partial files and state file, logging what was dropped."""
    destination = Path(job.destination)
    removed = 0
    for _, item in job.pending:
        for path in partial_files(job.output_folder, item.video_id):
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                print(f"  Could not delete {path.name}: {exc.strerror or exc}")
        result = ItemResult(item.url, item.title, item.channel or "", "failed", error="Discarded unfinished download")
        _write_log(destination, result, job.choices)
    try:
        delete_job(destination)
    except OSError as exc:
        print(f"  Could not delete the job file: {exc.strerror or exc}")
    print(f"  Discarded. Removed {removed} partial file(s).")


@dataclass
class RunSummary:
    """What happened during one run of a job."""

    succeeded: int = 0
    total_bytes: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)  # (title, reason)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (title, reason)
    archived: int = 0  # already listed in download_archive.txt
    still_pending: int = 0
    extractor_errors: int = 0
    rate_limit_waits: int = 0
    cookie_error: str = ""

    def add(self, result: ItemResult) -> None:
        if result.status == "success":
            self.succeeded += 1
            self.total_bytes += result.filesize or 0
        elif result.status == "skipped":
            if result.skip_reason == ALREADY_ARCHIVED:
                self.archived += 1
            else:
                self.skipped.append((result.title, result.skip_reason))
        else:
            self.failed.append((result.title, result.error))

    @property
    def needs_sign_in(self) -> int:
        return sum(1 for _, reason in self.skipped if reason in _SIGN_IN_REASONS)

    def lines(self) -> list[str]:
        out = ["", "Summary", f"  Succeeded: {self.succeeded}  ({human_size(self.total_bytes)} downloaded)"]
        out.append(f"  Failed:    {len(self.failed)}")
        for title, reason in self.failed[:MAX_LISTED]:
            out.append(f"    - {title}: {reason}")
        if len(self.failed) > MAX_LISTED:
            out.append(f"    ... and {len(self.failed) - MAX_LISTED} more (see the log)")
        out.append(f"  Skipped:   {len(self.skipped) + self.archived}")
        for reason, count in Counter(reason for _, reason in self.skipped).most_common():
            out.append(f"    - {count} x {reason}")
        if self.archived:
            out.append(f"    - {self.archived} x already downloaded (in {ARCHIVE_FILENAME})")
        if self.still_pending:
            out.append(f"  Still to download: {self.still_pending}")
        if self.rate_limit_waits:
            out.append(f"  Waited for YouTube's rate limit {self.rate_limit_waits} time(s)")
        return out


def run_job(job: JobState, ytdlp_cmd: list[str], config: Config | None = None, cookies: str = "") -> int:
    """Download every pending item of ``job``, keeping its state file current."""
    destination = Path(job.destination)
    choices = job.choices
    total = len(job.items)
    if config is not None:
        _save_choices(config, destination, choices)  # so the next run looks in this folder
    try:
        job.output_folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create the folder {job.output_folder}: {exc.strerror or exc}")
        return EXIT_FAILURES

    summary = RunSummary()
    _skip_known(job, summary)
    extra_args = [*cookie_args(cookies), *rate_limit_args(job.is_batch)]

    pending = job.pending
    resuming = any(item.format_id for _, item in pending) or job.count(ItemStatus.DONE) > 0
    print(f"\n{'Resuming' if resuming else 'Downloading'} {len(pending)} of {total} item(s) "
          f"as {_describe(choices)}, speed: {choices.speed.label}")
    print(f"Folder: {job.output_folder}")
    if cookies:
        print(f"Using cookies from {cookies.title()}.")
    if summary.archived:
        print(f"Skipping {summary.archived} already downloaded (listed in {ARCHIVE_FILENAME}).")
    if job.is_batch and pending:
        print(f"Waiting {SLEEP_INTERVAL}-{MAX_SLEEP_INTERVAL} s between videos to avoid YouTube's rate limits.")
    if pending:
        print("Press P to pause, R to resume, Ctrl+C to stop (partial downloads are kept).\n")
    _save_job_quietly(job)

    backoff = Backoff()
    stopped: str | None = None  # "user", "network", "blocked" or "cookies"
    try:
        with key_listener() as keys:
            for index, item in pending:
                outcome = _run_item(job, index, item, total, ytdlp_cmd, keys, summary, extra_args, backoff)
                if outcome in ("user", "network", "blocked", "cookies"):
                    stopped = outcome
                    break
    except KeyboardInterrupt:
        stopped = "user"

    summary.still_pending = job.count(ItemStatus.PENDING)
    for line in summary.lines():
        print(line)
    print(f"Log: {destination / LOG_FILENAME}")
    _print_hints(summary, cookies, ytdlp_cmd)

    if job.is_finished:
        try:
            delete_job(destination)
        except OSError:
            pass
        return EXIT_OK if not summary.failed else EXIT_FAILURES

    _save_job_quietly(job)
    if stopped == "user":
        print("\nStopped. Partial downloads (.part files) were kept.")
    elif stopped == "network":
        print("\nStopped because of a network problem. Partial downloads (.part files) were kept.")
    elif stopped == "blocked":
        _print_blocked_help(backoff, ytdlp_cmd)
    elif stopped == "cookies":
        print(f"\nStopped: the cookies from {browser_name(cookies)} could not be used.")
        for line in cookie_advice(cookies, summary.cookie_error):
            print(f"  {line}")
        if config is not None:
            _remember_cookies(config, cookies, "")  # next run offers to sign in again
    print_resume_help(destination)
    if stopped == "user":
        return EXIT_CANCELLED
    return EXIT_BLOCKED if stopped == "blocked" else EXIT_FAILURES


def _skip_known(job: JobState, summary: RunSummary) -> None:
    """Mark items that need no download: already archived, or known to be unavailable."""
    destination = Path(job.destination)
    try:
        archived = read_archive(destination / ARCHIVE_FILENAME)
    except OSError as exc:
        print(f"Warning: could not read {ARCHIVE_FILENAME} ({exc.strerror or exc}); nothing will be skipped.")
        archived = set()
    for _, item in job.pending:
        if item.video_id and item.video_id in archived:
            item.status = ItemStatus.SKIPPED
            summary.archived += 1
        elif item.title in _PLACEHOLDER_TITLES:
            reason = _PLACEHOLDER_TITLES[item.title]
            item.status = ItemStatus.SKIPPED
            result = ItemResult(item.url, item.title, item.channel or "", "skipped", error=reason, skip_reason=reason)
            summary.add(result)
            _write_log(destination, result, job.choices)


def _run_item(
    job: JobState,
    index: int,
    item: JobItem,
    total: int,
    ytdlp_cmd: list[str],
    keys: KeySource,
    summary: RunSummary,
    extra_args: Sequence[str] = (),
    backoff: Backoff | None = None,
) -> str:
    """Download one job item and update the job.

    Ordinary failures are retried a few times. When YouTube throttles us the
    whole batch waits (1, 5, then 15 minutes) and retries the same video.

    Returns success / failed / skipped / partial / user / network / blocked / cookies.
    """
    destination = Path(job.destination)
    backoff = backoff or Backoff()
    print(f"[{index}/{total}] {item.title}")

    def remember_format(format_id: str) -> None:
        item.format_id = format_id
        _save_job_quietly(job)

    attempt = 1
    while True:
        printer = ProgressPrinter(index, total)
        if job.is_batch:
            printer.status("short pause before this video (rate limiting)...")
        try:
            result = download_item(
                item.to_entry(), job.choices, job.output_folder, ytdlp_cmd,
                on_progress=printer.update, on_status=printer.status,
                keys=keys, pinned_format=item.format_id, on_format=remember_format,
                filename_prefix=job.filename_prefix(index), archive=destination / ARCHIVE_FILENAME,
                extra_args=extra_args,
            )
        finally:
            printer.finish()
        if result.cancelled:
            return "user"

        if result.rate_limited:
            delay = backoff.next_delay()
            if delay is None:
                print(f"  BLOCKED  {result.error}")
                return "blocked"
            summary.rate_limit_waits += 1
            print(f"  YouTube is limiting requests: {result.error}")
            print(f"  Pausing the whole batch for {delay // 60} minute(s), then trying this video again "
                  f"(wait {backoff.blocks} of {len(backoff.schedule)}).")
            _backoff_wait(delay)
            continue
        backoff.reset()

        if result.cookie_error:
            print(f"  COOKIE PROBLEM  {result.error}")
            summary.cookie_error = result.error
            return "cookies"
        # Unavailable videos are skipped at once; anything else gets retried.
        if result.status in ("success", "skipped") or attempt >= MAX_ATTEMPTS:
            break
        delay = RETRY_DELAY_SECONDS * attempt
        print(f"  Attempt {attempt} of {MAX_ATTEMPTS} failed: {result.error}")
        print(f"  Retrying in {delay} s...")
        _retry_wait(delay)
        attempt += 1

    if result.extractor_error:
        summary.extractor_errors += 1
    if result.status == "success":
        item.status = ItemStatus.DONE
        outcome = "success"
    elif result.status == "skipped":
        item.status = ItemStatus.SKIPPED
        outcome = "skipped"
    elif result.network_error:
        print(f"  NETWORK PROBLEM  {result.error}")
        return "network"
    elif partial_files(job.output_folder, item.video_id):
        # Started but did not finish: keep it pending so it resumes next time.
        print(f"  INTERRUPTED  {result.error}  (partial download kept for resuming)")
        _save_job_quietly(job)
        return "partial"
    else:
        item.status = ItemStatus.FAILED
        outcome = "failed"
    summary.add(result)
    _report(result)
    if result.status == "failed" and (hint := friendly_hint(result.error)):
        print(f"  -> {hint}")
    if result.skip_reason != ALREADY_ARCHIVED:
        _write_log(destination, result, job.choices)
    _save_job_quietly(job)
    return outcome


def _retry_wait(seconds: float) -> None:
    time.sleep(seconds)


def _backoff_wait(seconds: int) -> None:
    """Wait out a rate limit, showing a countdown. Ctrl+C stops (progress is saved)."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        sys.stdout.write(f"\r  Waiting {format_wait(int(left + 0.999))} before trying again "
                         "(Ctrl+C stops and saves progress)... ")
        sys.stdout.flush()
        time.sleep(min(1.0, left))
    sys.stdout.write("\r" + " " * 78 + "\r")
    sys.stdout.flush()


def _print_blocked_help(backoff: Backoff, ytdlp_cmd: list[str]) -> None:
    minutes = " + ".join(str(s // 60) for s in backoff.schedule)
    print(f"\nYouTube is still blocking downloads after waiting {minutes} minutes.")
    print("This is a temporary block on your connection, not a problem with the videos.")
    print("Your progress is saved. You can:")
    print('  - Wait an hour or two, then run ytgrab again and choose "Resume it".')
    print("  - Run ytgrab again and pick your browser at step 2 (cookies). Being signed in")
    print("    often gets past the \"confirm you're not a bot\" check.")
    print(f"  - Make sure yt-dlp is up to date: {manual_update_hint(ytdlp_cmd)}")
    print(f"Finished videos are listed in {ARCHIVE_FILENAME}, so they are never downloaded")
    print("again - even if you start the same playlist or channel from scratch.")


def cookie_advice(browser: str, error: str) -> list[str]:
    """What to do when a browser's cookies cannot be read, based on the error."""
    name = browser.title()
    lowered = (error or "").lower()
    if "could not find" in lowered:
        lines = [
            f"ytgrab could not find {name}'s cookies. Is {name} installed, and have you opened it",
            "and signed in to YouTube in it at least once?",
        ]
    elif "decrypt" in lowered or "dpapi" in lowered:
        lines = [
            f"{name} encrypts its cookies in a way yt-dlp cannot read on this PC (common with",
            "recent Chrome and Edge). Firefox usually works.",
        ]
    else:
        lines = [
            f"{name} may be locking its cookie file. Close {name} completely (check the system",
            "tray) and try again.",
        ]
    others = "another browser" if browser == "firefox" else "Firefox"
    lines.append(f'Or choose {others}, or "No cookies", at step 2 when you run ytgrab again.')
    return lines


def _print_hints(summary: RunSummary, cookies: str, ytdlp_cmd: list[str]) -> None:
    if summary.extractor_errors:
        print(f"\nTip: {summary.extractor_errors} error(s) look like yt-dlp is out of date for YouTube's")
        print(f"current site. Update it and try again: {manual_update_hint(ytdlp_cmd)}")
    if summary.needs_sign_in and not cookies:
        print(f"\nTip: {summary.needs_sign_in} video(s) need a signed-in account. If your own account may")
        print("watch them, run ytgrab again and pick your browser at step 2 (cookies).")


def print_resume_help(destination: Path) -> None:
    print(f"\nUnfinished job saved to: {state_path(destination)}")
    print("To resume, run ytgrab again:")
    print("    python -m ytgrab")
    print('and choose "Resume it". If you are asked for a folder first, enter:')
    print(f"    {destination}")


def _save_job_quietly(job: JobState) -> None:
    try:
        save_job(job)
    except OSError as exc:
        print(f"  Warning: could not save the job state ({exc.strerror or exc}); it may not be resumable.")


def _describe(choices: DownloadChoices) -> str:
    if choices.mode is Mode.AUDIO:
        return choices.quality_label
    subs = f", {choices.sub_lang} subtitles" if choices.wants_subtitles else ""
    return f"video up to {choices.quality_label}{subs}"


def _same_folder(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except (OSError, ValueError):
        return False


def _report(result: ItemResult) -> None:
    if result.status == "success":
        size = f" ({human_size(result.filesize)})" if result.filesize is not None else ""
        print(f"  OK  {result.filepath}{size}")
    elif result.status == "skipped":
        print(f"  SKIPPED  {result.skip_reason}")
    else:
        print(f"  FAILED  {result.error}")


def _write_log(destination: Path, result: ItemResult, choices: DownloadChoices) -> None:
    if result.status == "skipped" and result.skip_reason and not result.error.startswith(result.skip_reason):
        # Lead with the short reason; keep yt-dlp's message for detail.
        result.error = f"{result.skip_reason}: {result.error}" if result.error else result.skip_reason
    try:
        append_log(destination, log_row(result, choices))
    except OSError as exc:
        # Most often the CSV is open in Excel, which locks it on Windows.
        print(f"  Warning: could not write to {LOG_FILENAME} ({exc.strerror or exc}). Is it open in another program?")


def _save_choices(
    config: Config,
    destination: Path,
    choices: DownloadChoices,
    single_video: SingleVideoFolder | None = None,
    remember_subtitles: bool = False,
) -> None:
    config.destination = str(destination)
    config.mode = choices.mode.value
    config.audio_format = choices.audio_format.value
    if choices.mode is Mode.VIDEO:
        config.quality = choices.quality
    config.speed = choices.speed.value
    config.fragments = choices.fragments
    if remember_subtitles:
        config.subtitles = choices.subtitles.value
        config.sub_lang = choices.sub_lang
    if single_video is not None:
        config.single_video_folder = single_video.value
    _save_config_quietly(config)


def _save_config_quietly(config: Config) -> None:
    try:
        save_config(config)
    except OSError as exc:
        print(f"  Warning: could not save your choices as defaults: {exc.strerror or exc}")


def _save_crash_report(exc: BaseException) -> Path | None:
    try:
        path = config_dir() / "error.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"--- {datetime.now().isoformat(timespec='seconds')} ytgrab {__version__}\n")
            handle.write("".join(traceback.format_exception(exc)))
        return path
    except OSError:
        return None


E = TypeVar("E", bound=Enum)


def _enum_or_none(enum_cls: type[E], value: object) -> E | None:
    try:
        return enum_cls(value)
    except ValueError:
        return None


def _make_console_safe() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
