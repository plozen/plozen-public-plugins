import json
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from python.kpop_shortform.research import evaluate_article_file
from python.kpop_shortform.script_generation import ScriptValidationError, build_script_draft
from python.kpop_shortform.tts import EncodedAudioArtifact
from python.kpop_shortform.script_providers import (
    AgentSuppliedScriptProvider,
    GeminiScriptProvider,
    ScriptProviderError,
)
from scripts.python_pipeline import main as run_pipeline


FIXTURE = Path(__file__).parent / "fixtures" / "article_valid.html"
ARTICLE_URL = "https://www.news.example/news/demox-rey"
SECRET = "test-only-gemini-key-never-log"


def valid_evidence():
    return evaluate_article_file(
        FIXTURE,
        article_url=ARTICLE_URL,
        topic="DEMOX Rey",
        auto_topic=True,
    )


def script_payload():
    return build_script_draft(valid_evidence(), language="en").to_dict()


def gemini_response(payload):
    return json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]
                    }
                }
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")


class AgentSuppliedScriptProviderTests(unittest.TestCase):
    def test_accepts_valid_supplied_json_script(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "script.json"
            path.write_text(json.dumps(script_payload()), encoding="utf-8")

            result = AgentSuppliedScriptProvider(path).generate(valid_evidence(), language="en")

        self.assertEqual(result.citations, (ARTICLE_URL,))
        self.assertTrue(result.narration)

    def test_rejects_invalid_schema(self):
        payload = script_payload()
        payload["estimatedSeconds"] = True
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "script.json"
            path.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(ScriptValidationError, "SCRIPT_SCHEMA_INVALID"):
                AgentSuppliedScriptProvider(path).generate(valid_evidence())

    def test_rejects_source_mismatch(self):
        payload = script_payload()
        payload["citations"] = ["https://wrong.example/article"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "script.json"
            path.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(ScriptValidationError, "SCRIPT_SOURCE_MISMATCH"):
                AgentSuppliedScriptProvider(path).generate(valid_evidence())

    def test_rejects_duplicate_json_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "script.json"
            path.write_text('{"hook":"first","hook":"second"}', encoding="utf-8")

            with self.assertRaisesRegex(ScriptProviderError, "AGENT_SCRIPT_JSON_INVALID"):
                AgentSuppliedScriptProvider(path).generate(valid_evidence())


class GeminiScriptProviderTests(unittest.TestCase):
    def test_korean_request_shares_editorial_guide_and_user_title(self):
        captured = {}
        title = "여전한 작사팀·작곡팀의 감각"
        payload = script_payload()
        payload.update(
            hook="이 소식은 아직 확인되지 않은 이야기임.",
            narration="이 소식은 아직 확인되지 않은 이야기임. 보도된 내용과 확인된 사실을 구분해야 하는 상황인 거임.",
            onScreenCopy=[title, "확인된 사실과 추측 구분"],
        )

        def fake_transport(_url, _headers, body, _timeout):
            captured.update(json.loads(body))
            return gemini_response(payload)

        provider = GeminiScriptProvider(
            execution_mode="unattended", api_key=SECRET,
            model="explicit-test-model", network_enabled=True,
            transport=fake_transport, editorial_title=title,
        )
        draft = provider.generate(valid_evidence(), language="ko")
        prompt = captured["contents"][0]["parts"][0]["text"]
        guide = (Path(__file__).parents[1] / "references" / "editorial-style.md").read_text()
        self.assertIn(guide, prompt)
        self.assertIn(json.dumps(title, ensure_ascii=False), prompt)
        self.assertTrue(draft.narration.startswith(draft.hook))
        self.assertEqual(draft.on_screen_copy[0], title)
        self.assertNotIn(SECRET, prompt)

    def test_network_is_disabled_without_explicit_opt_in(self):
        calls = []
        provider = GeminiScriptProvider(
            execution_mode="unattended",
            api_key=SECRET,
            model="explicit-test-model",
            transport=lambda *args: calls.append(args),
        )

        with self.assertRaisesRegex(ScriptProviderError, "GEMINI_NETWORK_DISABLED"):
            provider.generate(valid_evidence())
        self.assertEqual(calls, [])

    def test_requires_api_key(self):
        provider = GeminiScriptProvider(
            execution_mode="unattended",
            model="explicit-test-model",
            network_enabled=True,
        )

        with self.assertRaisesRegex(ScriptProviderError, "GEMINI_API_KEY_REQUIRED"):
            provider.generate(valid_evidence())

    def test_requires_explicit_model(self):
        provider = GeminiScriptProvider(
            execution_mode="unattended",
            api_key=SECRET,
            network_enabled=True,
        )

        with self.assertRaisesRegex(ScriptProviderError, "GEMINI_MODEL_REQUIRED"):
            provider.generate(valid_evidence())

    def test_rejects_malformed_provider_response(self):
        provider = GeminiScriptProvider(
            execution_mode="unattended",
            api_key=SECRET,
            model="explicit-test-model",
            network_enabled=True,
            transport=lambda *_: b"not json",
        )

        with self.assertRaisesRegex(ScriptProviderError, "GEMINI_RESPONSE_INVALID"):
            provider.generate(valid_evidence())

    def test_accepts_valid_fake_response_and_keeps_secret_redacted(self):
        captured = {}

        def fake_transport(url, headers, body, timeout):
            captured.update(url=url, headers=dict(headers), body=body, timeout=timeout)
            return gemini_response(script_payload())

        provider = GeminiScriptProvider(
            execution_mode="unattended",
            api_key=SECRET,
            model="explicit-test-model",
            network_enabled=True,
            transport=fake_transport,
        )
        result = provider.generate(valid_evidence(), language="en")

        self.assertEqual(result.citations, (ARTICLE_URL,))
        self.assertIn("https://generativelanguage.googleapis.com/", captured["url"])
        self.assertNotIn(SECRET, captured["url"])
        self.assertEqual(captured["headers"]["x-goog-api-key"], SECRET)
        self.assertNotIn(SECRET, repr(provider))
        self.assertNotIn(SECRET, repr(result))

    def test_transport_error_does_not_expose_secret(self):
        def failing_transport(*_args):
            raise RuntimeError(f"transport included credential {SECRET}")

        provider = GeminiScriptProvider(
            execution_mode="unattended",
            api_key=SECRET,
            model="explicit-test-model",
            network_enabled=True,
            transport=failing_transport,
        )

        with self.assertRaises(ScriptProviderError) as captured:
            provider.generate(valid_evidence())
        self.assertIn("GEMINI_TRANSPORT_FAILED", str(captured.exception))
        self.assertNotIn(SECRET, str(captured.exception))
        self.assertNotIn(SECRET, repr(captured.exception))

    def test_provider_defaults_to_manual_agent_and_blocks_gemini(self):
        calls = []
        provider = GeminiScriptProvider(
            api_key=SECRET,
            model="explicit-test-model",
            network_enabled=True,
            transport=lambda *args: calls.append(args),
        )

        with self.assertRaisesRegex(
            ScriptProviderError, "GEMINI_EXECUTION_MODE_FORBIDDEN"
        ):
            provider.generate(valid_evidence())
        self.assertEqual(calls, [])

    def test_blocks_script_response_that_echoes_configured_key(self):
        payload = script_payload()
        payload["hook"] = SECRET
        provider = GeminiScriptProvider(
            execution_mode="unattended",
            api_key=SECRET,
            model="explicit-test-model",
            network_enabled=True,
            transport=lambda *_: gemini_response(payload),
        )

        with self.assertRaises(ScriptProviderError) as captured:
            provider.generate(valid_evidence())
        self.assertIn("GEMINI_SECRET_IN_SCRIPT", str(captured.exception))
        self.assertNotIn(SECRET, str(captured.exception))


class ScriptProviderCliTests(unittest.TestCase):
    def _write_request(self, directory: Path) -> Path:
        payload = {
            "requestId": "script-provider-cli-001",
            "topicInput": "DEMOX Rey",
            "articleUrl": ARTICLE_URL,
            "publishTargets": ["youtube"],
            "scriptLanguage": "en",
        }
        request_file = directory / "request.json"
        request_file.write_text(json.dumps(payload), encoding="utf-8")
        return request_file

    def test_default_cli_remains_shadow_only_without_a_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request_file = self._write_request(root)
            output = io.StringIO()
            with redirect_stdout(output):
                status = run_pipeline(
                    [
                        "--input",
                        str(request_file),
                        "--article-fixture",
                        str(FIXTURE),
                        "--auto-topic",
                        "--receipt-dir",
                        str(root / "receipts"),
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual(result["status"], "SHADOW_READY")
        self.assertFalse(result["published"])
        self.assertEqual(result["publishGate"], "BLOCKED_SHADOW_ONLY")
        self.assertNotIn("scriptProvider", result)

    def test_agent_file_cli_keeps_receipt_redacted_and_shadow_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request_file = self._write_request(root)
            script_file = root / "script.json"
            script_file.write_text(json.dumps(script_payload()), encoding="utf-8")
            receipt_dir = root / "receipts"
            output = io.StringIO()
            with redirect_stdout(output):
                status = run_pipeline(
                    [
                        "--input",
                        str(request_file),
                        "--article-fixture",
                        str(FIXTURE),
                        "--auto-topic",
                        "--receipt-dir",
                        str(receipt_dir),
                        "--script-provider",
                        "agent-supplied",
                        "--agent-script-file",
                        str(script_file),
                    ]
                )

            result = json.loads(output.getvalue())
            receipt = Path(result["receiptPath"]).read_text(encoding="utf-8")

        self.assertEqual(status, 0)
        self.assertEqual(result["status"], "SHADOW_READY")
        self.assertFalse(result["published"])
        self.assertEqual(result["scriptProvider"], "agent-supplied")
        self.assertEqual(result["script"]["citations"], [ARTICLE_URL])
        self.assertNotIn(SECRET, receipt)
        self.assertNotIn("gemini_api_key", receipt.lower())

    def test_gemini_cli_fails_closed_without_network_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request_file = self._write_request(root)
            output = io.StringIO()
            with patch(
                "scripts.python_pipeline.load_runtime_credentials",
                side_effect=AssertionError("credentials must not be read without opt-in"),
            ), redirect_stdout(output):
                status = run_pipeline(
                    [
                        "--input",
                        str(request_file),
                        "--article-fixture",
                        str(FIXTURE),
                        "--auto-topic",
                        "--receipt-dir",
                        str(root / "receipts"),
                        "--execution-mode",
                        "unattended",
                        "--run-mode",
                        "integration",
                        "--script-provider",
                        "gemini",
                        "--gemini-model",
                        "explicit-test-model",
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(status, 2)
        self.assertEqual(result["status"], "VALIDATION_FAILED")
        self.assertIn("GEMINI_NETWORK_OPT_IN_REQUIRED", result["error"])

    def test_agent_script_can_use_opt_in_google_tts_only_in_integration_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request_file = self._write_request(root)
            script_file = root / "script.json"
            script_file.write_text(json.dumps(script_payload()), encoding="utf-8")
            output = io.StringIO()
            artifact = EncodedAudioArtifact(
                path=root / "audio.wav",
                format="wav",
                audio_encoding="LINEAR16",
                voice_name="en-US-Standard-A",
                language_code="en-US",
                sha256="test-sha256",
                size_bytes=42,
            )
            with patch("scripts.python_pipeline.GoogleCloudTTSAdapter") as adapter_cls, redirect_stdout(output):
                adapter_cls.return_value.synthesize.return_value = artifact
                status = run_pipeline(
                    [
                        "--input", str(request_file),
                        "--article-fixture", str(FIXTURE),
                        "--auto-topic",
                        "--receipt-dir", str(root / "receipts"),
                        "--run-mode", "integration",
                        "--script-provider", "agent-supplied",
                        "--agent-script-file", str(script_file),
                        "--google-tts-output-dir", str(root / "audio"),
                        "--google-tts-voice-name", "en-US-Standard-A",
                        "--google-tts-language-code", "en-US",
                        "--allow-google-tts-network",
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual(result["status"], "INTEGRATION_READY")
        self.assertEqual(result["audio"]["voiceName"], "en-US-Standard-A")
        adapter_cls.assert_called_once_with(allow_network=True)

    def test_google_tts_is_blocked_outside_integration_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request_file = self._write_request(root)
            script_file = root / "script.json"
            script_file.write_text(json.dumps(script_payload()), encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                status = run_pipeline(
                    [
                        "--input", str(request_file),
                        "--article-fixture", str(FIXTURE),
                        "--auto-topic",
                        "--script-provider", "agent-supplied",
                        "--agent-script-file", str(script_file),
                        "--google-tts-output-dir", str(root / "audio"),
                        "--google-tts-voice-name", "en-US-Standard-A",
                        "--google-tts-language-code", "en-US",
                        "--allow-google-tts-network",
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(status, 2)
        self.assertIn("Google TTS is available only", result["error"])


if __name__ == "__main__":
    unittest.main()
