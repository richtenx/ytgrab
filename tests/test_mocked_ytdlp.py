"""Tests that exercise the yt-dlp integration with yt-dlp mocked out (no network)."""

import csv
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ytgrab.csvlog import COLUMNS, append_log, log_row
from ytgrab.deps import check_dependencies
from ytgrab.downloader import ItemResult, download_item
from ytgrab.formats import AudioFormat, DownloadChoices, Mode
from ytgrab.prompts import ask_text, choose
from ytgrab.resolver import Entry, ResolveError, resolve
from ytgrab.urls import parse_youtube_url


def _completed(stdout: str = "", stderr: str = "", code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr=stderr)


class DependencyTests(unittest.TestCase):
    def test_all_present(self) -> None:
        report = check_dependencies(which=lambda name: f"C:\\bin\\{name}.exe", platform="win32")
        self.assertTrue(report.ok)
        self.assertEqual(report.problems, [])

    def test_missing_tools_show_winget_hints(self) -> None:
        with mock.patch("ytgrab.deps.importlib.util.find_spec", return_value=None):
            report = check_dependencies(which=lambda name: None, platform="win32")
        self.assertFalse(report.ok)
        text = "\n".join(report.problems)
        self.assertIn("winget install yt-dlp", text)
        self.assertIn("winget install Gyan.FFmpeg", text)


class ResolveTests(unittest.TestCase):
    def test_single_video(self) -> None:
        info = {"_type": "video", "id": "jNQXAC9IVRw", "title": "Me at the zoo", "channel": "jawed",
                "webpage_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw"}
        run = mock.Mock(return_value=_completed(json.dumps(info)))
        resolved = resolve("https://www.youtube.com/watch?v=jNQXAC9IVRw", ["yt-dlp"], run=run)
        self.assertFalse(resolved.is_playlist)
        self.assertEqual((resolved.title, resolved.channel, resolved.count), ("Me at the zoo", "jawed", 1))
        cmd = run.call_args.args[0]
        self.assertIn("--flat-playlist", cmd)
        self.assertIn("--dump-single-json", cmd)

    def test_playlist_and_nested_tabs(self) -> None:
        info = {
            "_type": "playlist", "title": "Creator", "channel": "Creator",
            "entries": [
                {"_type": "url", "id": "aaaaaaaaaaa", "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa", "title": "One"},
                {"_type": "url", "id": "bbbbbbbbbbb", "url": "bbbbbbbbbbb", "title": "Two"},
                {"_type": "playlist", "title": "Creator - Shorts", "entries": [
                    {"_type": "url", "id": "ccccccccccc", "url": "https://www.youtube.com/shorts/ccccccccccc"},
                ]},
            ],
        }
        resolved = resolve("u", ["yt-dlp"], run=mock.Mock(return_value=_completed(json.dumps(info))))
        self.assertTrue(resolved.is_playlist)
        self.assertEqual(resolved.count, 3)
        self.assertEqual(resolved.entries[1].url, "https://www.youtube.com/watch?v=bbbbbbbbbbb")
        self.assertEqual(resolved.entries[2].channel, "Creator")

    def test_error_message_is_cleaned(self) -> None:
        run = mock.Mock(return_value=_completed(stderr="WARNING: x\nERROR: [youtube] abc: Video unavailable\n", code=1))
        with self.assertRaises(ResolveError) as ctx:
            resolve("u", ["yt-dlp"], run=run)
        self.assertEqual(str(ctx.exception), "[youtube] abc: Video unavailable")


class FakePopen:
    """Stands in for subprocess.Popen, replaying canned yt-dlp output."""

    def __init__(self, lines: list[str], code: int) -> None:
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self._code = code

    def wait(self, timeout: float | None = None) -> int:
        return self._code


class DownloadItemTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_success(self) -> None:
        out = self.dest / "Song [aaaaaaaaaaa].m4a"
        out.write_bytes(b"x" * 1234)
        lines = [
            'YTGRAB_INFO {"title": "Song", "channel": "Artist", "uploader": "Artist"}',
            "YTGRAB_P|none|500|1000|NA|100.0|5|downloading",
            "YTGRAB_PP|ExtractAudio|started",
            f"YTGRAB_FILE {out}",
        ]
        progress, statuses = [], []
        result = download_item(
            Entry("https://www.youtube.com/watch?v=aaaaaaaaaaa", "placeholder"),
            DownloadChoices(Mode.AUDIO, audio_format=AudioFormat.M4A), self.dest, ["yt-dlp"],
            on_progress=progress.append, on_status=statuses.append,
            popen=lambda *a, **k: FakePopen(lines, 0),
        )
        self.assertEqual(result.status, "success")
        self.assertEqual((result.title, result.channel), ("Song", "Artist"))
        self.assertEqual(result.filesize, 1234)
        self.assertEqual(len(progress), 1)
        self.assertEqual(statuses, ["converting audio..."])

    def test_private_video_is_skipped(self) -> None:
        lines = ["ERROR: [youtube] aaaaaaaaaaa: Private video. Sign in if you've been granted access"]
        result = download_item(
            Entry("https://www.youtube.com/watch?v=aaaaaaaaaaa", "[Private video]"),
            DownloadChoices(Mode.VIDEO, quality=720), self.dest, ["yt-dlp"],
            popen=lambda *a, **k: FakePopen(lines, 1),
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.skip_reason, "Private video")
        self.assertIn("Private video", result.error)
        self.assertEqual(result.filepath, "")

    def test_other_error_is_a_failure(self) -> None:
        lines = ["ERROR: Postprocessing: ffmpeg exited with code 1"]
        result = download_item(
            Entry("https://www.youtube.com/watch?v=aaaaaaaaaaa", "x"),
            DownloadChoices(Mode.VIDEO, quality=720), self.dest, ["yt-dlp"],
            popen=lambda *a, **k: FakePopen(lines, 1),
        )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.skip_reason, "")
        self.assertIn("ffmpeg", result.error)


class CsvLogTests(unittest.TestCase):
    def test_appends_and_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            choices = DownloadChoices(Mode.VIDEO, quality=1080)
            ok = ItemResult("https://youtu.be/a", "Tïtle, with comma", "Ch", "success", r"C:\x.mp4", 42)
            bad = ItemResult("https://youtu.be/b", "B", "Ch", "failed", error="line1\nline2")
            append_log(tmp, log_row(ok, choices))
            path = append_log(tmp, log_row(bad, choices))
            with open(path, encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(rows[0], COLUMNS)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[1][1], "Tïtle, with comma")
            self.assertEqual(rows[1][5:9], ["1080p", "42", r"C:\x.mp4", "success"])
            self.assertEqual(rows[2][8:], ["failed", "line1 line2"])
            # Only one BOM, at the very start.
            self.assertEqual(path.read_bytes().count(b"\xef\xbb\xbf"), 1)


class PromptTests(unittest.TestCase):
    def test_choose_reasks_then_accepts_default(self) -> None:
        answers = iter(["9", "abc", ""])
        value = choose("T", [("a", "A"), ("b", "B")], default="b",
                       input_fn=lambda _: next(answers), print_fn=lambda _: None)
        self.assertEqual(value, "b")

    def test_ask_text_reasks_on_invalid_url(self) -> None:
        answers = iter(["https://vimeo.com/1", "https://youtu.be/jNQXAC9IVRw"])
        messages: list[str] = []
        parsed = ask_text("URL", parse_youtube_url, input_fn=lambda _: next(answers), print_fn=messages.append)
        self.assertEqual(parsed.video_id, "jNQXAC9IVRw")
        self.assertEqual(len(messages), 1)


if __name__ == "__main__":
    unittest.main()
