import json
import tempfile
import unittest
from pathlib import Path

from ytgrab.formats import AudioFormat, DownloadChoices, Mode, Speed, Subtitles
from ytgrab.jobstate import (
    STATE_FILENAME,
    ItemStatus,
    JobState,
    JobStateError,
    delete_job,
    load_job,
    partial_files,
    save_job,
    state_path,
)
from ytgrab.organize import SourceKind
from ytgrab.resolver import Entry, Resolved


def _resolved(n: int = 3) -> Resolved:
    entries = [Entry(f"https://www.youtube.com/watch?v=vid{i:08d}", f"Video {i}", f"vid{i:08d}", "Ch") for i in range(n)]
    return Resolved(True, "My playlist", "Ch", entries, source_url="https://www.youtube.com/playlist?list=PLx")


class JobStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _job(self) -> JobState:
        choices = DownloadChoices(Mode.AUDIO, audio_format=AudioFormat.OPUS, speed=Speed.MBPS_3)
        return JobState.new(_resolved(), choices, self.dest)

    def test_new_job_is_all_pending(self) -> None:
        job = self._job()
        self.assertEqual(job.source_url, "https://www.youtube.com/playlist?list=PLx")
        self.assertEqual([i for i, _ in job.pending], [1, 2, 3])
        self.assertFalse(job.is_finished)

    def test_missing_state_returns_none(self) -> None:
        self.assertIsNone(load_job(self.dest))

    def test_round_trip(self) -> None:
        job = self._job()
        job.items[0].status = ItemStatus.DONE
        job.items[1].status = ItemStatus.FAILED
        job.items[2].format_id = "251"
        path = save_job(job)
        self.assertEqual(path, self.dest / STATE_FILENAME)

        loaded = load_job(self.dest)
        assert loaded is not None
        self.assertEqual(loaded.to_dict(), job.to_dict())
        self.assertEqual(loaded.choices, job.choices)
        self.assertEqual([(i, it.video_id) for i, it in loaded.pending], [(3, "vid00000002")])
        self.assertEqual(loaded.pending[0][1].format_id, "251")
        # Only the state file: no temp files left behind.
        self.assertEqual([p.name for p in self.dest.iterdir()], [STATE_FILENAME])

    def test_save_overwrites_and_updates_timestamp(self) -> None:
        job = self._job()
        save_job(job)
        job.items[0].status = ItemStatus.DONE
        job.updated = "old"
        save_job(job)
        loaded = load_job(self.dest)
        assert loaded is not None
        self.assertEqual(loaded.count(ItemStatus.DONE), 1)
        self.assertNotEqual(loaded.updated, "old")

    def test_destination_follows_moved_folder(self) -> None:
        job = self._job()
        save_job(job)
        raw = json.loads(state_path(self.dest).read_text(encoding="utf-8"))
        raw["destination"] = r"Z:\somewhere\else"
        state_path(self.dest).write_text(json.dumps(raw), encoding="utf-8")
        loaded = load_job(self.dest)
        assert loaded is not None
        self.assertEqual(Path(loaded.destination), self.dest)

    def test_corrupt_or_invalid_files_raise(self) -> None:
        bad_contents = [
            "{not json",
            "[]",
            json.dumps({"version": 99}),
            json.dumps({**self._job().to_dict(), "choices": {"mode": "hologram"}}),
            json.dumps({**self._job().to_dict(), "items": [{"title": "no url"}]}),
        ]
        for text in bad_contents:
            with self.subTest(text=text[:40]):
                state_path(self.dest).write_text(text, encoding="utf-8")
                with self.assertRaises(JobStateError):
                    load_job(self.dest)

    def test_layout_and_subtitles_round_trip(self) -> None:
        choices = DownloadChoices(Mode.VIDEO, quality=720, subtitles=Subtitles.ANY, sub_lang="de")
        job = JobState.new(_resolved(12), choices, self.dest, subfolder="My Playlist", numbered=True)
        job.items[2].status = ItemStatus.SKIPPED
        save_job(job)
        loaded = load_job(self.dest)
        assert loaded is not None
        self.assertEqual(loaded.choices, choices)
        self.assertEqual(loaded.output_folder, self.dest / "My Playlist")
        self.assertEqual(loaded.filename_prefix(3), "03 - ")
        self.assertEqual(loaded.items[2].status, ItemStatus.SKIPPED)
        self.assertNotIn(3, [i for i, _ in loaded.pending])

    def test_unnumbered_root_job(self) -> None:
        job = self._job()
        self.assertEqual(job.output_folder, self.dest)
        self.assertEqual(job.filename_prefix(1), "")

    def test_state_file_from_previous_version_loads(self) -> None:
        raw = self._job().to_dict()
        for key in ("subfolder", "numbered"):
            raw.pop(key)
        for key in ("subtitles", "sub_lang"):
            raw["choices"].pop(key)
        state_path(self.dest).write_text(json.dumps(raw), encoding="utf-8")
        loaded = load_job(self.dest)
        assert loaded is not None
        self.assertEqual((loaded.subfolder, loaded.numbered, loaded.choices.subtitles), ("", False, Subtitles.OFF))

    def test_subfolder_must_stay_inside_destination(self) -> None:
        for bad in (r"..\escape", r"C:\Windows", "/etc"):
            with self.subTest(bad=bad):
                raw = {**self._job().to_dict(), "subfolder": bad}
                state_path(self.dest).write_text(json.dumps(raw), encoding="utf-8")
                with self.assertRaises(JobStateError):
                    load_job(self.dest)

    def test_delete(self) -> None:
        save_job(self._job())
        delete_job(self.dest)
        self.assertIsNone(load_job(self.dest))
        delete_job(self.dest)  # deleting twice is fine

    def test_finished_when_nothing_pending(self) -> None:
        job = self._job()
        for item in job.items:
            item.status = ItemStatus.DONE
        job.items[0].status = ItemStatus.FAILED
        self.assertTrue(job.is_finished)


class PartialFilesTests(unittest.TestCase):
    def test_finds_only_this_videos_partial_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            names = [
                "Song [abc_def-123].f137.mp4.part",   # partial video stream
                "Song [abc_def-123].f140.m4a.part",   # partial audio stream
                "Song [abc_def-123].f137.mp4.ytdl",   # fragment bookkeeping
                "Song [abc_def-123].f137.mp4",        # finished stream: not partial
                "Other [zzzzzzzzzzz].webm.part",      # another video
            ]
            for name in names:
                (dest / name).write_bytes(b"x")
            found = [p.name for p in partial_files(dest, "abc_def-123")]
            self.assertEqual(found, sorted(names[:3]))
            self.assertEqual(partial_files(dest, None), [])


if __name__ == "__main__":
    unittest.main()


class KindAndFragmentsTests(unittest.TestCase):
    """Stage 4 fields: the source kind (decides rate-limit delays) and -N."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_kind_and_fragments_round_trip(self) -> None:
        job = JobState.new(_resolved(), DownloadChoices(Mode.VIDEO, fragments=4), self.dest, kind=SourceKind.CHANNEL)
        save_job(job)
        loaded = load_job(self.dest)
        assert loaded is not None
        self.assertEqual((loaded.kind, loaded.choices.fragments), (SourceKind.CHANNEL, 4))
        self.assertTrue(loaded.is_batch)

    def test_kind_defaults_from_resolved(self) -> None:
        single = Resolved(False, "V", "Ch", _resolved(1).entries)
        self.assertFalse(JobState.new(single, DownloadChoices(Mode.VIDEO), self.dest).is_batch)
        self.assertTrue(JobState.new(_resolved(), DownloadChoices(Mode.VIDEO), self.dest).is_batch)

    def test_older_files_infer_kind_and_default_fragments(self) -> None:
        for n, expected in ((3, SourceKind.PLAYLIST), (1, SourceKind.VIDEO)):
            raw = JobState.new(_resolved(n), DownloadChoices(Mode.VIDEO), self.dest).to_dict()
            raw.pop("kind")
            raw["choices"].pop("fragments")
            state_path(self.dest).write_text(json.dumps(raw), encoding="utf-8")
            loaded = load_job(self.dest)
            assert loaded is not None
            self.assertEqual((loaded.kind, loaded.choices.fragments), (expected, 1))

    def test_bad_values_are_reported_as_damaged(self) -> None:
        good = JobState.new(_resolved(), DownloadChoices(Mode.VIDEO), self.dest).to_dict()
        for mutate in (
            lambda r: r.update(kind="satellite"),
            lambda r: r["choices"].update(fragments=99),
            lambda r: r["choices"].update(fragments="4"),
            lambda r: r["items"][0].update(video_id=["x"]),
        ):
            raw = json.loads(json.dumps(good))
            mutate(raw)
            state_path(self.dest).write_text(json.dumps(raw), encoding="utf-8")
            with self.subTest(raw=str(raw)[-60:]), self.assertRaises(JobStateError):
                load_job(self.dest)
