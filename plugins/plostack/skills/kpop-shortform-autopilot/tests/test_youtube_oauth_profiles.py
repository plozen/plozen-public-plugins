import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.youtube_oauth_profiles import (
    OAuthProfileError,
    _save_authorized_profile,
    _write_private_json,
)


class YouTubeOAuthProfileRecoveryTests(unittest.TestCase):
    profile = "example-channel"
    channel_id = "test-channel-id"

    def _profile(self, *, title: str = "Example Channel", access_token: str = "test-access") -> dict:
        return {
            "schemaVersion": 1,
            "profile": self.profile,
            "channel": {"id": self.channel_id, "title": title},
            "token": {
                "accessToken": access_token,
                "refreshToken": "test-refresh",
                "expiresAt": 9_999_999_999,
            },
        }

    def test_replacement_requires_channel_match_and_keeps_private_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "profiles" / f"{self.profile}.json"
            old = self._profile(title="Old verified title", access_token="old-access")
            _write_private_json(destination, old)

            saved, backup = _save_authorized_profile(
                profile=self.profile,
                config_root=root,
                payload=self._profile(title="Example Channel", access_token="new-access"),
                expected_channel_id=self.channel_id,
                replace_existing=True,
            )

            self.assertEqual(saved, destination)
            self.assertIsNotNone(backup)
            self.assertEqual(json.loads(destination.read_text()), self._profile(access_token="new-access"))
            self.assertEqual(json.loads(backup.read_text()), old)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual((root / "backups").stat().st_mode & 0o777, 0o700)

    def test_backup_filename_collision_preserves_other_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "profiles" / f"{self.profile}.json"
            _write_private_json(destination, self._profile())
            occupied = None
            open_file = os.open

            def open_with_collision(path, flags, *args, **kwargs):
                nonlocal occupied
                candidate = Path(path)
                if candidate.parent == root / "backups" and occupied is None:
                    occupied = candidate
                    occupied.write_bytes(b"existing backup")
                return open_file(path, flags, *args, **kwargs)

            with patch("scripts.youtube_oauth_profiles.os.open", side_effect=open_with_collision):
                _, backup = _save_authorized_profile(
                    profile=self.profile,
                    config_root=root,
                    payload=self._profile(access_token="new-access"),
                    expected_channel_id=self.channel_id,
                    replace_existing=True,
                )

            self.assertEqual(occupied.read_bytes(), b"existing backup")
            self.assertEqual(json.loads(backup.read_text()), self._profile())

    def test_wrong_authenticated_channel_does_not_replace_or_back_up_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "profiles" / f"{self.profile}.json"
            old = self._profile(access_token="old-access")
            _write_private_json(destination, old)
            wrong = self._profile(access_token="wrong-channel-access")
            wrong["channel"]["id"] = "UC-wrong"

            with self.assertRaisesRegex(OAuthProfileError, "does not match the expected channel"):
                _save_authorized_profile(
                    profile=self.profile,
                    config_root=root,
                    payload=wrong,
                    expected_channel_id=self.channel_id,
                    replace_existing=True,
                )

            self.assertEqual(json.loads(destination.read_text()), old)
            self.assertFalse((root / "backups").exists())

    def test_replacing_existing_profile_requires_expected_channel_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "profiles" / f"{self.profile}.json"
            old = self._profile()
            _write_private_json(destination, old)

            with self.assertRaisesRegex(OAuthProfileError, "requires --expected-channel-id"):
                _save_authorized_profile(
                    profile=self.profile,
                    config_root=root,
                    payload=self._profile(access_token="new-access"),
                    expected_channel_id=None,
                    replace_existing=True,
                )

            self.assertEqual(json.loads(destination.read_text()), old)


if __name__ == "__main__":
    unittest.main()
