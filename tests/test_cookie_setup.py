"""Cookie setup: open the right browser, wait for sign-in, check the cookies.

Everything is mocked: no browser is launched and yt-dlp is never run.
"""

import contextlib
import io
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ytgrab import cli
from ytgrab.browsers import (
    YOUTUBE_URL,
    exe_from_command,
    find_browser,
    is_browser_running,
    open_browser,
    registry_paths,
    standard_paths,
)
from ytgrab.config import Config, load_config, save_config
from ytgrab.cookies import CookieCheck, CookieStatus, check_command, check_cookies, diagnose, youtube_login_cookies
from ytgrab.downloader import ItemResult
from ytgrab.formats import DownloadChoices, Mode
from ytgrab.jobstate import JobState
from ytgrab.keys import NoKeys
from ytgrab.organize import SourceKind
from ytgrab.resolver import Entry, Resolved

FUTURE = int(time.time()) + 30 * 86400
PAST = int(time.time()) - 86400


def _jar(*cookies: tuple[str, str, int]) -> str:
    """Netscape cookie file text; every value is SECRETVALUE."""
    lines = ["# Netscape HTTP Cookie File"]
    for domain, name, expiry in cookies:
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t{expiry}\t{name}\tSECRETVALUE")
    return "\n".join(lines) + "\n"


SIGNED_IN = _jar((".youtube.com", "SAPISID", FUTURE), (".youtube.com", "PREF", FUTURE))
SIGNED_OUT = _jar((".youtube.com", "PREF", FUTURE), (".youtube.com", "VISITOR_INFO1_LIVE", FUTURE))


class FakeKey:
    def __init__(self, path: str) -> None:
        self.path = path

    def __enter__(self) -> "FakeKey":
        return self

    def __exit__(self, *exc) -> bool:
        return False


class FakeWinreg:
    """Just enough of the winreg module: keys are "HIVE\\path"."""

    HKEY_CURRENT_USER = "HKCU"
    HKEY_LOCAL_MACHINE = "HKLM"
    KEY_READ = 1
    KEY_WOW64_64KEY = 0x100
    KEY_WOW64_32KEY = 0x200

    def __init__(self, values: dict[str, str], subkeys: dict[str, list[str]] | None = None) -> None:
        self.values = values
        self.subkeys = subkeys or {}

    def OpenKey(self, hive, path, reserved, access):  # noqa: N802 - winreg's names
        full = f"{hive}\\{path}"
        if full not in self.values and full not in self.subkeys:
            raise OSError("not found")
        return FakeKey(full)

    def QueryValueEx(self, key, name):  # noqa: N802
        if key.path not in self.values:
            raise OSError("no value")
        return self.values[key.path], 1

    def EnumKey(self, key, index):  # noqa: N802
        names = self.subkeys.get(key.path, [])
        if index >= len(names):
            raise OSError("no more")
        return names[index]


APP_PATHS = "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths"
CLIENTS = "SOFTWARE\\Clients\\StartMenuInternet"


class FindBrowserTests(unittest.TestCase):
    ENV = {"programfiles": "C:\\Program Files", "ProgramFiles(x86)": "C:\\Program Files (x86)",
           "LOCALAPPDATA": "C:\\Users\\me\\AppData\\Local"}

    def test_standard_paths_ignore_variable_case(self) -> None:
        self.assertEqual(standard_paths("firefox", self.ENV), [
            "C:\\Program Files\\Mozilla Firefox\\firefox.exe",
            "C:\\Program Files (x86)\\Mozilla Firefox\\firefox.exe",
            "C:\\Users\\me\\AppData\\Local\\Mozilla Firefox\\firefox.exe",
        ])
        self.assertEqual(standard_paths("edge", self.ENV)[1],
                         "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe")

    def test_standard_path_found(self) -> None:
        wanted = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"
        found = find_browser("edge", env=self.ENV, platform="win32", exists=lambda p: p == wanted,
                             registry=lambda b: [], which=lambda n: None)
        self.assertEqual(found, wanted)

    def test_registry_used_when_not_in_standard_place(self) -> None:
        custom = "D:\\Apps\\Firefox\\firefox.exe"
        found = find_browser("firefox", env=self.ENV, platform="win32", exists=lambda p: p == custom,
                             registry=lambda b: [custom], which=lambda n: None)
        self.assertEqual(found, custom)

    def test_path_fallback_and_not_found(self) -> None:
        found = find_browser("vivaldi", env=self.ENV, platform="win32", exists=lambda p: False,
                             registry=lambda b: [], which=lambda n: "C:\\bin\\vivaldi.exe" if n == "vivaldi" else None)
        self.assertEqual(found, "C:\\bin\\vivaldi.exe")
        self.assertIsNone(find_browser("brave", env=self.ENV, platform="win32", exists=lambda p: False,
                                       registry=lambda b: [], which=lambda n: None))
        self.assertIsNone(find_browser("netscape", platform="win32"))

    def test_chrome_on_path_is_not_taken_for_chromium(self) -> None:
        chrome = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
        self.assertIsNone(find_browser("chromium", env=self.ENV, platform="win32", exists=lambda p: False,
                                       registry=lambda b: [], which=lambda n: chrome))

    def test_registry_app_paths_and_start_menu(self) -> None:
        reg = FakeWinreg(
            {
                f"HKLM\\{APP_PATHS}\\firefox.exe": "C:\\Program Files\\Mozilla Firefox\\firefox.exe",
                f"HKCU\\{CLIENTS}\\Chromium.ABC\\shell\\open\\command":
                    '"C:\\Users\\me\\AppData\\Local\\Chromium\\Application\\chrome.exe" -- "%1"',
                f"HKLM\\{CLIENTS}\\Google Chrome\\shell\\open\\command":
                    '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --single-argument %1',
            },
            {f"HKCU\\{CLIENTS}": ["Chromium.ABC"], f"HKLM\\{CLIENTS}": ["Google Chrome"]},
        )
        self.assertEqual(registry_paths("firefox", reg), ["C:\\Program Files\\Mozilla Firefox\\firefox.exe"])
        self.assertEqual(registry_paths("chromium", reg), ["C:\\Users\\me\\AppData\\Local\\Chromium\\Application\\chrome.exe"])
        self.assertEqual(registry_paths("chrome", reg), ["C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"])
        self.assertEqual(registry_paths("opera", reg), [])

    def test_exe_from_command(self) -> None:
        self.assertEqual(exe_from_command('"C:\\A B\\firefox.exe" -osint -url "%1"'), "C:\\A B\\firefox.exe")
        self.assertEqual(exe_from_command("C:\\Apps\\brave.exe --x"), "C:\\Apps\\brave.exe")


class FakeWeb:
    """Stands in for the webbrowser module and records what was opened."""

    def __init__(self, known: dict[str, bool]) -> None:
        self.known = known
        self.opened: list[tuple[str, str]] = []

    def get(self, name: str):
        if name not in self.known:
            raise RuntimeError(f"could not locate runnable browser {name}")
        web = self

        class Controller:
            def open(self, url: str) -> bool:
                web.opened.append((name, url))
                return web.known[name]

        return Controller()

    def open(self, url: str) -> bool:  # the *default* browser: must never be used
        raise AssertionError("opened the default browser")


class OpenBrowserTests(unittest.TestCase):
    def test_opens_that_browser_detached(self) -> None:
        popen = mock.Mock()
        exe = "C:\\Program Files\\Mozilla Firefox\\firefox.exe"
        self.assertTrue(open_browser("firefox", platform="win32", finder=lambda b: exe, popen=popen, web=FakeWeb({})))
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [exe, YOUTUBE_URL])
        self.assertTrue(kwargs["creationflags"])  # detached: Ctrl+C in ytgrab leaves it open

    def test_webbrowser_module_fallback_by_name(self) -> None:
        web = FakeWeb({"firefox": True})
        self.assertTrue(open_browser("firefox", platform="win32", finder=lambda b: None, popen=mock.Mock(), web=web))
        self.assertEqual(web.opened, [("firefox", YOUTUBE_URL)])

    def test_failed_start_falls_back_then_reports_not_found(self) -> None:
        popen = mock.Mock(side_effect=OSError("bad exe"))
        self.assertFalse(open_browser("brave", platform="win32", finder=lambda b: "C:\\x\\brave.exe",
                                      popen=popen, web=FakeWeb({})))

    def test_never_opens_the_default_browser(self) -> None:
        self.assertFalse(open_browser("opera", platform="win32", finder=lambda b: None, popen=mock.Mock(),
                                      web=FakeWeb({})))
        self.assertFalse(open_browser("netscape", platform="win32", finder=lambda b: "x", popen=mock.Mock(),
                                      web=FakeWeb({})))

    def test_macos_uses_open_dash_a(self) -> None:
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        self.assertTrue(open_browser("chrome", platform="darwin", run=run))
        self.assertEqual(run.call_args.args[0], ["open", "-a", "Google Chrome", YOUTUBE_URL])

    def test_is_browser_running(self) -> None:
        running = subprocess.CompletedProcess([], 0, '"msedge.exe","1234","Console","1","150,000 K"\n')
        stopped = subprocess.CompletedProcess([], 0, "INFO: No tasks are running which match the specified criteria.\n")
        self.assertTrue(is_browser_running("edge", platform="win32", run=mock.Mock(return_value=running)))
        self.assertFalse(is_browser_running("edge", platform="win32", run=mock.Mock(return_value=stopped)))
        self.assertIsNone(is_browser_running("edge", platform="linux"))
        self.assertIsNone(is_browser_running("edge", platform="win32", run=mock.Mock(side_effect=OSError)))


class LoginCookieTests(unittest.TestCase):
    def test_finds_only_unexpired_youtube_login_cookies(self) -> None:
        jar = _jar(
            (".youtube.com", "SAPISID", FUTURE),
            ("#HttpOnly_.youtube.com", "__Secure-3PAPISID", FUTURE),  # HttpOnly lines start with "#HttpOnly_"
            (".youtube.com", "__Secure-1PAPISID", PAST),  # expired
            (".google.com", "SAPISID", FUTURE),  # other site
            (".notyoutube.com", "SAPISID", FUTURE),
            ("www.youtube.com", "PREF", FUTURE),  # not a login cookie
        )
        self.assertEqual(youtube_login_cookies(jar), {"SAPISID", "__Secure-3PAPISID"})

    def test_session_cookie_and_junk_lines(self) -> None:
        self.assertEqual(youtube_login_cookies(_jar(("youtube.com", "SAPISID", 0)) + "garbage\n\t\n"), {"SAPISID"})
        self.assertEqual(youtube_login_cookies(SIGNED_OUT), set())


class CheckCookiesTests(unittest.TestCase):
    def _fake_run(self, jar_text: str | None, output: str = "Extracted 52 cookies from firefox\n"):
        self.jar_paths: list[Path] = []

        def run(cmd, **kwargs):
            self.cmd = cmd
            jar = Path(cmd[cmd.index("--cookies") + 1])
            self.jar_paths.append(jar)
            if jar_text is not None:
                jar.write_text(jar_text, encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 2, "", output + "yt-dlp: error: You must provide at least one URL.\n")

        return run

    def test_command_reads_cookies_without_network(self) -> None:
        cmd = check_command(["yt-dlp"], "firefox", "C:\\t\\c.txt")
        self.assertEqual(cmd[cmd.index("--cookies-from-browser") + 1], "firefox")
        self.assertEqual(cmd[-2:], ["--cookies", "C:\\t\\c.txt"])
        self.assertFalse(any(part.startswith("http") for part in cmd))  # no URL: nothing is downloaded

    def test_signed_in(self) -> None:
        check = check_cookies("firefox", ["yt-dlp"], run=self._fake_run(SIGNED_IN), running=lambda b: False)
        self.assertTrue(check.ok)
        self.assertIn("signed in", check.message)

    def test_cookie_file_is_deleted_and_values_never_reported(self) -> None:
        check = check_cookies("firefox", ["yt-dlp"], run=self._fake_run(SIGNED_IN), running=lambda b: False)
        self.assertFalse(self.jar_paths[0].exists())
        self.assertFalse(self.jar_paths[0].parent.exists())
        self.assertNotIn("SECRETVALUE", check.message + check.detail)

    def test_not_signed_in(self) -> None:
        check = check_cookies("firefox", ["yt-dlp"], run=self._fake_run(SIGNED_OUT), running=lambda b: False)
        self.assertIs(check.status, CookieStatus.NOT_SIGNED_IN)
        self.assertIn("not signed in", check.message)

    def test_not_signed_in_but_browser_open_means_close_it(self) -> None:
        check = check_cookies("firefox", ["yt-dlp"], run=self._fake_run(SIGNED_OUT), running=lambda b: True)
        self.assertIs(check.status, CookieStatus.BROWSER_OPEN)
        self.assertIn("system tray", check.message)

    def test_locked_database_means_browser_still_open(self) -> None:
        run = self._fake_run(None, "ERROR: Could not copy Chrome cookie database. See https://github.com/yt-dlp/yt-dlp/issues/7271\n")
        check = check_cookies("chrome", ["yt-dlp"], run=run, running=lambda b: True)
        self.assertIs(check.status, CookieStatus.BROWSER_OPEN)
        self.assertIn("Close Chrome completely", check.message)

    def test_edge_background_hint(self) -> None:
        check = diagnose("edge", "ERROR: Could not copy Chrome cookie database.", None, running=lambda b: True)
        self.assertIn("Startup boost", check.message)

    def test_cannot_decrypt_suggests_firefox(self) -> None:
        for output, jar in (("ERROR: Failed to decrypt with DPAPI. See ...", None),
                            ("WARNING: cannot decrypt v20 cookies: no key found", SIGNED_OUT)):
            with self.subTest(output=output):
                check = diagnose("chrome", output, jar, running=lambda b: False)
                self.assertIs(check.status, CookieStatus.CANNOT_DECRYPT)
                self.assertIn("Try Firefox", check.message)
        # Some cookies undecryptable but the login ones were fine: that's OK.
        self.assertTrue(diagnose("chrome", "WARNING: failed to decrypt cookie (AES-GCM)", SIGNED_IN, lambda b: False).ok)

    def test_not_found(self) -> None:
        check = diagnose("brave", 'ERROR: could not find brave cookies database in "C:\\x"', None, lambda b: False)
        self.assertIs(check.status, CookieStatus.NOT_FOUND)
        self.assertIn("Is Brave installed", check.message)

    def test_unconfirmed_and_failures(self) -> None:
        self.assertIs(diagnose("firefox", "Extracted 3 cookies from firefox", None, lambda b: False).status,
                      CookieStatus.UNCONFIRMED)
        timeout = mock.Mock(side_effect=subprocess.TimeoutExpired("yt-dlp", 120))
        self.assertIs(check_cookies("firefox", ["yt-dlp"], run=timeout, running=lambda b: False).status,
                      CookieStatus.FAILED)
        missing = mock.Mock(side_effect=FileNotFoundError("yt-dlp"))
        check = check_cookies("firefox", ["yt-dlp"], run=missing, running=lambda b: False)
        self.assertIs(check.status, CookieStatus.FAILED)
        self.assertIn("could not run yt-dlp", check.message)


OK = CookieCheck("firefox", CookieStatus.OK, "Firefox's cookies can be read and you are signed in to YouTube.")


def _fail(browser: str = "firefox", status: CookieStatus = CookieStatus.NOT_SIGNED_IN) -> CookieCheck:
    return CookieCheck(browser, status, f"{browser} problem ({status.value})", "ERROR: details")


class SetupFlowTests(unittest.TestCase):
    """cli.ask_cookies with input, the browser launcher and the cookie check mocked."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self._tmp.name) / "config.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ask(self, config: Config, answers: list[str], checks: list[CookieCheck], opened: bool = True) -> str:
        self.prompts: list[str] = []
        answers = list(answers)

        def fake_input(prompt: str = "") -> str:
            self.prompts.append(prompt)
            if not answers:
                raise AssertionError(f"unexpected prompt: {prompt!r}")
            return answers.pop(0)

        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=fake_input), \
                mock.patch.object(cli, "open_browser", return_value=opened) as self.open_browser, \
                mock.patch.object(cli, "check_cookies", side_effect=checks) as self.check, \
                mock.patch.object(cli, "save_config", lambda c: save_config(c, self.config_path)), \
                contextlib.redirect_stdout(out):
            result = cli.ask_cookies(config, ["yt-dlp"])
        self.output = out.getvalue()
        self.assertEqual(answers, [], "not every answer was used")
        return result

    def test_first_time_opens_browser_waits_and_checks(self) -> None:
        config = Config()
        # 2 = Firefox, Enter = yes open it, Enter = signed in and closed
        self.assertEqual(self._ask(config, ["2", "", ""], [OK]), "firefox")
        self.assertIn("Open Firefox now so you can sign in to YouTube? [Y/n]", self.prompts[1])
        self.open_browser.assert_called_once_with("firefox", "https://www.youtube.com")
        self.assertIn("Sign in to YouTube in the browser, then CLOSE the browser completely (including the system", self.output)
        self.assertIn("OK: Firefox's cookies can be read", self.output)
        saved = load_config(self.config_path)
        self.assertEqual((saved.cookies_browser, saved.cookies_verified), ("firefox", "firefox"))

    def test_later_runs_skip_the_open_question(self) -> None:
        config = Config(cookies_browser="firefox", cookies_verified="firefox")
        self.assertEqual(self._ask(config, [""], [OK]), "firefox")  # just Enter at the menu
        self.open_browser.assert_not_called()
        self.check.assert_called_once()

    def test_failed_check_on_a_later_run_offers_sign_in_again(self) -> None:
        config = Config(cookies_browser="firefox", cookies_verified="firefox")
        # Enter = Firefox; check fails; 1 = try again; Enter = open; Enter = done
        self.assertEqual(self._ask(config, ["", "1", "", ""], [_fail(), OK]), "firefox")
        self.open_browser.assert_called_once()
        self.assertIn("Problem: firefox problem (not signed in)", self.output)
        self.assertEqual(load_config(self.config_path).cookies_verified, "firefox")

    def test_failure_is_remembered_so_next_run_offers_to_open_browser(self) -> None:
        config = Config(cookies_browser="firefox", cookies_verified="firefox")
        self._ask(config, ["", "3"], [_fail()])  # 3 = continue without cookies
        saved = load_config(self.config_path)
        self.assertEqual((saved.cookies_browser, saved.cookies_verified), ("", ""))

    def test_user_can_ask_to_sign_in_again(self) -> None:
        config = Config(cookies_browser="firefox", cookies_verified="firefox")
        # Menu: 1 none, 2-8 browsers, 9 "Firefox - sign in again"
        self.assertEqual(self._ask(config, ["9", "", ""], [OK]), "firefox")
        self.assertIn("9) Firefox - sign in again (opens Firefox)", self.output)
        self.open_browser.assert_called_once()

    def test_browser_not_found_still_checks(self) -> None:
        # 3 = Chrome, Enter = yes open (fails); straight on to the check
        self.assertEqual(self._ask(Config(), ["3", ""], [OK], opened=False), "chrome")
        self.assertIn("Could not find Chrome on this PC", self.output)
        self.check.assert_called_once()
        self.assertFalse(any("Press Enter when done" in p for p in self.prompts))

    def test_declining_to_open_still_waits_for_sign_in(self) -> None:
        self._ask(Config(), ["2", "n", ""], [OK])
        self.open_browser.assert_not_called()
        self.assertIn("Press Enter when done", self.prompts[-1])

    def test_pick_a_different_browser_after_failure(self) -> None:
        # 3 = Chrome, n = don't open, Enter; decrypt failure; 2 = other browser; Enter = Firefox; n; Enter
        result = self._ask(Config(), ["3", "n", "", "2", "", "n", ""],
                           [_fail("chrome", CookieStatus.CANNOT_DECRYPT), OK])
        self.assertEqual(result, "firefox")
        self.assertEqual([c.args[0] for c in self.check.call_args_list], ["chrome", "firefox"])
        saved = load_config(self.config_path)
        self.assertEqual((saved.cookies_browser, saved.cookies_verified), ("firefox", "firefox"))

    def test_continue_without_cookies_after_failure(self) -> None:
        self.assertEqual(self._ask(Config(), ["2", "n", "", "3"], [_fail()]), "")
        self.assertEqual(load_config(self.config_path).cookies_browser, "")

    def test_retry_until_it_works(self) -> None:
        result = self._ask(Config(), ["2", "n", "", "1", "n", "", "1", "n", ""], [_fail(), _fail(), OK])
        self.assertEqual(result, "firefox")
        self.assertEqual(self.check.call_count, 3)

    def test_unconfirmed_can_be_used_anyway(self) -> None:
        result = self._ask(Config(), ["2", "n", "", ""], [_fail(status=CookieStatus.UNCONFIRMED)])
        self.assertEqual(result, "firefox")
        self.assertIn("Use Firefox's cookies anyway", self.output)

    def test_no_cookies_needs_no_check(self) -> None:
        self.assertEqual(self._ask(Config(cookies_browser="firefox"), ["1"], []), "")
        self.check.assert_not_called()
        self.open_browser.assert_not_called()

    def test_never_asks_for_a_password(self) -> None:
        self._ask(Config(), ["3", "", "", "2", "", "", ""], [_fail("chrome"), OK])
        for prompt in self.prompts:
            self.assertNotIn("password", prompt.lower())
        self.assertIn("never asks for or", self.output)


class DownloadCookieFailureTests(unittest.TestCase):
    def test_cookie_failure_during_download_resets_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            entries = [Entry("https://youtu.be/vid00000000", "V", "vid00000000", "Ch")]
            job = JobState.new(Resolved(False, "V", "Ch", entries), DownloadChoices(Mode.VIDEO), dest,
                               kind=SourceKind.VIDEO)
            config = Config(destination=str(dest), cookies_browser="chrome", cookies_verified="chrome")

            def cookie_problem(entry, *args, **kwargs):
                return ItemResult(entry.url, "V", "Ch", "failed", error="Could not copy Chrome cookie database",
                                  cookie_error=True)

            with mock.patch.object(cli, "download_item", side_effect=cookie_problem), \
                    mock.patch.object(cli, "key_listener", lambda: contextlib.nullcontext(NoKeys())), \
                    mock.patch.object(cli, "save_config"), contextlib.redirect_stdout(io.StringIO()):
                cli.run_job(job, ["yt-dlp"], config, cookies="chrome")
            self.assertEqual((config.cookies_browser, config.cookies_verified), ("chrome", ""))


class ConfigTests(unittest.TestCase):
    def test_verified_browser_round_trip_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(Config(cookies_browser="edge", cookies_verified="edge"), path)
            self.assertEqual(load_config(path).cookies_verified, "edge")
            path.write_text('{"cookies_verified": "netscape"}', encoding="utf-8")
            self.assertEqual(load_config(path).cookies_verified, "")


if __name__ == "__main__":
    unittest.main()
