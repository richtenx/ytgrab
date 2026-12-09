"""Find and open a specific web browser, and tell whether it is running.

Used by the cookies setup: the user signs in to YouTube in the browser
themselves. ytgrab never asks for, sees or stores a password.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any, Callable, Iterable

YOUTUBE_URL = "https://www.youtube.com"


@dataclass(frozen=True)
class BrowserInfo:
    name: str  # what people call it, e.g. "Firefox"
    exe_names: tuple[str, ...]  # Windows program file names
    windows_paths: tuple[str, ...]  # standard install locations, as "<ENV VAR>\\rest"
    path_hint: str = ""  # must appear in the path (tells Chromium's chrome.exe from Chrome's)
    path_exclude: str = ""  # must not appear in the path
    web_names: tuple[str, ...] = ()  # names the webbrowser module / PATH may know
    mac_app: str = ""


_PF = ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")
_LOCAL = ("LOCALAPPDATA",)


def _paths(bases: Iterable[str], rest: str) -> tuple[str, ...]:
    return tuple(f"{base}\\{rest}" for base in bases)


BROWSERS: dict[str, BrowserInfo] = {
    "firefox": BrowserInfo(
        "Firefox", ("firefox.exe",),
        _paths(_PF + _LOCAL, "Mozilla Firefox\\firefox.exe"),
        web_names=("firefox",), mac_app="Firefox",
    ),
    "chrome": BrowserInfo(
        "Chrome", ("chrome.exe",),
        _paths(_PF + _LOCAL, "Google\\Chrome\\Application\\chrome.exe"),
        path_exclude="chromium", web_names=("chrome", "google-chrome"), mac_app="Google Chrome",
    ),
    "edge": BrowserInfo(
        "Edge", ("msedge.exe",),
        _paths(_PF, "Microsoft\\Edge\\Application\\msedge.exe"),
        web_names=("microsoft-edge", "msedge"), mac_app="Microsoft Edge",
    ),
    "brave": BrowserInfo(
        "Brave", ("brave.exe",),
        _paths(_PF + _LOCAL, "BraveSoftware\\Brave-Browser\\Application\\brave.exe"),
        web_names=("brave", "brave-browser"), mac_app="Brave Browser",
    ),
    "opera": BrowserInfo(
        "Opera", ("opera.exe", "launcher.exe"),
        _paths(_LOCAL, "Programs\\Opera\\opera.exe") + _paths(_PF, "Opera\\opera.exe"),
        path_hint="opera", path_exclude="opera gx", web_names=("opera",), mac_app="Opera",
    ),
    "vivaldi": BrowserInfo(
        "Vivaldi", ("vivaldi.exe",),
        _paths(_LOCAL + _PF, "Vivaldi\\Application\\vivaldi.exe"),
        web_names=("vivaldi",), mac_app="Vivaldi",
    ),
    "chromium": BrowserInfo(
        "Chromium", ("chrome.exe", "chromium.exe"),
        _paths(_LOCAL + _PF, "Chromium\\Application\\chrome.exe"),
        path_hint="chromium", web_names=("chromium", "chromium-browser"), mac_app="Chromium",
    ),
}


def browser_name(browser: str) -> str:
    info = BROWSERS.get(browser)
    return info.name if info else browser.title()


def _matches(info: BrowserInfo, path: str) -> bool:
    lowered = path.lower()
    return (
        PureWindowsPath(path).name.lower() in info.exe_names
        and (not info.path_hint or info.path_hint in lowered)
        and (not info.path_exclude or info.path_exclude not in lowered)
    )


def standard_paths(browser: str, env: dict[str, str] | None = None) -> list[str]:
    """The usual install locations of ``browser`` on Windows, with variables filled in."""
    # Windows variable names ignore case, and os.environ stores them upper-case.
    upper = {key.upper(): value for key, value in (os.environ if env is None else env).items()}
    found: list[str] = []
    for pattern in BROWSERS[browser].windows_paths:
        var, _, rest = pattern.partition("\\")
        base = upper.get(var.upper())
        if base:
            path = str(PureWindowsPath(base) / rest)
            if path not in found:
                found.append(path)
    return found


def exe_from_command(command: str) -> str:
    """The program path in a registry command such as '"C:\\x\\firefox.exe" -osint -url "%1"'."""
    command = command.strip()
    if command.startswith('"'):
        return command[1:].split('"', 1)[0]
    lowered = command.lower()
    end = lowered.find(".exe")
    return command[: end + 4] if end >= 0 else command.split(" ", 1)[0]


def registry_paths(browser: str, winreg: Any = None) -> list[str]:
    """Program paths the Windows registry gives for ``browser``.

    Looks at "App Paths" (how Windows finds firefox.exe, msedge.exe...) and
    at the "StartMenuInternet" list of installed browsers, for the current
    user and the whole machine, in both the 64-bit and 32-bit views.
    """
    if winreg is None:
        try:
            import winreg as _winreg  # Windows only
        except ImportError:
            return []
        winreg = _winreg
    info = BROWSERS[browser]
    hives = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    views = (getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0))
    found: list[str] = []

    def add(path: str | None) -> None:
        if path:
            path = os.path.expandvars(exe_from_command(path))
            if _matches(info, path) and path not in found:
                found.append(path)

    def default_value(hive: Any, key: str, view: int) -> str | None:
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                value, _type = winreg.QueryValueEx(handle, "")
                return value if isinstance(value, str) else None
        except OSError:
            return None

    for hive in hives:
        for view in views:
            for exe in info.exe_names:
                add(default_value(hive, f"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\{exe}", view))
            try:
                with winreg.OpenKey(hive, "SOFTWARE\\Clients\\StartMenuInternet", 0,
                                    winreg.KEY_READ | view) as clients:
                    index = 0
                    while True:
                        try:
                            name = winreg.EnumKey(clients, index)
                        except OSError:
                            break
                        index += 1
                        add(default_value(hive, f"SOFTWARE\\Clients\\StartMenuInternet\\{name}\\shell\\open\\command", view))
            except OSError:
                pass
    return found


def find_browser(
    browser: str,
    *,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    exists: Callable[[str], bool] = os.path.isfile,
    registry: Callable[[str], list[str]] = registry_paths,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Full path of the browser's program, or None if it isn't installed where we can see it."""
    if browser not in BROWSERS:
        return None
    platform = platform or sys.platform
    if platform == "win32":
        candidates = standard_paths(browser, env) + registry(browser)
    else:
        candidates = []
    for path in candidates:
        if exists(path):
            return path
    if platform != "darwin":
        for name in BROWSERS[browser].web_names + BROWSERS[browser].exe_names:
            path = which(name)
            if path and (platform != "win32" or _matches(BROWSERS[browser], path)):
                return path
    return None


def open_browser(
    browser: str,
    url: str = YOUTUBE_URL,
    *,
    platform: str | None = None,
    finder: Callable[[str], str | None] = find_browser,
    popen: Callable[..., Any] = subprocess.Popen,
    run: Callable[..., Any] = subprocess.run,
    web: Any = webbrowser,
) -> bool:
    """Open ``url`` in that specific browser (never just the default one).

    Returns False if the browser could not be found or started.
    """
    if browser not in BROWSERS:
        return False
    platform = platform or sys.platform
    info = BROWSERS[browser]
    if platform == "darwin":
        try:
            return run(["open", "-a", info.mac_app, url], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    path = finder(browser)
    if path:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
        }
        if platform == "win32":
            # Detached, so closing ytgrab or pressing Ctrl+C doesn't close the browser.
            kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            )
        else:
            kwargs["start_new_session"] = True
        try:
            popen([path, url], **kwargs)
            return True
        except OSError:
            pass
    # Last resort: browsers the webbrowser module knows by name (never the default browser).
    for name in info.web_names:
        try:
            if web.get(name).open(url):
                return True
        except Exception:  # webbrowser.Error, or a broken registration
            continue
    return False


def is_browser_running(
    browser: str,
    *,
    platform: str | None = None,
    run: Callable[..., Any] = subprocess.run,
) -> bool | None:
    """True/False on Windows (via tasklist); None if it can't be told."""
    if (platform or sys.platform) != "win32" or browser not in BROWSERS:
        return None
    for exe in BROWSERS[browser].exe_names:
        if exe == "launcher.exe":
            continue
        try:
            result = run(
                ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH", "/FO", "CSV"],
                capture_output=True, text=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if any(line.strip().lower().startswith(f'"{exe}"') for line in (result.stdout or "").splitlines()):
            return True
    return False
