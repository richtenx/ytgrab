import unittest

from ytgrab.downloader import build_command, parse_progress
from ytgrab.formats import (
    VIDEO_QUALITIES,
    AudioFormat,
    DownloadChoices,
    Mode,
    Speed,
    Subtitles,
    audio_format_args,
    format_args,
    metadata_args,
    speed_args,
    subtitle_args,
    validate_sub_lang,
    video_format_args,
)


def _value_after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


class VideoFormatTests(unittest.TestCase):
    def test_qualities_offered(self) -> None:
        self.assertEqual(VIDEO_QUALITIES, (144, 360, 720, 1080, 1440, 2160))

    def test_each_quality_caps_height_and_prefers_mp4(self) -> None:
        for height in VIDEO_QUALITIES:
            with self.subTest(height=height):
                args = video_format_args(height)
                self.assertEqual(_value_after(args, "-f"), "bv*+ba/b")
                self.assertEqual(_value_after(args, "-S"), f"res:{height},ext:mp4:m4a")
                self.assertEqual(_value_after(args, "--merge-output-format"), "mp4")
                self.assertEqual(_value_after(args, "--remux-video"), "mp4")
                self.assertNotIn("-x", args)

    def test_unsupported_quality_rejected(self) -> None:
        with self.assertRaises(ValueError):
            video_format_args(480)
        with self.assertRaises(ValueError):
            DownloadChoices(Mode.VIDEO, quality=999)


class AudioFormatTests(unittest.TestCase):
    def test_m4a(self) -> None:
        args = audio_format_args(AudioFormat.M4A)
        self.assertEqual(_value_after(args, "-f"), "ba[ext=m4a]/ba/b")
        self.assertIn("-x", args)
        self.assertEqual(_value_after(args, "--audio-format"), "m4a")

    def test_mp3_uses_best_vbr(self) -> None:
        args = audio_format_args(AudioFormat.MP3)
        self.assertEqual(_value_after(args, "--audio-format"), "mp3")
        self.assertEqual(_value_after(args, "--audio-quality"), "0")

    def test_opus_prefers_native_opus(self) -> None:
        args = audio_format_args(AudioFormat.OPUS)
        self.assertEqual(_value_after(args, "-f"), "ba[acodec=opus]/ba/b")
        self.assertEqual(_value_after(args, "--audio-format"), "opus")

    def test_audio_mode_ignores_video_quality(self) -> None:
        choices = DownloadChoices(Mode.AUDIO, quality=1080, audio_format=AudioFormat.OPUS)
        args = format_args(choices)
        self.assertNotIn("-S", args)
        self.assertNotIn("--merge-output-format", args)
        self.assertEqual(choices.quality_label, "Opus")

    def test_quality_labels(self) -> None:
        self.assertEqual(DownloadChoices(Mode.VIDEO, quality=720).quality_label, "720p")
        self.assertEqual(DownloadChoices(Mode.AUDIO, audio_format=AudioFormat.M4A).quality_label, "M4A (AAC)")


class SpeedTests(unittest.TestCase):
    def test_limit_rate(self) -> None:
        self.assertEqual(speed_args(Speed.UNCAPPED), [])
        self.assertEqual(speed_args(Speed.MBPS_12), ["--limit-rate", "12M"])
        self.assertEqual(speed_args(Speed.MBPS_3), ["--limit-rate", "3M"])


class CommandTests(unittest.TestCase):
    def test_full_command(self) -> None:
        choices = DownloadChoices(Mode.VIDEO, quality=720, speed=Speed.MBPS_3)
        cmd = build_command(["yt-dlp"], "https://youtu.be/x", choices, r"C:\Downloads")
        self.assertEqual(cmd[0], "yt-dlp")
        self.assertEqual(cmd[-1], "https://youtu.be/x")
        for flag in ("--windows-filenames", "--no-playlist", "--newline", "--progress"):
            self.assertIn(flag, cmd)
        self.assertEqual(_value_after(cmd, "-P"), r"C:\Downloads")
        self.assertEqual(_value_after(cmd, "--limit-rate"), "3M")
        self.assertEqual(_value_after(cmd, "-S"), "res:720,ext:mp4:m4a")

    def test_parse_progress(self) -> None:
        p = parse_progress("YTGRAB_P|avc1.4d401e|524288|1048576|NA|262144.5|2|downloading")
        assert p is not None
        self.assertEqual(p.stream, "video")
        self.assertAlmostEqual(p.percent or 0, 50.0)
        self.assertEqual(p.eta, 2)

        p = parse_progress("YTGRAB_P|none|100|NA|400|NA|NA|downloading")
        assert p is not None
        self.assertEqual(p.stream, "audio")
        self.assertEqual(p.total, 400)  # falls back to the estimate
        self.assertIsNone(p.speed)

        self.assertIsNone(parse_progress("[download] something else"))


class MetadataTests(unittest.TestCase):
    def test_embeds_thumbnail_title_channel_and_date(self) -> None:
        args = metadata_args()
        self.assertIn("--embed-metadata", args)
        self.assertIn("--embed-thumbnail", args)
        self.assertEqual(_value_after(args, "--convert-thumbnails"), "jpg")
        parsers = [args[i + 1] for i, a in enumerate(args) if a == "--parse-metadata"]
        self.assertIn("%(channel,uploader|)s:%(meta_artist)s", parsers)
        self.assertIn("%(upload_date>%Y-%m-%d|)s:%(meta_date)s", parsers)

    def test_metadata_used_for_audio_and_video(self) -> None:
        for choices in (DownloadChoices(Mode.VIDEO), DownloadChoices(Mode.AUDIO, audio_format=AudioFormat.MP3)):
            with self.subTest(mode=choices.mode):
                cmd = build_command(["yt-dlp"], "u", choices, ".")
                self.assertIn("--embed-thumbnail", cmd)
                self.assertIn("--embed-metadata", cmd)


class SubtitleTests(unittest.TestCase):
    def test_off_by_default(self) -> None:
        self.assertEqual(subtitle_args(DownloadChoices(Mode.VIDEO)), [])

    def test_uploaded_only(self) -> None:
        args = subtitle_args(DownloadChoices(Mode.VIDEO, subtitles=Subtitles.UPLOADED, sub_lang="de"))
        self.assertIn("--write-subs", args)
        self.assertNotIn("--write-auto-subs", args)
        self.assertEqual(_value_after(args, "--sub-langs"), "de")
        self.assertIn("--embed-subs", args)
        self.assertEqual(_value_after(args, "--compat-options"), "no-keep-subs")  # no stray .vtt files

    def test_auto_generated_fallback(self) -> None:
        args = subtitle_args(DownloadChoices(Mode.VIDEO, subtitles=Subtitles.ANY))
        self.assertIn("--write-subs", args)
        self.assertIn("--write-auto-subs", args)
        self.assertEqual(_value_after(args, "--sub-langs"), "en")

    def test_language_matched_exactly(self) -> None:
        # yt-dlp matches case-insensitively, so no "en-.." style patterns that
        # would also catch machine translations like "en-ja".
        args = subtitle_args(DownloadChoices(Mode.VIDEO, subtitles=Subtitles.ANY, sub_lang="pt-BR"))
        self.assertEqual(_value_after(args, "--sub-langs"), r"pt\-BR")

    def test_never_for_audio(self) -> None:
        choices = DownloadChoices(Mode.AUDIO, subtitles=Subtitles.ANY)
        self.assertFalse(choices.wants_subtitles)
        self.assertEqual(subtitle_args(choices), [])

    def test_language_validation(self) -> None:
        for good in ("en", "de", "pt-BR", "zh-Hans", " es "):
            with self.subTest(good=good):
                self.assertEqual(validate_sub_lang(good), good.strip())
        for bad in ("", "english", "e", "en_US", "en,de", ".*", "en-"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_sub_lang(bad)
        with self.assertRaises(ValueError):
            DownloadChoices(Mode.VIDEO, sub_lang="all")

    def test_command_never_aborts_on_optional_extras(self) -> None:
        cmd = build_command(["yt-dlp"], "u", DownloadChoices(Mode.VIDEO, subtitles=Subtitles.ANY), ".")
        self.assertIn("--ignore-errors", cmd)  # a missing subtitle must not fail the video

if __name__ == "__main__":
    unittest.main()
