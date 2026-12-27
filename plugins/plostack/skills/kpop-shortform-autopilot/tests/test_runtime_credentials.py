import os
import tempfile
import unittest
from pathlib import Path

from python.kpop_shortform.runtime_config import (
    RuntimeConfigError,
    initialize_runtime_config,
    load_runtime_credentials,
    set_runtime_credential,
)
from python.kpop_shortform.youtube_oauth import (
    YouTubeOAuthRuntimeError,
    load_youtube_access_credentials,
)


class RuntimeCredentialTests(unittest.TestCase):
    def test_private_runtime_file_reports_only_presence(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "runtime.env"
            initialize_runtime_config(path=config)
            set_runtime_credential(provider="gemini", value="gemini-test-secret", path=config)

            credentials = load_runtime_credentials(path=config, required=("gemini",))

            self.assertEqual(credentials.configured(), {
                "gemini": True,
                "googleTts": False,
                "openai": False,
                "brave": False,
                "googleCse": False,
            })
            self.assertNotIn("gemini-test-secret", repr(credentials))
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)

    def test_environment_overrides_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "runtime.env"
            initialize_runtime_config(path=config)
            set_runtime_credential(provider="brave", value="file-secret", path=config)

            credentials = load_runtime_credentials(
                path=config,
                environment={"KPOP_BRAVE_API_KEY": "env-secret"},
                required=("brave",),
            )

            self.assertTrue(credentials.configured()["brave"])
            self.assertNotIn("env-secret", repr(credentials))

    def test_rejects_insecure_runtime_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "runtime.env"
            config.write_text("KPOP_GEMINI_API_KEY=test\n", encoding="utf-8")
            os.chmod(config, 0o644)

            with self.assertRaisesRegex(RuntimeConfigError, "must not be accessible"):
                load_runtime_credentials(path=config)

    def test_missing_required_provider_does_not_leak_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "runtime.env"
            initialize_runtime_config(path=config)

            with self.assertRaisesRegex(RuntimeConfigError, "missing required provider credential"):
                load_runtime_credentials(path=config, required=("gemini",))


class YouTubeOAuthRuntimeTests(unittest.TestCase):
    def _write_json(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        path.write_text(__import__("json").dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)

    def _profile(self, *, channel_id: str = "test-channel-id", expires_at: int = 9_999_999_999) -> dict:
        return {
            "schemaVersion": 1,
            "profile": "kpop-shortform",
            "channel": {"id": channel_id, "title": "Demo Channel"},
            "token": {
                "accessToken": "access-test-secret",
                "refreshToken": "refresh-test-secret",
                "expiresAt": expires_at,
            },
        }

    def test_loads_verified_global_profile_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_json(root / "profiles" / "kpop-shortform.json", self._profile())

            credentials = load_youtube_access_credentials(root=root, expected_channel_id="test-channel-id", now=1_000)

            self.assertEqual(credentials.profile, "kpop-shortform")
            self.assertEqual(credentials.channel_id, "test-channel-id")
            self.assertNotIn("access-test-secret", repr(credentials))

    def test_blocks_wrong_channel_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_json(root / "profiles" / "kpop-shortform.json", self._profile(channel_id="UC-wrong"))

            with self.assertRaisesRegex(YouTubeOAuthRuntimeError, "does not match"):
                load_youtube_access_credentials(root=root, expected_channel_id="test-channel-id", now=1_000)

    def test_expired_token_needs_explicit_live_network(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_json(root / "profiles" / "kpop-shortform.json", self._profile(expires_at=1_000))

            with self.assertRaisesRegex(YouTubeOAuthRuntimeError, "refresh is required"):
                load_youtube_access_credentials(root=root, expected_channel_id="test-channel-id", now=1_000)
