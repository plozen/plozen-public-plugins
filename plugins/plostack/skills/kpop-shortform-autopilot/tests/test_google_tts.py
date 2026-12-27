import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from types import SimpleNamespace

from python.kpop_shortform.google_tts import (
    GoogleCloudTTSAdapter,
    GoogleCloudTTSError,
)
from python.kpop_shortform.runtime_config import RuntimeConfigError


TEST_KEY = "synthetic-google-tts-key-for-unit-tests-only"
SAMPLE_AUDIO = b"synthetic audio bytes"
TEXT = "Short Korean TTS sample."
VOICE = "en-US-Standard-A"
LANGUAGE = "en-US"


def response_body(*, audio_content=base64.b64encode(SAMPLE_AUDIO).decode("ascii")):
    return json.dumps({"audioContent": audio_content}).encode("utf-8")


class GoogleCloudTTSAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.output_dir = Path(self.temp_dir.name) / "audio-output"

    def configured_loader(self, key=TEST_KEY):
        return patch(
            "python.kpop_shortform.google_tts.load_runtime_credentials",
            return_value=SimpleNamespace(google_tts_api_key=key),
        )

    def synthesize(self, adapter, *, text=TEXT, voice_name=VOICE, language_code=LANGUAGE,
                   audio_encoding="LINEAR16", output_dir=None):
        return adapter.synthesize(
            text,
            voice_name=voice_name,
            language_code=language_code,
            audio_encoding=audio_encoding,
            output_dir=self.output_dir if output_dir is None else output_dir,
            request_id="google-tts-test-001",
        )

    def test_sends_valid_request_and_atomically_writes_external_artifact(self):
        captured = {}

        def fake_transport(url, headers, body, timeout):
            captured.update(url=url, headers=dict(headers), body=body, timeout=timeout)
            return response_body()

        adapter = GoogleCloudTTSAdapter(allow_network=True, transport=fake_transport)
        with self.configured_loader() as loader:
            artifact = self.synthesize(adapter)

        loader.assert_called_once_with(required=("googleTts",))
        self.assertEqual(captured["url"], "https://texttospeech.googleapis.com/v1/text:synthesize")
        self.assertEqual(captured["headers"]["x-goog-api-key"], TEST_KEY)
        self.assertNotIn(TEST_KEY, captured["url"])
        self.assertEqual(captured["headers"]["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(
            json.loads(captured["body"]),
            {
                "input": {"text": TEXT},
                "voice": {"languageCode": LANGUAGE, "name": VOICE},
                "audioConfig": {"audioEncoding": "LINEAR16", "speakingRate": 1.1},
            },
        )
        self.assertEqual(artifact.path.read_bytes(), SAMPLE_AUDIO)
        self.assertEqual(artifact.path.parent, self.output_dir)
        self.assertEqual(artifact.format, "wav")
        self.assertEqual(artifact.audio_encoding, "LINEAR16")
        self.assertEqual(artifact.sha256, hashlib.sha256(SAMPLE_AUDIO).hexdigest())
        self.assertEqual(artifact.size_bytes, len(SAMPLE_AUDIO))
        self.assertEqual(artifact.to_dict()["voiceName"], VOICE)
        self.assertFalse(list(self.output_dir.glob(".*.tmp")))
        self.assertNotIn(TEST_KEY, repr(adapter))
        self.assertNotIn(TEST_KEY, repr(artifact))
        self.assertNotIn(TEST_KEY, json.dumps(artifact.to_dict()))

    def test_network_is_disabled_by_default_without_reading_credentials(self):
        calls = []
        adapter = GoogleCloudTTSAdapter(transport=lambda *args: calls.append(args))
        with patch(
            "python.kpop_shortform.google_tts.load_runtime_credentials"
        ) as loader:
            with self.assertRaisesRegex(GoogleCloudTTSError, "GOOGLE_TTS_NETWORK_DISABLED"):
                self.synthesize(adapter)

        loader.assert_not_called()
        self.assertEqual(calls, [])

    def test_missing_key_fails_before_transport(self):
        calls = []
        adapter = GoogleCloudTTSAdapter(
            allow_network=True,
            transport=lambda *args: calls.append(args),
        )
        with patch(
            "python.kpop_shortform.google_tts.load_runtime_credentials",
            side_effect=RuntimeConfigError("missing required provider credential(s): googleTts"),
        ) as loader:
            with self.assertRaises(GoogleCloudTTSError) as captured:
                self.synthesize(adapter)

        loader.assert_called_once_with(required=("googleTts",))
        self.assertIn("GOOGLE_TTS_API_KEY_REQUIRED", str(captured.exception))
        self.assertNotIn(TEST_KEY, str(captured.exception))
        self.assertEqual(calls, [])

    def test_malformed_json_fails_without_echoing_response(self):
        adapter = GoogleCloudTTSAdapter(
            allow_network=True,
            transport=lambda *_: b"not-json " + TEST_KEY.encode(),
        )
        with self.configured_loader():
            with self.assertRaises(GoogleCloudTTSError) as captured:
                self.synthesize(adapter)

        self.assertIn("GOOGLE_TTS_RESPONSE_INVALID", str(captured.exception))
        self.assertNotIn(TEST_KEY, str(captured.exception))

    def test_missing_audio_content_is_rejected(self):
        adapter = GoogleCloudTTSAdapter(
            allow_network=True,
            transport=lambda *_: b'{"unexpected":"value"}',
        )
        with self.configured_loader():
            with self.assertRaisesRegex(GoogleCloudTTSError, "GOOGLE_TTS_AUDIO_MISSING"):
                self.synthesize(adapter)

    def test_invalid_base64_is_rejected(self):
        adapter = GoogleCloudTTSAdapter(
            allow_network=True,
            transport=lambda *_: response_body(audio_content="***invalid***"),
        )
        with self.configured_loader():
            with self.assertRaisesRegex(GoogleCloudTTSError, "GOOGLE_TTS_AUDIO_INVALID"):
                self.synthesize(adapter)

    def test_http_failure_is_sanitized(self):
        response_stream = io.BytesIO(TEST_KEY.encode())

        def failing_transport(url, _headers, _body, _timeout):
            raise HTTPError(
                url,
                503,
                f"service failure containing {TEST_KEY}",
                hdrs=None,
                fp=response_stream,
            )

        adapter = GoogleCloudTTSAdapter(allow_network=True, transport=failing_transport)
        with self.configured_loader():
            with self.assertRaises(GoogleCloudTTSError) as captured:
                self.synthesize(adapter)

        self.assertIn("GOOGLE_TTS_HTTP_FAILURE", str(captured.exception))
        self.assertNotIn(TEST_KEY, str(captured.exception))
        self.assertNotIn(TEST_KEY, repr(captured.exception))
        self.assertTrue(response_stream.closed)

    def test_empty_or_oversized_text_fails_before_credentials_and_transport(self):
        calls = []
        adapter = GoogleCloudTTSAdapter(
            allow_network=True,
            transport=lambda *args: calls.append(args),
        )
        with patch(
            "python.kpop_shortform.google_tts.load_runtime_credentials"
        ) as loader:
            for text in (" \n ", "가" * 1700):
                with self.subTest(text_length=len(text)):
                    with self.assertRaises(GoogleCloudTTSError):
                        self.synthesize(adapter, text=text)

        loader.assert_not_called()
        self.assertEqual(calls, [])

    def test_voice_language_and_encoding_are_validated(self):
        adapter = GoogleCloudTTSAdapter(allow_network=True, transport=lambda *_: response_body())
        invalid_inputs = (
            {"voice_name": "bad voice"},
            {"language_code": "en--US"},
            {"audio_encoding": "PCM"},
        )
        with patch(
            "python.kpop_shortform.google_tts.load_runtime_credentials"
        ) as loader:
            for options in invalid_inputs:
                with self.subTest(options=options):
                    with self.assertRaises(GoogleCloudTTSError):
                        self.synthesize(adapter, **options)

        loader.assert_not_called()

    def test_source_tree_output_is_blocked_before_network(self):
        calls = []
        adapter = GoogleCloudTTSAdapter(
            allow_network=True,
            transport=lambda *args: calls.append(args),
        )
        source_directory = Path(__file__).resolve().parents[1] / "tests"
        with patch(
            "python.kpop_shortform.google_tts.load_runtime_credentials"
        ) as loader:
            with self.assertRaisesRegex(GoogleCloudTTSError, "GOOGLE_TTS_OUTPUT_INVALID"):
                self.synthesize(adapter, output_dir=source_directory)

        loader.assert_not_called()
        self.assertEqual(calls, [])

    def test_duplicate_json_keys_are_rejected(self):
        adapter = GoogleCloudTTSAdapter(
            allow_network=True,
            transport=lambda *_: b'{"audioContent":"YQ==","audioContent":"Yg=="}',
        )
        with self.configured_loader():
            with self.assertRaisesRegex(GoogleCloudTTSError, "GOOGLE_TTS_RESPONSE_INVALID"):
                self.synthesize(adapter)


if __name__ == "__main__":
    unittest.main()
