"""Rate-limit backoff, cookies, concurrent fragments and yt-dlp updates (no network)."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from ytgrab import cli
from ytgrab.config import Config, load_config, save_config
from ytgrab.cookies import CookieCheck, CookieStatus
from ytgrab.deps import manual_update_hint, update_ytdlp, version_age_days, version_date
from ytgrab.downloader import ItemResult, build_command, download_item
from ytgrab.formats import (
    COOKIE_BROWSERS,
    MAX_FRAGMENTS,
    DownloadChoices,
    Mode,
    cookie_args,
    fragment_args,
    rate_limit_args,
    validate_browser,
)
from ytgrab.jobstate import ItemStatus, JobState, load_job
from ytgrab.keys import NoKeys
from ytgrab.organize import SourceKind
from ytgrab.ratelimit import BACKOFF_SCHEDULE, Backoff, format_wait
from ytgrab.resolver import Entry, Resolved, resolve
from ytgrab.ytdlp import friendly_hint, is_cookie_error, is_extractor_error, is_rate_limited, unavailable_reason


class BackoffTests(unittest.TestCase):
    def test_schedule_is_1_5_15_minutes(self) -> None:
        self.assertEqual(BACKOFF_SCHEDULE, (60, 300, 900))

    def test_delays_then_gives_up(self) -> None:
        b = Backoff()
        self.assertEqual([b.next_delay(), b.next_delay(), b.next_delay()], [60, 300, 900])
        self.assertFalse(b.exhausted)
        self.assertIsNone(b.next_delay())
        self.assertTrue(b.exhausted)
        self.assertEqual(b.total_waited, 1260)

    def test_reset_starts_again_at_one_minute(self) -> None:
        b = Backoff()
        b.next_delay()
        b.next_delay()
        b.reset()
        self.assertEqual(b.next_delay(), 60)

    def test_custom_and_invalid_schedules(self) -> None:
        b = Backoff((1, 2))
        self.assertEqual([b.next_delay(), b.next_delay(), b.next_delay()], [1, 2, None])
        for bad in ((), (0,), (5, -1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Backoff(bad)

    def test_format_wait(self) -> None:
        self.assertEqual(format_wait(900), "15:00")
        self.assertEqual(format_wait(61), "1:01")
        self.assertEqual(format_wait(-5), "0:00")


class ClassificationTests(unittest.TestCase):
    def test_rate_limit_messages(self) -> None:
        for message in [
            "ERROR: unable to download video data: HTTP Error 429: Too Many Requests",
            "ERROR: [youtube] abc: Sign in to confirm you're not a bot. Use --cookies-from-browser",
            "ERROR: [youtube] abc: Sign in to confirm you\u2019re not a bot",  # curly apostrophe
            "ERROR: [youtube] abc: Video unavailable. This content isn't available, try again later.",
            "WARNING: The current session has been rate-limited by YouTube for up to an hour",
        ]:
            with self.subTest(message=message[:50]):
                self.assertTrue(is_rate_limited(message))
        self.assertFalse(is_rate_limited("ERROR: [youtube] abc: Video unavailable"))
        self.assertFalse(is_rate_limited("ERROR: [youtube] abc: Sign in to confirm your age"))

    def test_cookie_messages(self) -> None:
        for message in [
            "ERROR: could not find firefox cookies database in 'C:\\Users\\me\\AppData\\Roaming'",
            "ERROR: Could not copy Chrome cookie database. See yt-dlp issue #7271",
            "ERROR: Failed to decrypt with DPAPI. See yt-dlp issue #10927",
        ]:
            with self.subTest(message=message[:50]):
                self.assertTrue(is_cookie_error(message))
        self.assertFalse(is_cookie_error("ERROR: HTTP Error 403: Forbidden"))

    def test_extractor_messages(self) -> None:
        self.assertTrue(is_extractor_error(
            "ERROR: [youtube] abc: Unable to extract initial player response; please report this issue"))
        self.assertTrue(is_extractor_error("ERROR: nsig extraction failed: Some formats may be missing"))
        self.assertFalse(is_extractor_error("ERROR: [youtube] abc: Private video"))

    def test_friendly_hints(self) -> None:
        self.assertIn("disk is full", friendly_hint("OSError: [Errno 28] No space left on device"))
        self.assertIn("disk is full", friendly_hint("There is not enough space on the disk"))
        self.assertIn("too long", friendly_hint("[WinError 206] The filename or extension is too long"))
        self.assertIn("refused access", friendly_hint("PermissionError: [WinError 5] Access is denied"))
        self.assertIsNone(friendly_hint("ERROR: something odd"))


class FakePopen:
    def __init__(self, lines: list[str], code: int) -> None:
        self.stdout = iter(line + "\n" for line in lines)
        self._code = code
        self.pid = 1

    def poll(self) -> int:
        return self._code

    def wait(self, timeout=None) -> int:
        return self._code


def _download(lines: list[str], code: int = 1, **kw) -> tuple[ItemResult, list[list[str]]]:
    commands: list[list[str]] = []
    result = download_item(
        Entry("https://youtu.be/aaaaaaaaaaa", "x", "aaaaaaaaaaa"), DownloadChoices(Mode.AUDIO), ".", ["yt-dlp"],
        popen=lambda cmd, **k: commands.append(cmd) or FakePopen(lines, code), **kw,
    )
    return result, commands


class DownloaderClassificationTests(unittest.TestCase):
    def test_block_worded_as_unavailable_is_a_block_not_a_skip(self) -> None:
        msg = "ERROR: [youtube] aaaaaaaaaaa: Video unavailable. This content isn't available, try again later."
        self.assertEqual(unavailable_reason(msg), "Unavailable")  # why order matters
        result, _ = _download([msg])
        self.assertTrue(result.rate_limited)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.skip_reason, "")

    def test_block_reported_in_an_earlier_warning(self) -> None:
        result, _ = _download([
            "WARNING: [youtube] aaaaaaaaaaa: Sign in to confirm you're not a bot",
            "ERROR: [youtube] aaaaaaaaaaa: Requested format is not available",
        ])
        self.assertTrue(result.rate_limited)

    def test_cookie_problem_is_flagged(self) -> None:
        result, _ = _download(["ERROR: could not find chrome cookies database in \"C:\\x\""])
        self.assertTrue(result.cookie_error)
        self.assertFalse(result.rate_limited)
        self.assertEqual(result.status, "failed")

    def test_extractor_error_is_flagged(self) -> None:
        result, _ = _download(["ERROR: [youtube] aaaaaaaaaaa: Unable to extract yt initial data"])
        self.assertTrue(result.extractor_error)

    def test_extra_args_reach_ytdlp(self) -> None:
        _, commands = _download([], code=0, extra_args=["--cookies-from-browser", "firefox"])
        cmd = commands[0]
        self.assertEqual(cmd[cmd.index("--cookies-from-browser") + 1], "firefox")
        self.assertEqual(cmd[-1], "https://youtu.be/aaaaaaaaaaa")  # URL stays last


class ArgumentTests(unittest.TestCase):
    def test_rate_limit_args_only_for_batches(self) -> None:
        self.assertEqual(rate_limit_args(False), [])
        self.assertEqual(rate_limit_args(True),
                         ["--sleep-interval", "3", "--max-sleep-interval", "10", "--sleep-requests", "1"])

    def test_fragments(self) -> None:
        self.assertEqual(MAX_FRAGMENTS, 4)
        self.assertEqual(fragment_args(1), [])  # one at a time by default
        self.assertEqual(fragment_args(4), ["-N", "4"])
        for bad in (0, 5, 16):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fragment_args(bad)
        for bad in (0, 5, True, "2"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                DownloadChoices(Mode.VIDEO, fragments=bad)
        cmd = build_command(["yt-dlp"], "u", DownloadChoices(Mode.VIDEO, fragments=3), ".")
        self.assertEqual(cmd[cmd.index("-N") + 1], "3")
        self.assertNotIn("-N", build_command(["yt-dlp"], "u", DownloadChoices(Mode.VIDEO), "."))


class CookieOptionTests(unittest.TestCase):
    def test_cookie_args(self) -> None:
        self.assertEqual(cookie_args(""), [])
        self.assertEqual(cookie_args("firefox"), ["--cookies-from-browser", "firefox"])
        self.assertEqual(cookie_args(" Edge "), ["--cookies-from-browser", "edge"])

    def test_only_known_browsers(self) -> None:
        self.assertIn("firefox", COOKIE_BROWSERS)
        for bad in ("netscape", "firefox:../../evil", "chrome --exec x", "all"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_browser(bad)

    def test_cookie_choice_saved_and_validated_in_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(Config(cookies_browser="firefox", fragments=3), path)
            loaded = load_config(path)
            self.assertEqual((loaded.cookies_browser, loaded.fragments), ("firefox", 3))
            path.write_text(json.dumps({"cookies_browser": "netscape", "fragments": 9}), encoding="utf-8")
            loaded = load_config(path)
            self.assertEqual((loaded.cookies_browser, loaded.fragments), ("", 1))

    def test_ask_cookies_saves_the_answer_as_default(self) -> None:
        config = Config()
        ok = CookieCheck("firefox", CookieStatus.OK, "fine")
        # "2" = Firefox, "n" = don't open it, "" = Enter after signing in.
        with mock.patch("builtins.input", side_effect=["2", "n", ""]), \
                mock.patch.object(cli, "check_cookies", return_value=ok), \
                mock.patch.object(cli, "save_config") as save, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.ask_cookies(config, ["yt-dlp"]), "firefox")
        self.assertEqual(config.cookies_browser, "firefox")
        save.assert_called_once()
        # Next time, Enter keeps Firefox.
        with mock.patch("builtins.input", return_value=""), mock.patch.object(cli, "check_cookies", return_value=ok), \
                mock.patch.object(cli, "save_config"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.ask_cookies(config, ["yt-dlp"]), "firefox")

    def test_resolve_uses_cookies(self) -> None:
        info = {"_type": "video", "id": "aaaaaaaaaaa", "title": "t", "channel": "c", "webpage_url": "u"}
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(info), ""))
        resolve("u", ["yt-dlp"], run=run, extra_args=cookie_args("firefox"))
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--cookies-from-browser") + 1], "firefox")

    def test_cookie_advice_matches_the_problem(self) -> None:
        self.assertIn("installed", " ".join(cli.cookie_advice("firefox", "could not find firefox cookies database")))
        self.assertIn("Firefox usually works", " ".join(cli.cookie_advice("chrome", "Failed to decrypt with DPAPI")))
        self.assertIn("Close Edge", " ".join(cli.cookie_advice("edge", "Could not copy Chrome cookie database")))


class BatchBackoffTests(unittest.TestCase):
    """cli.run_job with download_item mocked."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)
        self.waits: list[int] = []
        self.calls: list[dict] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _job(self, n: int = 3, kind: SourceKind = SourceKind.PLAYLIST) -> JobState:
        entries = [Entry(f"https://youtu.be/vid{i:08d}", f"V{i}", f"vid{i:08d}", "Ch") for i in range(n)]
        return JobState.new(Resolved(True, "PL", "Ch", entries), DownloadChoices(Mode.VIDEO, quality=720),
                            self.dest, subfolder="PL", numbered=True, kind=kind)

    def _run(self, job: JobState, script: dict[str, list[str]], cookies: str = "",
             wait=None) -> tuple[int, str]:
        """script: video id -> outcomes for successive attempts ("ok", "429", "cookie", "fail")."""

        def fake_download(entry, choices, folder, ytdlp_cmd, **kw):
            self.calls.append({"id": entry.video_id, **kw})
            seq = script.get(entry.video_id, ["ok"])
            kind = seq.pop(0) if len(seq) > 1 else seq[0]
            r = ItemResult(entry.url, entry.title, "Ch", "failed")
            if kind == "ok":
                r.status, r.filepath, r.filesize = "success", "f.mp4", 10
            elif kind == "429":
                r.rate_limited, r.error = True, "HTTP Error 429: Too Many Requests"
            elif kind == "cookie":
                r.cookie_error, r.error = True, "Failed to decrypt with DPAPI"
            else:
                r.error = "Conversion failed!"
            return r

        out = io.StringIO()
        with mock.patch.object(cli, "download_item", side_effect=fake_download), \
                mock.patch.object(cli, "key_listener", lambda: contextlib.nullcontext(NoKeys())), \
                mock.patch.object(cli, "_retry_wait", lambda s: None), \
                mock.patch.object(cli, "_backoff_wait", wait or self.waits.append), \
                contextlib.redirect_stdout(out):
            code = cli.run_job(job, ["yt-dlp"], cookies=cookies)
        return code, out.getvalue()

    def _ids(self) -> list[str]:
        return [c["id"] for c in self.calls]

    def test_block_pauses_batch_and_retries_same_video(self) -> None:
        job = self._job()
        code, output = self._run(job, {"vid00000000": ["429", "429", "ok"]})
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(self.waits, [60, 300])
        self.assertEqual(self._ids(), ["vid00000000"] * 3 + ["vid00000001", "vid00000002"])
        self.assertIn("Pausing the whole batch for 1 minute(s)", output)
        self.assertIn("Waited for YouTube's rate limit 2 time(s)", output)

    def test_backoff_resets_after_a_success(self) -> None:
        self._run(self._job(), {"vid00000000": ["429", "ok"], "vid00000001": ["429", "ok"]})
        self.assertEqual(self.waits, [60, 60])  # not 60, 300

    def test_blocks_are_not_ordinary_retries(self) -> None:
        # Blocks don't use up the 3 normal attempts.
        self._run(self._job(1), {"vid00000000": ["429", "429", "fail", "fail", "ok"]})
        self.assertEqual(len(self.calls), 5)

    def test_repeated_blocks_stop_cleanly_and_save_progress(self) -> None:
        job = self._job()
        code, output = self._run(job, {"vid00000001": ["429"]})
        self.assertEqual(code, cli.EXIT_BLOCKED)
        self.assertEqual(self.waits, [60, 300, 900])  # then gives up instead of failing the rest
        self.assertEqual(self._ids(), ["vid00000000"] + ["vid00000001"] * 4)  # video 3 never tried
        saved = load_job(self.dest)
        assert saved is not None
        self.assertEqual([i.status for i in saved.items], [ItemStatus.DONE, ItemStatus.PENDING, ItemStatus.PENDING])
        for text in ("still blocking", "Resume it", "step 2 (cookies)", "download_archive.txt", "yt-dlp -U"):
            self.assertIn(text, output)
        log = (self.dest / "download_log.csv").read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(log), 2)  # header + the one success; blocked videos are not "failed"

    def test_ctrl_c_during_the_wait_saves_progress(self) -> None:
        def interrupted(_seconds):
            raise KeyboardInterrupt

        code, output = self._run(self._job(), {"vid00000000": ["429"]}, wait=interrupted)
        self.assertEqual(code, cli.EXIT_CANCELLED)
        self.assertIsNotNone(load_job(self.dest))
        self.assertIn("python -m ytgrab", output)

    def test_rate_limit_delays_only_for_playlists_and_channels(self) -> None:
        self._run(self._job(1, SourceKind.CHANNEL), {})
        self.assertIn("--sleep-interval", self.calls[-1]["extra_args"])
        self.calls.clear()
        self._run(self._job(1, SourceKind.VIDEO), {})
        self.assertNotIn("--sleep-interval", self.calls[-1]["extra_args"])

    def test_cookies_are_passed_to_every_download(self) -> None:
        self._run(self._job(2), {}, cookies="firefox")
        for call in self.calls:
            args = call["extra_args"]
            self.assertEqual(args[args.index("--cookies-from-browser") + 1], "firefox")

    def test_cookie_problem_stops_batch_with_advice(self) -> None:
        code, output = self._run(self._job(), {"vid00000000": ["cookie"]}, cookies="chrome")
        self.assertEqual(code, cli.EXIT_FAILURES)
        self.assertEqual(len(self.calls), 1)  # not retried, not repeated for every video
        self.assertIn("Firefox usually works", output)
        self.assertIsNotNone(load_job(self.dest))

    def test_sign_in_hint_when_cookies_are_off(self) -> None:
        job = self._job(1)

        def members_only(entry, *a, **kw):
            return ItemResult(entry.url, "V", "Ch", "skipped", error="Join this channel", skip_reason="Members-only")

        out = io.StringIO()
        with mock.patch.object(cli, "download_item", side_effect=members_only), \
                mock.patch.object(cli, "key_listener", lambda: contextlib.nullcontext(NoKeys())), \
                contextlib.redirect_stdout(out):
            cli.run_job(job, ["yt-dlp"])
        self.assertIn("need a signed-in account", out.getvalue())


class UpdateTests(unittest.TestCase):
    def test_version_parsing(self) -> None:
        self.assertEqual(version_date("2026.12.06"), date(2026, 12, 6))
        self.assertEqual(version_date("2026.11.01.233016"), date(2026, 11, 1))  # nightly
        for bad in (None, "", "garbage", "2026.13.40"):
            with self.subTest(bad=bad):
                self.assertIsNone(version_date(bad))
        self.assertEqual(version_age_days("2026.10.01", today=date(2026, 12, 9)), 69)

    def test_update_command(self) -> None:
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "Updated yt-dlp to stable@2026.12.20", ""))
        ok, output = update_ytdlp(["yt-dlp"], run=run)
        self.assertTrue(ok)
        self.assertEqual(run.call_args.args[0], ["yt-dlp", "-U"])
        self.assertIn("Updated", output)

    def test_update_failure_and_missing_program(self) -> None:
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "ERROR: Unable to write"))
        self.assertEqual(update_ytdlp(["yt-dlp"], run=run), (False, "ERROR: Unable to write"))
        ok, output = update_ytdlp(["yt-dlp"], run=mock.Mock(side_effect=OSError("not found")))
        self.assertFalse(ok)
        self.assertIn("not found", output)

    def test_manual_hint_matches_install_type(self) -> None:
        self.assertIn("winget upgrade", manual_update_hint(["C:\\bin\\yt-dlp.exe"], "win32"))
        self.assertEqual(manual_update_hint(["python", "-m", "yt_dlp"]), "python -m pip install -U yt-dlp")

    def _offer(self, version: str, answer: str) -> tuple[mock.Mock, str]:
        out = io.StringIO()
        with mock.patch.object(cli, "update_ytdlp", return_value=(True, "Updated")) as upd, \
                mock.patch.object(cli, "ytdlp_version", return_value="2026.12.20"), \
                mock.patch.object(cli, "version_age_days", side_effect=lambda v: {"old": 45, "new": 3}[v]), \
                mock.patch("builtins.input", return_value=answer), contextlib.redirect_stdout(out):
            cli.offer_update(["yt-dlp"], version)
        return upd, out.getvalue()

    def test_old_version_offers_update(self) -> None:
        upd, output = self._offer("old", "")  # Enter = yes
        upd.assert_called_once()
        self.assertIn("45 days old", output)
        self.assertIn("now 2026.12.20", output)

    def test_declined_or_recent_version_does_not_update(self) -> None:
        upd, output = self._offer("old", "n")
        upd.assert_not_called()
        self.assertIn("update later", output)
        upd, output = self._offer("new", "")
        upd.assert_not_called()
        self.assertEqual(output, "")  # nothing to say for a recent version

    def test_extractor_errors_suggest_update_in_summary(self) -> None:
        s = cli.RunSummary(extractor_errors=2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._print_hints(s, "", ["yt-dlp"])
        self.assertIn("out of date", out.getvalue())
        self.assertIn("yt-dlp -U", out.getvalue())


if __name__ == "__main__":
    unittest.main()
