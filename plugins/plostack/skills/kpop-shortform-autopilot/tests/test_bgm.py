import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from python.kpop_shortform.bgm import default_bgm_directory, select_bgm


class BgmSelectionTests(unittest.TestCase):
    def test_uses_workspace_pool_and_ignores_download_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pool = root / "assets" / "bgm" / "gemini"
            pool.mkdir(parents=True)
            song = pool / "bgm-gemini-01.mp3"
            song.write_bytes(b"test audio")
            (pool / "README.md").write_text("Music pool")
            (pool / "bgm-gemini-03.mp3:Zone.Identifier").write_text("metadata")
            with patch.dict(os.environ, {"KPOP_OUTPUT_DIR": str(root)}):
                self.assertEqual(default_bgm_directory(), pool)
                self.assertEqual(select_bgm().path, song)

    def test_retries_retain_the_selected_track_and_new_runs_include_added_music(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = Path(directory)
            first = pool / "one.mp3"
            first.write_bytes(b"one")
            record = pool / "run.bgm.json"
            track = select_bgm(directory=pool, selection_path=record)
            second = pool / "two.MP3"
            second.write_bytes(b"two")
            with patch("python.kpop_shortform.bgm.random.SystemRandom") as rng:
                rng.return_value.choice.return_value = second
                retry = select_bgm(directory=pool, selection_path=record)
                rng.return_value.choice.assert_not_called()
                fresh = select_bgm(directory=pool)
                self.assertIn(second, rng.return_value.choice.call_args.args[0])
            self.assertEqual(track, retry)
            self.assertEqual(fresh.path, second)
            self.assertEqual(json.loads(record.read_text())["sha256"], track.sha256)

    def test_empty_pool_and_invalid_volume_are_actionable(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "BGM_POOL_EMPTY"):
                select_bgm(directory=directory)
            for value in (float("nan"), float("inf"), 1):
                with self.assertRaisesRegex(ValueError, "BGM_VOLUME_INVALID"):
                    select_bgm(directory=directory, volume_db=value)

    def test_specific_track_overrides_the_random_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            song = Path(directory) / "chosen.wav"
            song.write_bytes(b"chosen")
            self.assertEqual(select_bgm(file_path=song, volume_db=-18).path, song)


if __name__ == "__main__":
    unittest.main()
