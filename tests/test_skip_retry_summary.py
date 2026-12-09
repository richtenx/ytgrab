"""Skipping unavailable videos, retries, the download archive and the summary."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ytgrab import cli
from ytgrab.downloader import ALREADY_ARCHIVED, ItemResult, download_item
from ytgrab.formats import DownloadChoices, Mode
from ytgrab.jobstate import ItemStatus, JobState, state_path
from ytgrab.keys import NoKeys
from ytgrab.resolver import Entry, Resolved
from ytgrab.ytdlp import is_network_error, unavailable_reason


class UnavailableReasonTests(unittest.TestCase):
    def test_reasons(self) -> None:
        cases = {
            "ERROR: [youtube] x: Private video. Sign in if you've been granted access to this video": "Private video",
            "ERROR: [youtube] x: Video unavailable. This video is private": "Private video",
            "ERROR: [youtube] x: The uploader has not made this video available in your country": "Region-blocked",
            "ERROR: [youtube] x: Video unavailable. This video is not available in your country": "Region-blocked",
            "ERROR: [youtube] x: Join this channel to get access to members-only content": "Members-only",
            "ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate": "Age-restricted (sign-in required)",
            "ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader": "Deleted or removed",
            "ERROR: [youtube] x: This video is no longer available because the YouTube account "
            "associated with this video has been terminated.": "Deleted or removed",
            "ERROR: [youtube] x: Video unavailable. This video contains content from SME, "
            "who has blocked it on copyright grounds": "Blocked (copyright claim)",
            "ERROR: [youtube] x: Premieres in 3 hours": "Not available yet (premiere or upcoming live)",
            "ERROR: [youtube] x: This live event will begin in a few moments.": "Not available yet (premiere or upcoming live)",
            "ERROR: [youtube] aaaaaaaaaab: This video is unavailable": "Unavailable",
            "ERROR: [youtube] x: Video unavailable": "Unavailable",
        }
        for message, expected in cases.items():
            with self.subTest(message=message[:60]):
                self.assertEqual(unavailable_reason(message), expected)

    def test_temporary_problems_are_not_unavailable(self) -> None:
        for message in [
            "ERROR: Unable to download webpage: <urlopen error [Errno 11001] getaddrinfo failed>",
            "ERROR: [youtube] x: Sign in to confirm you're not a bot",  # bot check, not age
            "ERROR: unable to download video data: HTTP Error 403: Forbidden",
            "ERROR: Postprocessing: Conversion failed!",
        ]:
            with self.subTest(message=message[:60]):
                self.assertIsNone(unavailable_reason(message))
        self.assertTrue(is_network_error("ERROR: Unable to download webpage: <urlopen error [Errno 11001] getaddrinfo failed>"))


class FakePopen:
    def __init__(self, lines: list[str], code: int) -> None:
        self.stdout = iter(line + "\n" for line in lines)
        self._code = code
        self.pid = 1

    def poll(self) -> int:
        return self._code

    def wait(self, timeout: float | None = None) -> int:
        return self._code


class DownloadItemSkipTests(unittest.TestCase):
    def test_archive_skip_by_ytdlp_is_detected(self) -> None:
        # yt-dlp exits 0 without a file when the archive already lists the video.
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "download_archive.txt"
            archive.write_text("youtube aaaaaaaaaaa\n", encoding="utf-8")
            commands = []
            result = download_item(
                Entry("https://youtu.be/aaaaaaaaaaa", "x", "aaaaaaaaaaa"), DownloadChoices(Mode.AUDIO), tmp,
                ["yt-dlp"], popen=lambda cmd, **k: commands.append(cmd) or FakePopen([], 0), archive=archive,
                filename_prefix="03 - ",
            )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.skip_reason, ALREADY_ARCHIVED)
        cmd = commands[0]
        self.assertEqual(cmd[cmd.index("--download-archive") + 1], str(archive))
        self.assertEqual(cmd[cmd.index("-o") + 1], "03 - %(title)s [%(id)s].%(ext)s")

    def test_unavailable_is_skipped_not_failed(self) -> None:
        result = download_item(
            Entry("https://youtu.be/aaaaaaaaaaa", "x", "aaaaaaaaaaa"), DownloadChoices(Mode.AUDIO), ".",
            ["yt-dlp"], popen=lambda *a, **k: FakePopen(
                ["ERROR: [youtube] aaaaaaaaaaa: The uploader has not made this video available in your country"], 1),
        )
        self.assertEqual((result.status, result.skip_reason), ("skipped", "Region-blocked"))
        self.assertFalse(result.network_error)


class JobRunTests(unittest.TestCase):
    """cli.run_job with download_item mocked: retries, skips, archive, layout, summary."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)
        self.waits: list[float] = []
        self.calls: list[dict] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _job(self, titles: list[str], subfolder: str = "", numbered: bool = False) -> JobState:
        entries = [Entry(f"https://youtu.be/vid{i:08d}", t, f"vid{i:08d}", "Ch") for i, t in enumerate(titles)]
        return JobState.new(Resolved(True, "PL", "Ch", entries), DownloadChoices(Mode.VIDEO, quality=720),
                            self.dest, subfolder=subfolder, numbered=numbered)

    def _run(self, job: JobState, script: dict[str, list[ItemResult]]) -> tuple[int, str]:
        """script maps video id -> results returned on successive attempts."""

        def fake_download(entry, choices, folder, ytdlp_cmd, **kw):
            self.calls.append({"id": entry.video_id, "folder": folder, **kw})
            results = script.get(entry.video_id) or [ItemResult(entry.url, entry.title, "Ch", "success",
                                                                filepath=str(folder / "f.mp4"), filesize=1000)]
            return results.pop(0) if len(results) > 1 else results[0]

        out = io.StringIO()
        with mock.patch.object(cli, "download_item", side_effect=fake_download), \
                mock.patch.object(cli, "key_listener", lambda: contextlib.nullcontext(NoKeys())), \
                mock.patch.object(cli, "_retry_wait", self.waits.append), \
                contextlib.redirect_stdout(out):
            code = cli.run_job(job, ["yt-dlp"])
        return code, out.getvalue()

    @staticmethod
    def _fail(error: str = "HTTP Error 500") -> ItemResult:
        return ItemResult("u", "A", "Ch", "failed", error=error)

    def _log_rows(self) -> list[str]:
        path = self.dest / "download_log.csv"
        return path.read_text(encoding="utf-8-sig").splitlines()[1:] if path.exists() else []

    def test_transient_failure_is_retried_with_growing_delay(self) -> None:
        job = self._job(["A"])
        ok = ItemResult("u", "A", "Ch", "success", filepath="x.mp4", filesize=5)
        code, _ = self._run(job, {"vid00000000": [self._fail(), self._fail(), ok]})
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.waits, [cli.RETRY_DELAY_SECONDS, cli.RETRY_DELAY_SECONDS * 2])
        self.assertEqual(len(self._log_rows()), 1)  # one row for the item, not one per attempt

    def test_gives_up_after_max_attempts_and_continues(self) -> None:
        job = self._job(["A", "B"])
        code, output = self._run(job, {"vid00000000": [self._fail("Conversion failed!")]})
        self.assertEqual(code, cli.EXIT_FAILURES)
        self.assertEqual([c["id"] for c in self.calls], ["vid00000000"] * cli.MAX_ATTEMPTS + ["vid00000001"])
        self.assertEqual(job.items[0].status, ItemStatus.FAILED)
        self.assertIn("A: Conversion failed!", output)  # failure listed with its reason

    def test_unavailable_video_is_skipped_without_retry(self) -> None:
        job = self._job(["A", "B"])
        private = ItemResult("u", "A", "Ch", "skipped", error="Private video. Sign in...", skip_reason="Private video")
        code, output = self._run(job, {"vid00000000": [private]})
        self.assertEqual(code, cli.EXIT_OK)  # skips are not failures
        self.assertEqual([c["id"] for c in self.calls], ["vid00000000", "vid00000001"])
        self.assertEqual(self.waits, [])
        self.assertEqual(job.items[0].status, ItemStatus.SKIPPED)
        rows = self._log_rows()
        self.assertIn(",skipped,Private video", rows[0])
        self.assertIn("1 x Private video", output)

    def test_placeholder_entries_are_skipped_without_calling_ytdlp(self) -> None:
        job = self._job(["[Private video]", "[Deleted video]", "Real"])
        code, output = self._run(job, {})
        self.assertEqual([c["id"] for c in self.calls], ["vid00000002"])
        self.assertEqual(len(self._log_rows()), 3)
        self.assertIn("Skipped:   2", output)

    def test_archived_videos_are_not_downloaded_or_logged(self) -> None:
        (self.dest / "download_archive.txt").write_text("youtube vid00000000\nyoutube vid00000002\n", encoding="utf-8")
        job = self._job(["A", "B", "C"])
        code, output = self._run(job, {})
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual([c["id"] for c in self.calls], ["vid00000001"])
        self.assertEqual(len(self._log_rows()), 1)
        self.assertIn("2 x already downloaded", output)
        self.assertFalse(state_path(self.dest).exists())
        # The archive path is always the destination root, even with subfolders.
        self.assertEqual(self.calls[0]["archive"], self.dest / "download_archive.txt")

    def test_everything_already_archived(self) -> None:
        (self.dest / "download_archive.txt").write_text("youtube vid00000000\n", encoding="utf-8")
        code, output = self._run(self._job(["A"]), {})
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(self.calls, [])
        self.assertIn("Downloading 0 of 1", output)

    def test_playlist_items_go_to_subfolder_with_numbers(self) -> None:
        job = self._job([f"V{i}" for i in range(12)], subfolder="My Playlist", numbered=True)
        self._run(job, {})
        self.assertTrue((self.dest / "My Playlist").is_dir())
        self.assertEqual({c["folder"] for c in self.calls}, {self.dest / "My Playlist"})
        self.assertEqual(self.calls[0]["filename_prefix"], "01 - ")
        self.assertEqual(self.calls[11]["filename_prefix"], "12 - ")
        # The log and state stay in the destination root.
        self.assertTrue((self.dest / "download_log.csv").exists())

    def test_channel_items_are_not_numbered(self) -> None:
        job = self._job(["A"], subfolder="Creator", numbered=False)
        self._run(job, {})
        self.assertEqual(self.calls[0]["filename_prefix"], "")
        self.assertEqual(self.calls[0]["folder"], self.dest / "Creator")


class SummaryTests(unittest.TestCase):
    def test_summary_lines(self) -> None:
        s = cli.RunSummary()
        s.add(ItemResult("u", "One", "c", "success", filesize=3 * 1024 * 1024))
        s.add(ItemResult("u", "Two", "c", "success", filesize=1024 * 1024))
        s.add(ItemResult("u", "Bad", "c", "failed", error="Conversion failed!"))
        for _ in range(2):
            s.add(ItemResult("u", "P", "c", "skipped", skip_reason="Private video"))
        s.add(ItemResult("u", "R", "c", "skipped", skip_reason="Region-blocked"))
        s.add(ItemResult("u", "Old", "c", "skipped", skip_reason=ALREADY_ARCHIVED))
        text = "\n".join(s.lines())
        self.assertIn("Succeeded: 2  (4.0 MiB downloaded)", text)
        self.assertIn("Failed:    1", text)
        self.assertIn("- Bad: Conversion failed!", text)
        self.assertIn("Skipped:   4", text)
        self.assertIn("- 2 x Private video", text)
        self.assertIn("- 1 x Region-blocked", text)
        self.assertIn("- 1 x already downloaded", text)

    def test_long_failure_lists_are_truncated(self) -> None:
        s = cli.RunSummary()
        for i in range(cli.MAX_LISTED + 5):
            s.add(ItemResult("u", f"T{i}", "c", "failed", error="x"))
        self.assertIn("... and 5 more (see the log)", "\n".join(s.lines()))


if __name__ == "__main__":
    unittest.main()
