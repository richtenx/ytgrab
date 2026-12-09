import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from ytgrab.config import Config, config_dir, load_config, save_config


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "nested" / "config.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_file_gives_defaults(self) -> None:
        config = load_config(self.path)
        self.assertEqual(config, Config())
        self.assertTrue(config.destination)

    def test_round_trip(self) -> None:
        original = Config(destination=r"D:\Media\YT ünïcode", mode="audio", audio_format="opus", quality=1440,
                          speed="3M", subtitles="any", sub_lang="pt-BR", single_video_folder="channel")
        save_config(original, self.path)  # also creates the parent folder
        self.assertEqual(load_config(self.path), original)
        # No temp files are left behind.
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["config.json"])

    def test_save_overwrites_previous(self) -> None:
        save_config(Config(quality=360), self.path)
        save_config(Config(quality=2160), self.path)
        self.assertEqual(load_config(self.path).quality, 2160)

    def test_corrupt_file_gives_defaults(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(load_config(self.path), Config())
        self.assertIn("using defaults", stderr.getvalue())

    def test_non_object_json_gives_defaults(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(load_config(self.path), Config())

    def test_invalid_values_fall_back_individually(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps({
                "destination": r"E:\keep",
                "mode": "hologram",
                "audio_format": "mp3",
                "quality": 480,
                "speed": "12M",
                "unknown_key": True,
            }),
            encoding="utf-8",
        )
        config = load_config(self.path)
        defaults = Config()
        self.assertEqual(config.destination, r"E:\keep")
        self.assertEqual(config.mode, defaults.mode)
        self.assertEqual(config.audio_format, "mp3")
        self.assertEqual(config.quality, defaults.quality)
        self.assertEqual(config.speed, "12M")

    def test_new_settings_default_and_fall_back(self) -> None:
        defaults = Config()
        self.assertEqual((defaults.subtitles, defaults.sub_lang, defaults.single_video_folder), ("off", "en", "root"))
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps({"subtitles": "always", "sub_lang": "english please", "single_video_folder": "moon"}),
            encoding="utf-8",
        )
        config = load_config(self.path)
        self.assertEqual((config.subtitles, config.sub_lang, config.single_video_folder), ("off", "en", "root"))

    def test_old_config_without_new_settings_still_loads(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"destination": r"E:\old", "quality": 720}), encoding="utf-8")
        config = load_config(self.path)
        self.assertEqual((config.destination, config.quality, config.subtitles), (r"E:\old", 720, "off"))

    def test_bool_is_not_a_quality(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"quality": True}), encoding="utf-8")
        self.assertEqual(load_config(self.path).quality, Config().quality)

    def test_windows_config_dir_uses_appdata(self) -> None:
        path = config_dir(env={"APPDATA": r"C:\Users\me\AppData\Roaming"}, platform="win32")
        self.assertEqual(path, Path(r"C:\Users\me\AppData\Roaming") / "ytgrab")

    def test_linux_config_dir_uses_xdg(self) -> None:
        path = config_dir(env={"XDG_CONFIG_HOME": "/home/me/.config"}, platform="linux")
        self.assertEqual(path, Path("/home/me/.config") / "ytgrab")


if __name__ == "__main__":
    unittest.main()
