"""Bad input must give a clear message, never a crash (no network)."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ytgrab import cli
from ytgrab.config import Config, load_config
from ytgrab.resolver import ResolveError, resolve
from ytgrab.urls import InvalidUrlError, parse_youtube_url


class UrlInputTests(unittest.TestCase):
    def test_malformed_urls_raise_invalid_url_error(self) -> None:
        for raw in ("https://[::1", "http://[youtube.com/watch?v=x", "https://youtube.com/\x00watch",
                    "https://youtu.be/abc\tdef", "\u200b", "ftp://youtube.com/watch?v=jNQXAC9IVRw"):
            with self.subTest(raw=repr(raw)), self.assertRaises(InvalidUrlError):
                parse_youtube_url(raw)

    def test_malformed_url_message_is_friendly(self) -> None:
        with self.assertRaises(InvalidUrlError) as ctx:
            parse_youtube_url("https://[::1")
        self.assertIn("malformed", str(ctx.exception))


class DestinationInputTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _prepare(self, text: str) -> Path:
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.prepare_destination(text)

    def test_file_instead_of_folder(self) -> None:
        f = self.root / "file.txt"
        f.write_text("x")
        with self.assertRaises(ValueError) as ctx:
            self._prepare(str(f))
        self.assertIn("is a file", str(ctx.exception))

    def test_empty_and_nul(self) -> None:
        for text in ("", "   ", '""', str(self.root / "a\x00b")):
            with self.subTest(text=repr(text)), self.assertRaises(ValueError):
                self._prepare(text)

    @unittest.skipUnless(sys.platform == "win32", "Windows folder-name rules")
    def test_windows_illegal_characters(self) -> None:
        for name in ("bad<name", "what?", "a|b", "a:b", 'say "hi"'):
            with self.subTest(name=name), self.assertRaises(ValueError) as ctx:
                self._prepare(f"{self.root}\\{name}")  # not Path / "a:b", which reads "a:" as a drive
            self.assertIn("cannot contain", str(ctx.exception))
        self.assertEqual(self._prepare(f'"{self.root}\\ok"'), (self.root / "ok").resolve())

    def test_quoted_path_is_created(self) -> None:
        target = self.root / "new folder"
        self.assertEqual(self._prepare(f'  "{target}"  '), target.resolve())
        self.assertTrue(target.is_dir())


class ConfigInputTests(unittest.TestCase):
    def test_wrong_types_fall_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for raw in ([1, 2], "text", {"mode": ["video"], "quality": {"a": 1}, "speed": None,
                                         "fragments": True, "cookies_browser": 7, "destination": "C:\\x\x00y"}):
                path.write_text(json.dumps(raw), encoding="utf-8")
                with self.subTest(raw=str(raw)[:40]):
                    loaded = load_config(path)
                    defaults = Config()
                    self.assertEqual((loaded.mode, loaded.quality, loaded.fragments, loaded.cookies_browser),
                                     (defaults.mode, defaults.quality, defaults.fragments, defaults.cookies_browser))

    def test_unreadable_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_bytes(b"\xff\xfe{not json")
            self.assertEqual(load_config(path), Config())


class ResolverOutputTests(unittest.TestCase):
    def test_non_object_json_is_a_resolve_error(self) -> None:
        for stdout in ("[]", "null", "42", "garbage"):
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout, ""))
            with self.subTest(stdout=stdout), self.assertRaises(ResolveError) as ctx:
                resolve("u", ["yt-dlp"], run=run)
            self.assertIn("yt-dlp -U", str(ctx.exception))


class UnexpectedErrorTests(unittest.TestCase):
    def test_crash_is_reported_and_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with mock.patch.object(cli, "run", side_effect=RuntimeError("boom")), \
                    mock.patch.object(cli, "config_dir", return_value=Path(tmp)), \
                    contextlib.redirect_stdout(out):
                code = cli.main()
            self.assertEqual(code, cli.EXIT_UNEXPECTED)
            self.assertIn("RuntimeError: boom", out.getvalue())
            self.assertIn("run ytgrab again to resume", out.getvalue())
            log = (Path(tmp) / "error.log").read_text(encoding="utf-8")
            self.assertIn("Traceback", log)
            self.assertIn("boom", log)

    def test_ctrl_c_and_closed_input_exit_quietly(self) -> None:
        for exc in (KeyboardInterrupt, EOFError):
            with self.subTest(exc=exc.__name__), mock.patch.object(cli, "run", side_effect=exc), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(), cli.EXIT_CANCELLED)


if __name__ == "__main__":
    unittest.main()
