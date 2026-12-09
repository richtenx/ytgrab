"""Startup checks for the external programs ytgrab depends on."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

Which = Callable[[str], "str | None"]


@dataclass
class DependencyReport:
    ytdlp_cmd: list[str] | None  # command prefix used to run yt-dlp
    ffmpeg_path: str | None
    js_runtime: str | None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.ytdlp_cmd is not None and self.ffmpeg_path is not None


def _install_hint(tool: str, platform: str) -> str:
    if platform == "win32":
        hints = {
            "yt-dlp": "winget install yt-dlp.yt-dlp",
            "ffmpeg": "winget install Gyan.FFmpeg",
            "deno": "winget install DenoLand.Deno",
        }
        tail = "Then close and reopen PowerShell so the new PATH is picked up."
    elif platform == "darwin":
        hints = {"yt-dlp": "brew install yt-dlp", "ffmpeg": "brew install ffmpeg", "deno": "brew install deno"}
        tail = ""
    else:
        hints = {
            "yt-dlp": "python3 -m pip install -U yt-dlp",
            "ffmpeg": "sudo apt install ffmpeg   (or your distro's package manager)",
            "deno": "see https://deno.com",
        }
        tail = ""
    return f"  {hints[tool]}" + (f"\n  {tail}" if tail else "")


def find_ytdlp(which: Which = shutil.which) -> list[str] | None:
    """Return the command prefix for yt-dlp: the executable, or ``python -m yt_dlp``."""
    exe = which("yt-dlp")
    if exe:
        return [exe]
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    return None


def check_dependencies(which: Which = shutil.which, platform: str | None = None) -> DependencyReport:
    platform = platform or sys.platform
    ytdlp_cmd = find_ytdlp(which)
    ffmpeg = which("ffmpeg")
    js_runtime = which("deno") or which("node") or which("bun")
    report = DependencyReport(ytdlp_cmd, ffmpeg, js_runtime)
    if ytdlp_cmd is None:
        report.problems.append("yt-dlp was not found. Install it with:\n" + _install_hint("yt-dlp", platform))
    if ffmpeg is None:
        report.problems.append(
            "ffmpeg was not found (needed to merge video+audio and convert audio). Install it with:\n"
            + _install_hint("ffmpeg", platform)
        )
    return report


def js_runtime_warning(platform: str | None = None) -> str:
    return (
        "Note: no JavaScript runtime (Deno) found. Current yt-dlp versions need one for\n"
        "full YouTube support; downloads may fail or offer fewer formats. Install with:\n"
        + _install_hint("deno", platform or sys.platform)
    )


UPDATE_AFTER_DAYS = 30  # YouTube changes often; older yt-dlp versions start failing


def version_date(version: str | None) -> date | None:
    """yt-dlp versions are release dates: "2026.12.06" (nightlies add ".123456")."""
    match = re.match(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})", (version or "").strip())
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def version_age_days(version: str | None, today: date | None = None) -> int | None:
    released = version_date(version)
    if released is None:
        return None
    return max(0, ((today or date.today()) - released).days)


def update_ytdlp(ytdlp_cmd: list[str], run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> tuple[bool, str]:
    """Run ``yt-dlp -U``. Returns (succeeded, what yt-dlp printed)."""
    try:
        result = run(
            [*ytdlp_cmd, "-U"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Could not run the update: {exc}"
    output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
    return result.returncode == 0, output


def manual_update_hint(ytdlp_cmd: list[str], platform: str | None = None) -> str:
    """How to update yt-dlp by hand, matching how it was installed."""
    if len(ytdlp_cmd) > 1 and ytdlp_cmd[1:] == ["-m", "yt_dlp"]:
        return "python -m pip install -U yt-dlp"
    if (platform or sys.platform) == "win32":
        return "yt-dlp -U   (or: winget upgrade yt-dlp.yt-dlp)"
    return "yt-dlp -U   (or update it with the package manager you installed it with)"


def ytdlp_version(ytdlp_cmd: list[str]) -> str | None:
    try:
        result = subprocess.run(
            [*ytdlp_cmd, "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None
