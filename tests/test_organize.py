import tempfile
import unittest
from pathlib import Path

from ytgrab.organize import (
    MAX_FOLDER_CHARS,
    SingleVideoFolder,
    SourceKind,
    number_prefix,
    plan_layout,
    read_archive,
    safe_folder_name,
)


class SafeFolderNameTests(unittest.TestCase):
    def test_illegal_characters_replaced(self) -> None:
        self.assertEqual(safe_folder_name('My Test: Playlist? <v2>'), "My Test_ Playlist_ _v2_")
        self.assertEqual(safe_folder_name('a/b\\c|d*e"f'), "a_b_c_d_e_f")

    def test_unicode_kept(self) -> None:
        self.assertEqual(safe_folder_name("강남스타일 Ünïcode"), "강남스타일 Ünïcode")

    def test_trailing_dots_and_spaces_removed(self) -> None:
        self.assertEqual(safe_folder_name("  Mix...  "), "Mix")

    def test_reserved_windows_names(self) -> None:
        for name in ("CON", "nul", "COM1", "lpt9", "aux.txt"):
            with self.subTest(name=name):
                self.assertTrue(safe_folder_name(name).startswith("_"))
        self.assertEqual(safe_folder_name("Console"), "Console")

    def test_empty_uses_fallback(self) -> None:
        self.assertEqual(safe_folder_name("", "Playlist"), "Playlist")
        self.assertEqual(safe_folder_name("???", "Playlist"), "Playlist")
        self.assertEqual(safe_folder_name("...", "Channel"), "Channel")

    def test_length_limited(self) -> None:
        self.assertEqual(len(safe_folder_name("x" * 500)), MAX_FOLDER_CHARS)


class LayoutTests(unittest.TestCase):
    def test_playlist_gets_its_own_numbered_folder(self) -> None:
        self.assertEqual(plan_layout(SourceKind.PLAYLIST, "Best of 2026", "Some Channel", SingleVideoFolder.ROOT),
                         ("Best of 2026", True))

    def test_channel_gets_channel_folder_without_numbers(self) -> None:
        self.assertEqual(plan_layout(SourceKind.CHANNEL, "Creator - Videos", "Creator", SingleVideoFolder.ROOT),
                         ("Creator", False))

    def test_single_video_follows_setting(self) -> None:
        self.assertEqual(plan_layout(SourceKind.VIDEO, "Clip", "Creator", SingleVideoFolder.ROOT), ("", False))
        self.assertEqual(plan_layout(SourceKind.VIDEO, "Clip", "Creator", SingleVideoFolder.CHANNEL),
                         ("Creator", False))

    def test_number_prefix_width_fits_the_playlist(self) -> None:
        self.assertEqual(number_prefix(1, 5), "01 - ")
        self.assertEqual(number_prefix(7, 150), "007 - ")
        self.assertEqual(number_prefix(1234, 1500), "1234 - ")


class ArchiveTests(unittest.TestCase):
    def test_missing_archive_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(read_archive(Path(tmp) / "download_archive.txt"), set())

    def test_reads_youtube_ids_and_ignores_junk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "download_archive.txt"
            path.write_text("youtube jNQXAC9IVRw\nyoutube aqz-KE-bpKQ\n\nvimeo 12345\ngarbage\n", encoding="utf-8")
            self.assertEqual(read_archive(path), {"jNQXAC9IVRw", "aqz-KE-bpKQ"})


if __name__ == "__main__":
    unittest.main()
