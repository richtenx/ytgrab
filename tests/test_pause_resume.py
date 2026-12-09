"""Pause/resume and interruption logic, with the yt-dlp subprocess mocked."""

import contextlib
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from ytgrab import cli
from ytgrab.downloader import PAUSED_MESSAGE, ItemResult, download_item, stop_process_tree
from ytgrab.formats import AudioFormat, DownloadChoices, Mode
from ytgrab.jobstate import ItemStatus, JobState, load_job, save_job, state_path
from ytgrab.keys import NoKeys
from ytgrab.resolver import Entry, Resolved

URL = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
INFO = 'YTGRAB_INFO {"title": "Clip", "channel": "Ch", "format_id": "137+140"}'
PROGRESS = "YTGRAB_P|avc1|100|1000|NA|50.0|18|downloading"


class FakeProc:
    """A fake yt-dlp process. With ``hang=True`` it keeps 'downloading' until killed."""

    def __init__(self, lines: list[str], code: int = 0, hang: bool = False) -> None:
        self._lines = lines
        self._code = code
        self._hang = hang
        self.killed = threading.Event()
        self.pid = 4242
        self.stdout = self._stream()

    def _stream(self):
        for line in self._lines:
            yield line + "\n"
        if self._hang:
            self.killed.wait(timeout=5)

    def poll(self) -> int | None:
        if self.killed.is_set():
            return 1
        return None if self._hang else self._code

    def wait(self, timeout: float | None = None) -> int:
        return 1 if self.killed.is_set() else self._code


class FakeKeys:
    def __init__(self) -> None:
        self.pending: list[str] = []

    def press(self, key: str) -> None:
        self.pending.append(key)

    def poll(self) -> str | None:
        return self.pending.pop(0) if self.pending else None


class Harness:
    """Feeds FakeProcs to download_item and records what happened."""

    def __init__(self, *procs: FakeProc) -> None:
        self.procs = list(procs)
        self.commands: list[list[str]] = []
        self.stopped: list[FakeProc] = []
        self.keys = FakeKeys()
        self.statuses: list[str] = []
        self.formats: list[str] = []

    def popen(self, cmd, **kwargs):
        self.commands.append(cmd)
        return self.procs[len(self.commands) - 1]

    def stop(self, proc: FakeProc) -> None:
        self.stopped.append(proc)
        proc.killed.set()

    def run(self, choices: DownloadChoices | None = None, **overrides) -> ItemResult:
        kwargs = dict(
            popen=self.popen, keys=self.keys, stop=self.stop, sleep=lambda _s: None,
            on_status=self.statuses.append, on_format=self.formats.append,
        )
        kwargs.update(overrides)
        return download_item(
            Entry(URL, "Clip", "aaaaaaaaaaa", "Ch"),
            choices or DownloadChoices(Mode.VIDEO, quality=1080),
            tempfile.gettempdir(), ["yt-dlp"], **kwargs,
        )


def _f_value(cmd: list[str]) -> str:
    return cmd[cmd.index("-f") + 1]


class PauseResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name) / "Clip [aaaaaaaaaaa].mp4"
        self.out.write_bytes(b"x" * 10)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pause_stops_process_and_resume_restarts_with_same_format(self) -> None:
        h = Harness(
            FakeProc([INFO, PROGRESS], hang=True),
            FakeProc([INFO, PROGRESS, f"YTGRAB_FILE {self.out}"], code=0),
        )
        pressed = []

        def on_progress(_p):
            if not pressed:  # press P once, during the first download
                pressed.append(True)
                h.keys.press("p")

        def sleep(_s):  # while paused, the user presses R
            h.keys.press("r")

        result = h.run(on_progress=on_progress, sleep=sleep)

        self.assertEqual(result.status, "success")
        self.assertEqual(result.pauses, 1)
        self.assertEqual(len(h.commands), 2)              # stopped once, restarted once
        self.assertEqual(h.stopped, [h.procs[0]])
        self.assertIn(PAUSED_MESSAGE, h.statuses)
        self.assertEqual(h.formats, ["137+140"])          # reported so it can be saved
        first, second = h.commands
        self.assertEqual(_f_value(first), "bv*+ba/b")      # first run: normal selector
        self.assertEqual(_f_value(second), "137+140")      # resume: same streams, same .part files
        for cmd in h.commands:
            self.assertIn("--continue", cmd)
            self.assertNotIn("--no-continue", cmd)
            self.assertNotIn("--no-part", cmd)

    def test_other_keys_are_ignored_while_paused(self) -> None:
        h = Harness(FakeProc([PROGRESS], hang=True), FakeProc([f"YTGRAB_FILE {self.out}"]))
        h.keys.press("p")
        sleeps = []

        def sleep(_s):
            sleeps.append(_s)
            h.keys.press({1: "x", 2: "p", 3: "r"}.get(len(sleeps), ""))

        result = h.run(sleep=sleep)
        self.assertEqual(result.status, "success")
        self.assertEqual(len(sleeps), 3)
        self.assertEqual(len(h.commands), 2)

    def test_ctrl_c_while_paused_cancels_without_restarting(self) -> None:
        h = Harness(FakeProc([PROGRESS], hang=True))
        h.keys.press("p")

        def sleep(_s):
            raise KeyboardInterrupt

        result = h.run(sleep=sleep)
        self.assertTrue(result.cancelled)
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(h.commands), 1)

    def test_ctrl_c_while_downloading_stops_process(self) -> None:
        proc = FakeProc([PROGRESS], hang=True)
        h = Harness(proc)
        calls = []

        class InterruptingKeys:
            def poll(self):
                calls.append(1)
                if len(calls) > 3:
                    raise KeyboardInterrupt
                return None

        result = h.run(keys=InterruptingKeys())
        self.assertTrue(result.cancelled)
        self.assertEqual(h.stopped, [proc])

    def test_pause_is_ignored_during_post_processing(self) -> None:
        h = Harness(FakeProc(["YTGRAB_PP|Merger|started", f"YTGRAB_FILE {self.out}"], code=0))
        h.run(on_status=lambda text: (h.statuses.append(text), h.keys.press("p")))
        self.assertEqual(len(h.commands), 1)
        self.assertEqual(h.stopped, [])
        self.assertTrue(any("cannot be paused" in s for s in h.statuses))

    def test_saved_format_is_used_when_resuming_a_job(self) -> None:
        h = Harness(FakeProc([f"YTGRAB_FILE {self.out}"]))
        h.run(choices=DownloadChoices(Mode.AUDIO, audio_format=AudioFormat.OPUS), pinned_format="251")
        self.assertEqual(_f_value(h.commands[0]), "251")

    def test_falls_back_when_saved_format_has_gone(self) -> None:
        h = Harness(
            FakeProc(["ERROR: [youtube] aaaaaaaaaaa: Requested format is not available"], code=1),
            FakeProc([f"YTGRAB_FILE {self.out}"]),
        )
        result = h.run(pinned_format="999+998")
        self.assertEqual(result.status, "success")
        self.assertEqual([_f_value(c) for c in h.commands], ["999+998", "bv*+ba/b"])

    def test_network_error_is_flagged(self) -> None:
        h = Harness(FakeProc(["ERROR: Unable to download webpage: <urlopen error [Errno 11001] getaddrinfo failed>"], code=1))
        result = h.run()
        self.assertEqual(result.status, "failed")
        self.assertTrue(result.network_error)
        self.assertFalse(result.cancelled)

    def test_ytdlp_reporting_user_interrupt_counts_as_cancel(self) -> None:
        h = Harness(FakeProc(["ERROR: Interrupted by user"], code=1))
        self.assertTrue(h.run().cancelled)


class StopProcessTreeTests(unittest.TestCase):
    def test_windows_kills_the_whole_tree(self) -> None:
        proc = mock.Mock(pid=1234)
        proc.poll.return_value = None
        with mock.patch("ytgrab.downloader.sys.platform", "win32"), \
                mock.patch("ytgrab.downloader.subprocess.run") as run:
            stop_process_tree(proc)
        self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "1234", "/T", "/F"])
        proc.wait.assert_called()

    def test_already_finished_process_is_left_alone(self) -> None:
        proc = mock.Mock(pid=1234)
        proc.poll.return_value = 0
        with mock.patch("ytgrab.downloader.subprocess.run") as run:
            stop_process_tree(proc)
        run.assert_not_called()


class RunJobTests(unittest.TestCase):
    """The job loop in cli.run_job, with download_item mocked."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)
        entries = [Entry(f"https://youtu.be/vid{i:08d}", f"Video {i}", f"vid{i:08d}", "Ch") for i in range(3)]
        resolved = Resolved(True, "PL", "Ch", entries, source_url="https://www.youtube.com/playlist?list=PL")
        self.job = JobState.new(resolved, DownloadChoices(Mode.VIDEO, quality=720), self.dest)
        self.calls: list[tuple[str, str | None]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, outcomes: dict[int, str]) -> tuple[int, str]:
        """outcomes maps item number (1-3) -> success | failed | cancel | network | partial.

        An item gets the same outcome on every attempt, so failures use up the retries.
        """

        def fake_download(entry, choices, destination, ytdlp_cmd, **kw):
            self.calls.append((entry.video_id, kw.get("pinned_format")))
            kind = outcomes.get(int(entry.video_id[3:]) + 1, "success")
            if kw.get("on_format"):
                kw["on_format"]("22")
            r = ItemResult(entry.url, entry.title, "Ch", "failed")
            if kind == "success":
                r.status, r.filepath, r.filesize = "success", str(destination / f"{entry.video_id}.mp4"), 1
            elif kind == "cancel":
                r.cancelled, r.error = True, "Interrupted by user"
            elif kind == "network":
                r.network_error, r.error = True, "timed out"
            elif kind == "partial":
                (destination / f"x [{entry.video_id}].f22.mp4.part").write_bytes(b"x")
                r.error = "HTTP Error 403: Forbidden"
            else:
                r.error = "ffmpeg exited with code 1"
            return r

        out = io.StringIO()
        with mock.patch.object(cli, "download_item", side_effect=fake_download), \
                mock.patch.object(cli, "key_listener", lambda: contextlib.nullcontext(NoKeys())), \
                mock.patch.object(cli, "_retry_wait", lambda _s: None), \
                contextlib.redirect_stdout(out):
            code = cli.run_job(self.job, ["yt-dlp"])
        return code, out.getvalue()

    def test_completed_job_removes_state_file(self) -> None:
        code, _ = self._run({2: "failed"})
        self.assertEqual(code, cli.EXIT_FAILURES)
        self.assertEqual(len(self.calls), 2 + cli.MAX_ATTEMPTS)  # item 2 used all its attempts
        self.assertFalse(state_path(self.dest).exists())
        log = (self.dest / "download_log.csv").read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(log), 4)  # header + one row per item

    def test_ctrl_c_saves_state_and_prints_how_to_resume(self) -> None:
        code, output = self._run({2: "cancel"})
        self.assertEqual(code, cli.EXIT_CANCELLED)
        saved = load_job(self.dest)
        assert saved is not None
        self.assertEqual([i.status for i in saved.items], [ItemStatus.DONE, ItemStatus.PENDING, ItemStatus.PENDING])
        self.assertEqual(saved.items[1].format_id, "22")  # format remembered for the resume
        self.assertIn("python -m ytgrab", output)
        self.assertIn("Resume it", output)
        self.assertEqual(len(self.calls), 2)              # stopped: item 3 not started

    def test_resume_downloads_only_pending_items_with_saved_format(self) -> None:
        self._run({2: "cancel"})
        resumed = load_job(self.dest)
        assert resumed is not None
        self.job = resumed
        self.calls.clear()
        code, _ = self._run({})
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(self.calls, [("vid00000001", "22"), ("vid00000002", None)])
        self.assertFalse(state_path(self.dest).exists())

    def test_network_problem_stops_batch_and_keeps_state(self) -> None:
        code, output = self._run({1: "network"})
        self.assertEqual(code, cli.EXIT_FAILURES)
        self.assertEqual(len(self.calls), cli.MAX_ATTEMPTS)  # retried, then stopped the batch
        saved = load_job(self.dest)
        assert saved is not None
        self.assertEqual(saved.count(ItemStatus.PENDING), 3)
        self.assertIn("network problem", output)

    def test_partial_failure_stays_pending_but_batch_continues(self) -> None:
        code, _ = self._run({1: "partial"})
        self.assertEqual(len(self.calls), cli.MAX_ATTEMPTS + 2)  # item 1 retried, then items 2-3
        saved = load_job(self.dest)
        assert saved is not None
        self.assertEqual([i.status for i in saved.items], [ItemStatus.PENDING, ItemStatus.DONE, ItemStatus.DONE])

    def test_state_is_on_disk_while_downloading(self) -> None:
        # A closed terminal gives no chance to save, so the file must already exist.
        seen = []

        def fake_download(entry, *a, **kw):
            seen.append(state_path(self.dest).exists())
            return ItemResult(entry.url, entry.title, "Ch", "success", filepath="x")

        with mock.patch.object(cli, "download_item", side_effect=fake_download), \
                mock.patch.object(cli, "key_listener", lambda: contextlib.nullcontext(NoKeys())), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.run_job(self.job, ["yt-dlp"])
        self.assertEqual(seen, [True, True, True])


class OfferUnfinishedJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)
        entries = [Entry("https://youtu.be/vid00000001", "One", "vid00000001", "Ch"),
                   Entry("https://youtu.be/vid00000002", "Two", "vid00000002", "Ch")]
        self.job = JobState.new(Resolved(True, "PL", "Ch", entries), DownloadChoices(Mode.AUDIO), self.dest)
        self.job.items[0].status = ItemStatus.DONE
        save_job(self.job)
        self.part = self.dest / "Two [vid00000002].f140.m4a.part"
        self.part.write_bytes(b"partial")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _offer(self, answer: str):
        with mock.patch("builtins.input", return_value=answer), contextlib.redirect_stdout(io.StringIO()):
            return cli.offer_unfinished_job(self.dest)

    def test_resume_is_the_default(self) -> None:
        job = self._offer("")
        assert job is not None
        self.assertEqual([i for i, _ in job.pending], [2])
        self.assertTrue(self.part.exists())

    def test_discard_deletes_partials_and_state_and_logs_it(self) -> None:
        self.assertIsNone(self._offer("2"))
        self.assertFalse(self.part.exists())
        self.assertFalse(state_path(self.dest).exists())
        log = (self.dest / "download_log.csv").read_text(encoding="utf-8-sig")
        self.assertIn("Discarded unfinished download", log)

    def test_no_job_means_no_question(self) -> None:
        state_path(self.dest).unlink()
        with mock.patch("builtins.input", side_effect=AssertionError("should not ask")):
            self.assertIsNone(cli.offer_unfinished_job(self.dest))


if __name__ == "__main__":
    unittest.main()
