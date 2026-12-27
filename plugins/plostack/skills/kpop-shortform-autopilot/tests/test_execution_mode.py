import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from python.kpop_shortform import script_providers
from python.kpop_shortform.research import evaluate_article_file
from python.kpop_shortform.script_generation import build_script_draft
from scripts.python_pipeline import main as run_pipeline


SKILL_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "article_valid.html"
ARTICLE_URL = "https://www.news.example/news/demox-rey"
FAKE_API_KEY = "test-only-shortform-provider-key"


def valid_script_payload():
    evidence = evaluate_article_file(
        FIXTURE,
        article_url=ARTICLE_URL,
        topic="DEMOX Rey",
        auto_topic=True,
    )
    return build_script_draft(evidence, language="en").to_dict()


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


class ExecutionModeTests(unittest.TestCase):
    def _write_request(self, directory: Path) -> Path:
        request_file = directory / "request.json"
        request_file.write_text(
            json.dumps(
                {
                    "requestId": "execution-mode-test-001",
                    "topicInput": "DEMOX Rey",
                    "articleUrl": ARTICLE_URL,
                    "publishTargets": ["youtube"],
                    "scriptLanguage": "en",
                }
            ),
            encoding="utf-8",
        )
        return request_file

    def _run(self, directory: Path, *extra_args: str):
        request_file = self._write_request(directory)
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
                    str(directory / "receipts"),
                    *extra_args,
                ]
            )
        return status, json.loads(output.getvalue()), output.getvalue()

    def test_default_execution_mode_is_manual_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "scripts.python_pipeline.load_runtime_credentials",
                side_effect=AssertionError("credentials must not be read"),
            ):
                status, result, _ = self._run(
                    Path(temporary), "--script-provider", "gemini"
                )

        self.assertEqual(status, 2)
        self.assertEqual(result["status"], "VALIDATION_FAILED")
        self.assertIn("GEMINI_EXECUTION_MODE_FORBIDDEN", result["error"])

    def test_manual_agent_blocks_gemini_even_with_both_opt_ins(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "scripts.python_pipeline.load_runtime_credentials",
                side_effect=AssertionError("credentials must not be read"),
            ):
                status, result, _ = self._run(
                    Path(temporary),
                    "--execution-mode",
                    "manual-agent",
                    "--script-provider",
                    "gemini",
                    "--gemini-model",
                    "fake-model",
                    "--allow-gemini-network",
                )

        self.assertEqual(status, 2)
        self.assertIn("GEMINI_EXECUTION_MODE_FORBIDDEN", result["error"])

    def test_unattended_model_without_network_opt_in_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "scripts.python_pipeline.load_runtime_credentials",
                side_effect=AssertionError("credentials must not be read"),
            ):
                status, result, _ = self._run(
                    Path(temporary),
                    "--execution-mode",
                    "unattended",
                    "--run-mode",
                    "integration",
                    "--script-provider",
                    "gemini",
                    "--gemini-model",
                    "fake-model",
                )

        self.assertEqual(status, 2)
        self.assertIn("GEMINI_NETWORK_OPT_IN_REQUIRED", result["error"])

    def test_unattended_without_gemini_options_keeps_shadow_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "scripts.python_pipeline.load_runtime_credentials",
                side_effect=AssertionError("credentials must not be read"),
            ):
                status, result, _ = self._run(
                    Path(temporary),
                    "--execution-mode",
                    "unattended",
                    "--run-mode",
                    "integration",
                    "--script-provider",
                    "gemini",
                )

        self.assertEqual(status, 0)
        self.assertEqual(result["status"], "INTEGRATION_READY")
        self.assertFalse(result["published"])
        self.assertNotIn("scriptProvider", result)

    def test_unattended_valid_opt_ins_use_fake_transport(self):
        transport_calls = []

        def fake_transport(url, _headers, _body, _timeout):
            transport_calls.append(url)
            return gemini_response(valid_script_payload())

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with (
                patch(
                    "scripts.python_pipeline.load_runtime_credentials",
                    return_value=SimpleNamespace(gemini_api_key=FAKE_API_KEY),
                ),
                patch.object(
                    script_providers, "_https_transport", fake_transport
                ),
            ):
                status, result, stdout = self._run(
                    directory,
                    "--execution-mode",
                    "unattended",
                    "--run-mode",
                    "integration",
                    "--script-provider",
                    "gemini",
                    "--gemini-model",
                    "fake-model",
                    "--allow-gemini-network",
                )
            receipt = Path(result["receiptPath"]).read_text(encoding="utf-8")

        self.assertEqual(status, 0)
        self.assertEqual(result["status"], "INTEGRATION_READY")
        self.assertFalse(result["published"])
        self.assertEqual(result["scriptProvider"], "gemini")
        self.assertEqual(result["scriptModel"], "fake-model")
        self.assertEqual(len(transport_calls), 1)
        self.assertNotIn(FAKE_API_KEY, stdout)
        self.assertNotIn(FAKE_API_KEY, receipt)

    def test_shadow_mode_blocks_gemini_before_reading_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "scripts.python_pipeline.load_runtime_credentials",
                side_effect=AssertionError("credentials must not be read"),
            ):
                status, result, _ = self._run(
                    Path(temporary),
                    "--execution-mode",
                    "unattended",
                    "--script-provider",
                    "gemini",
                    "--gemini-model",
                    "fake-model",
                    "--allow-gemini-network",
                )

        self.assertEqual(status, 2)
        self.assertIn("GEMINI_SHADOW_FORBIDDEN", result["error"])

    def test_agent_script_file_is_available_in_both_modes(self):
        payload = json.dumps(valid_script_payload())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for mode in ("manual-agent", "unattended"):
                with self.subTest(mode=mode):
                    directory = root / mode
                    directory.mkdir()
                    script_file = directory / "agent-script.json"
                    script_file.write_text(payload, encoding="utf-8")
                    status, result, _ = self._run(
                        directory,
                        "--execution-mode",
                        mode,
                        "--script-provider",
                        "agent-supplied",
                        "--agent-script-file",
                        str(script_file),
                    )

                    self.assertEqual(status, 0)
                    self.assertEqual(result["scriptProvider"], "agent-supplied")
                    self.assertEqual(result["script"]["citations"], [ARTICLE_URL])
                    self.assertFalse(result["published"])


if __name__ == "__main__":
    unittest.main()
