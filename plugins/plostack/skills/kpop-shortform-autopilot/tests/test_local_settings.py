"""Synthetic account and permission checks. No API calls or real profiles."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from python.kpop_shortform.settings import load_settings
from python.kpop_shortform.youtube_oauth import (
    YouTubeOAuthRuntimeError, load_youtube_access_credentials,
)


class LocalSettings(unittest.TestCase):
    def test_owner_only_and_no_secret_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shortform.json"
            self.assertEqual(load_settings(path), {})
            path.write_text(json.dumps({"channel_id": "demo-channel", "cta_en": "Sample"}))
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_settings(path)
            path.chmod(0o600)
            self.assertEqual(load_settings(path)["channel_id"], "demo-channel")
            for body in ('{"token":"hidden"}', '{"channel_id":3}', '{', '[]'):
                path.write_text(body)
                with self.assertRaises(ValueError) as error:
                    load_settings(path)
                self.assertNotIn("hidden", str(error.exception))

    def test_no_profile_access_until_target_is_configured(self):
        with patch("python.kpop_shortform.youtube_oauth._read_json") as read:
            with self.assertRaisesRegex(YouTubeOAuthRuntimeError, "channel"):
                load_youtube_access_credentials(expected_channel_id="", allow_network=True)
            read.assert_not_called()
