import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from python.kpop_shortform.openai_tts import OpenAITTSAdapter, OpenAITTSError
from python.kpop_shortform.runtime_config import RuntimeConfigError


TEST_KEY = "synthetic-openai-key-for-unit-tests-only"
SAMPLE_AUDIO = b"synthetic mp3 bytes"


class OpenAITTSAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.output_dir = Path(self.temp_dir.name) / "audio-output"

    def configured_loader(self, key=TEST_KEY):
        return patch(
            "python.kpop_shortform.openai_tts.load_runtime_credentials",
            return_value=SimpleNamespace(openai_api_key=key),
        )

    def synthesize(self, adapter, **kwargs):
        options = {
            "output_dir": self.output_dir,
            "request_id": "openai-tts-test-001",
        }
        options.update(kwargs)
        return adapter.synthesize("오늘의 케이팝 뉴스입니다.", **options)

    def test_sends_speech_request_and_writes_mp3(self):
        captured = {}

        def fake_transport(url, headers, body, timeout):
            captured.update(url=url, headers=dict(headers), body=body, timeout=timeout)
            return SAMPLE_AUDIO

        adapter = OpenAITTSAdapter(allow_network=True, transport=fake_transport)
        with self.configured_loader() as loader:
            artifact = self.synthesize(adapter)

        loader.assert_called_once_with(required=("openai",))
        self.assertEqual(captured["url"], "https://api.openai.com/v1/audio/speech")
        self.assertEqual(captured["headers"]["Authorization"], f"Bearer {TEST_KEY}")
        body = json.loads(captured["body"])
        self.assertEqual(body["model"], "tts-1-hd")
        self.assertEqual(body["voice"], "nova")
        self.assertEqual(body["response_format"], "mp3")
        self.assertNotIn("instructions", body)
        self.assertEqual(artifact.path.read_bytes(), SAMPLE_AUDIO)
        self.assertEqual(artifact.format, "mp3")
        self.assertEqual(artifact.audio_encoding, "MP3")
        self.assertEqual(artifact.language_code, "ko-KR")
        self.assertEqual(artifact.sha256, hashlib.sha256(SAMPLE_AUDIO).hexdigest())
        self.assertNotIn(TEST_KEY, repr(adapter))
        self.assertNotIn(TEST_KEY, repr(artifact))
        self.assertNotIn(TEST_KEY, json.dumps(artifact.to_dict()))

    def test_gpt_4o_mini_tts_keeps_korean_instructions(self):
        captured = {}

        def fake_transport(_url, _headers, body, _timeout):
            captured.update(json.loads(body))
            return SAMPLE_AUDIO

        adapter = OpenAITTSAdapter(allow_network=True, transport=fake_transport)
        with self.configured_loader():
            self.synthesize(adapter, model="gpt-4o-mini-tts", voice="marin")

        self.assertIn("한국어 케이팝 연예 뉴스 앵커", captured["instructions"])

    def test_network_is_disabled_without_reading_credentials(self):
        calls = []
        adapter = OpenAITTSAdapter(transport=lambda *args: calls.append(args))
        with patch("python.kpop_shortform.openai_tts.load_runtime_credentials") as loader:
            with self.assertRaisesRegex(OpenAITTSError, "OPENAI_TTS_NETWORK_DISABLED"):
                self.synthesize(adapter)
        loader.assert_not_called()
        self.assertEqual(calls, [])

    def test_missing_key_fails_before_transport(self):
        calls = []
        adapter = OpenAITTSAdapter(
            allow_network=True,
            transport=lambda *args: calls.append(args),
        )
        with patch(
            "python.kpop_shortform.openai_tts.load_runtime_credentials",
            side_effect=RuntimeConfigError("missing required provider credential(s): openai"),
        ) as loader:
            with self.assertRaisesRegex(OpenAITTSError, "OPENAI_TTS_API_KEY_REQUIRED"):
                self.synthesize(adapter)
        loader.assert_called_once_with(required=("openai",))
        self.assertEqual(calls, [])

    def test_http_failure_is_sanitized(self):
        response_stream = io.BytesIO(TEST_KEY.encode())

        def failing_transport(url, _headers, _body, _timeout):
            raise HTTPError(url, 503, f"failure containing {TEST_KEY}", None, response_stream)

        adapter = OpenAITTSAdapter(allow_network=True, transport=failing_transport)
        with self.configured_loader():
            with self.assertRaises(OpenAITTSError) as captured:
                self.synthesize(adapter)
        self.assertIn("OPENAI_TTS_HTTP_FAILURE", str(captured.exception))
        self.assertNotIn(TEST_KEY, str(captured.exception))

    def test_invalid_parameters_fail_before_credentials(self):
        adapter = OpenAITTSAdapter(allow_network=True, transport=lambda *_: SAMPLE_AUDIO)
        with patch("python.kpop_shortform.openai_tts.load_runtime_credentials") as loader:
            for options in (
                {"voice": "bad voice"},
                {"response_format": "ogg"},
                {"speed": 9.0},
            ):
                with self.subTest(options=options):
                    with self.assertRaises(OpenAITTSError):
                        self.synthesize(adapter, **options)
        loader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
