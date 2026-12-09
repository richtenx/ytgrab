import unittest

from ytgrab.urls import InvalidUrlError, UrlKind, parse_youtube_url

VID = "jNQXAC9IVRw"
PL = "PLbpi6ZahtOH6Blw3RGYpWkSByi_T7Rygb"
CHAN = "UC4QobU6STFB0P71PMvOGN5A"


class VideoUrlTests(unittest.TestCase):
    def test_video_forms(self) -> None:
        for url in [
            f"https://www.youtube.com/watch?v={VID}",
            f"http://youtube.com/watch?v={VID}&t=42s",
            f"https://m.youtube.com/watch?feature=share&v={VID}",
            f"https://music.youtube.com/watch?v={VID}",
            f"https://youtu.be/{VID}",
            f"https://youtu.be/{VID}?si=abc123",
            f"https://www.youtube.com/shorts/{VID}",
            f"https://www.youtube.com/live/{VID}",
            f"https://www.youtube.com/embed/{VID}",
            f"www.youtube.com/watch?v={VID}",  # no scheme
            f"  \"https://youtu.be/{VID}\"  ",  # quotes/whitespace from copy-paste
        ]:
            with self.subTest(url=url):
                parsed = parse_youtube_url(url)
                self.assertEqual(parsed.kind, UrlKind.VIDEO)
                self.assertEqual(parsed.video_id, VID)
                self.assertEqual(parsed.url, f"https://www.youtube.com/watch?v={VID}")

    def test_video_inside_playlist(self) -> None:
        parsed = parse_youtube_url(f"https://www.youtube.com/watch?v={VID}&list={PL}&index=3")
        self.assertEqual(parsed.kind, UrlKind.VIDEO_IN_PLAYLIST)
        self.assertEqual(parsed.video_url, f"https://www.youtube.com/watch?v={VID}")
        self.assertEqual(parsed.playlist_url, f"https://www.youtube.com/playlist?list={PL}")


class PlaylistAndChannelTests(unittest.TestCase):
    def test_playlist(self) -> None:
        parsed = parse_youtube_url(f"https://www.youtube.com/playlist?list={PL}")
        self.assertEqual(parsed.kind, UrlKind.PLAYLIST)
        self.assertEqual(parsed.url, f"https://www.youtube.com/playlist?list={PL}")

    def test_channels_default_to_videos_tab(self) -> None:
        cases = {
            "https://www.youtube.com/@SomeCreator": "https://www.youtube.com/@SomeCreator/videos",
            "https://www.youtube.com/@Some.Creator-1/featured": "https://www.youtube.com/@Some.Creator-1/videos",
            f"https://www.youtube.com/channel/{CHAN}": f"https://www.youtube.com/channel/{CHAN}/videos",
            "https://www.youtube.com/c/OldName": "https://www.youtube.com/c/OldName/videos",
            "https://www.youtube.com/user/OldUser/": "https://www.youtube.com/user/OldUser/videos",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                parsed = parse_youtube_url(url)
                self.assertEqual(parsed.kind, UrlKind.CHANNEL)
                self.assertEqual(parsed.url, expected)

    def test_channel_video_tabs_are_kept(self) -> None:
        for tab in ("videos", "shorts", "streams"):
            with self.subTest(tab=tab):
                self.assertEqual(
                    parse_youtube_url(f"https://youtube.com/@Creator/{tab}").url,
                    f"https://www.youtube.com/@Creator/{tab}",
                )


class InvalidUrlTests(unittest.TestCase):
    def test_rejected(self) -> None:
        for url in [
            "",
            "   ",
            "not a url",
            "https://vimeo.com/123456",
            f"https://youtube.com.evil.example/watch?v={VID}",
            f"https://notyoutube.com/watch?v={VID}",
            f"ftp://www.youtube.com/watch?v={VID}",
            "https://www.youtube.com/",
            "https://www.youtube.com/watch",
            "https://www.youtube.com/watch?v=short",
            "https://www.youtube.com/watch?v=waytoolongvideoid",
            "https://youtu.be/",
            "https://www.youtube.com/playlist",
            "https://www.youtube.com/playlist?list=",
            "https://www.youtube.com/channel/notachannelid",
            "https://www.youtube.com/results?search_query=cats",
            "https://www.youtube.com/@",
        ]:
            with self.subTest(url=url):
                with self.assertRaises(InvalidUrlError):
                    parse_youtube_url(url)

    def test_error_is_value_error(self) -> None:
        # The prompt helper re-asks on ValueError, so this must hold.
        self.assertTrue(issubclass(InvalidUrlError, ValueError))


if __name__ == "__main__":
    unittest.main()
