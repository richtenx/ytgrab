"""Check that yt-dlp can read a browser's cookies and that they hold a YouTube sign-in.

This only lets yt-dlp use the user's own signed-in session, for videos their
own account may watch. It never asks for or stores a password, and it does
not get around DRM or any restriction on the account.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from ytgrab.browsers import browser_name, is_browser_running
from ytgrab.ytdlp import COMMON_ARGS, clean_error, subprocess_env

# yt-dlp treats the account as signed in when one of these is present
# (they are what it builds YouTube's SAPISIDHASH login header from).
LOGIN_COOKIES = frozenset({"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"})
CHECK_TIMEOUT = 120  # seconds; reading a big cookie database takes a few at most

_CHROMIUM = {"chrome", "edge", "brave", "opera", "vivaldi", "chromium"}


class CookieStatus(Enum):
    OK = "ok"
    NOT_SIGNED_IN = "not signed in"
    BROWSER_OPEN = "browser open"
    CANNOT_DECRYPT = "cannot decrypt"
    NOT_FOUND = "not found"
    UNCONFIRMED = "unconfirmed"  # read, but the sign-in could not be checked
    FAILED = "failed"


@dataclass(frozen=True)
class CookieCheck:
    browser: str
    status: CookieStatus
    message: str  # plain English, ready to print
    detail: str = ""  # yt-dlp's own words, for the curious

    @property
    def ok(self) -> bool:
        return self.status is CookieStatus.OK


def check_command(ytdlp_cmd: list[str], browser: str, jar: str | Path) -> list[str]:
    """yt-dlp reads the browser's cookies and saves them to ``jar``.

    No URL is given on purpose: yt-dlp loads the cookies, writes the jar and
    then stops with "You must provide at least one URL". Nothing goes over
    the network.
    """
    return [*ytdlp_cmd, *COMMON_ARGS, "--cookies-from-browser", browser, "--cookies", str(jar)]


def youtube_login_cookies(jar_text: str, now: float | None = None) -> set[str]:
    """Names of unexpired YouTube login cookies in a Netscape cookie file.

    Only names and domains are looked at; cookie values are never kept.
    """
    now = time.time() if now is None else now
    found: set[str] = set()
    for line in jar_text.splitlines():
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, expiry, name = parts[0].lower(), parts[4], parts[5]
        if name not in LOGIN_COOKIES or not (domain == "youtube.com" or domain.endswith(".youtube.com")):
            continue
        try:
            expires = int(expiry or 0)
        except ValueError:
            continue
        if expires == 0 or expires > now:  # 0 = session cookie
            found.add(name)
    return found


def check_cookies(
    browser: str,
    ytdlp_cmd: list[str],
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    running: Callable[[str], bool | None] = is_browser_running,
    timeout: float = CHECK_TIMEOUT,
) -> CookieCheck:
    """Can yt-dlp read ``browser``'s cookies, and is the user signed in to YouTube there?"""
    with tempfile.TemporaryDirectory(prefix="ytgrab-cookies-", ignore_cleanup_errors=True) as tmp:
        jar = Path(tmp) / "cookies.txt"
        try:
            result = run(
                check_command(ytdlp_cmd, browser, jar),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, env=subprocess_env(),
            )
            output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        except subprocess.TimeoutExpired:
            return _result(browser, CookieStatus.FAILED, running, "reading the cookies took too long")
        except OSError as exc:
            return _result(browser, CookieStatus.FAILED, running, f"could not run yt-dlp: {exc}")
        try:
            # Read what we need and delete the file at once: it holds the
            # browser's cookies for every site.
            jar_text = jar.read_text(encoding="utf-8", errors="replace") if jar.is_file() else None
        except OSError:
            jar_text = None
        finally:
            try:
                os.remove(jar)
            except OSError:
                pass
    return diagnose(browser, output, jar_text, running)


def diagnose(
    browser: str,
    output: str,
    jar_text: str | None,
    running: Callable[[str], bool | None] = is_browser_running,
) -> CookieCheck:
    """Turn yt-dlp's output and the saved cookies into a plain-English result."""
    lowered = output.lower()
    detail = _error_lines(output)
    if "could not find" in lowered and "cookies database" in lowered:
        return _result(browser, CookieStatus.NOT_FOUND, running, detail)
    if "could not copy" in lowered or "database is locked" in lowered or "permission denied" in lowered:
        return _result(browser, CookieStatus.BROWSER_OPEN, running, detail)
    decrypt_problem = any(word in lowered for word in ("decrypt", "dpapi", "app-bound", "v20"))
    if jar_text is None:
        if decrypt_problem:
            return _result(browser, CookieStatus.CANNOT_DECRYPT, running, detail)
        if "extracted" in lowered and "cookies" in lowered:
            return _result(browser, CookieStatus.UNCONFIRMED, running, detail)
        return _result(browser, CookieStatus.FAILED, running, detail or "yt-dlp gave no cookies")
    if youtube_login_cookies(jar_text):
        return _result(browser, CookieStatus.OK, running, detail)
    if decrypt_problem:
        return _result(browser, CookieStatus.CANNOT_DECRYPT, running, detail)
    if running(browser):
        # A fresh sign-in may not be written to disk until the browser closes.
        return _result(browser, CookieStatus.BROWSER_OPEN, running, detail)
    return _result(browser, CookieStatus.NOT_SIGNED_IN, running, detail)


def _result(browser: str, status: CookieStatus, running: Callable[[str], bool | None], detail: str) -> CookieCheck:
    name = browser_name(browser)
    if status is CookieStatus.OK:
        message = f"{name}'s cookies can be read and you are signed in to YouTube."
    elif status is CookieStatus.NOT_SIGNED_IN:
        message = (f"{name}'s cookies can be read, but you are not signed in to YouTube there. "
                   f"Sign in at youtube.com in {name}, close {name}, and try again.")
    elif status is CookieStatus.BROWSER_OPEN:
        message = (f"{name} still seems to be open, so its cookies are locked or not saved yet. "
                   f"Close {name} completely, including its icon in the system tray (bottom right), and try again.")
        if browser == "edge":
            message += (" Edge keeps running in the background: in Edge's Settings > System and performance, "
                        "turn off \"Startup boost\" and \"Continue running background extensions and apps\".")
    elif status is CookieStatus.CANNOT_DECRYPT:
        message = (f"{name}'s cookies can't be decrypted on this PC (newer versions of Chrome-based browsers "
                   "protect them so other programs can't read them). Try Firefox instead.")
    elif status is CookieStatus.NOT_FOUND:
        message = (f"No {name} cookies were found. Is {name} installed, and have you opened it and signed in "
                   "to YouTube at least once?")
    elif status is CookieStatus.UNCONFIRMED:
        message = (f"{name}'s cookies can be read, but ytgrab could not check whether you are signed in "
                   "(this yt-dlp version did not save them for checking).")
    else:
        message = f"The cookie check did not work: {detail}"
        if browser in _CHROMIUM and running(browser):
            message += f" {name} is still running; close it completely and try again."
    return CookieCheck(browser, status, message, detail)


def _error_lines(output: str) -> str:
    lines = [line for line in output.splitlines() if line.startswith(("ERROR:", "WARNING:"))]
    # The "provide at least one URL" usage error is expected: no URL is passed on purpose.
    lines = [line for line in lines if "at least one URL" not in line]
    return clean_error("\n".join(lines)) if lines else ""
