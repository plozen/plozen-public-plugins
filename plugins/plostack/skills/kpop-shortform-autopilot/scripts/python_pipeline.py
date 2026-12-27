#!/usr/bin/env python3
"""Run the non-publishing Python shadow pipeline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Allow direct execution from any working directory without installation.
SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from python.kpop_shortform.receipts import write_receipt  # noqa: E402
from python.kpop_shortform.research import evaluate_article_file  # noqa: E402
from python.kpop_shortform.runtime_config import load_runtime_credentials  # noqa: E402
from python.kpop_shortform.google_tts import GoogleCloudTTSAdapter  # noqa: E402
from python.kpop_shortform.script_generation import ScriptDraft  # noqa: E402
from python.kpop_shortform.script_providers import (  # noqa: E402
    AgentSuppliedScriptProvider,
    GeminiScriptProvider,
    MANUAL_AGENT_EXECUTION_MODE,
    SCRIPT_EXECUTION_MODES,
    ScriptProvider,
    ScriptProviderError,
    UNATTENDED_EXECUTION_MODE,
)
from python.kpop_shortform.shadow import build_shadow_result  # noqa: E402
from python.kpop_shortform.tts import FakeTTSAdapter  # noqa: E402


def _load_payload(path: str) -> dict[str, Any]:
    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("input JSON must be an object")
    return value


def _receipt_payload(result: dict[str, Any]) -> dict[str, Any]:
    request = result["request"]
    metadata = result["metadata"]
    receipt: dict[str, Any] = {
        "requestId": request["request_id"],
        "idempotencyKey": request["idempotency_key"],
        "clientVersion": request["client_version"],
        "status": result["status"],
        "executionMode": result["executionMode"],
        "published": result["published"],
        "publishGate": result["publishGate"],
        "request": request,
        "metadata": {
            "sourceDomain": metadata["sourceDomain"],
            "hashtags": metadata["hashtags"],
        },
    }
    if "script" in result:
        script = result["script"]
        receipt["script"] = {
            "citations": script["citations"],
            "estimatedSeconds": script["estimatedSeconds"],
        }
        if "scriptProvider" in result:
            receipt["scriptProvider"] = result["scriptProvider"]
        if "scriptModel" in result:
            receipt["scriptModel"] = result["scriptModel"]
    if "audio" in result:
        audio = result["audio"]
        receipt["audio"] = {
            key: audio[key]
            for key in (
                "path",
                "sha256",
                "durationSeconds",
                "sizeBytes",
                "format",
                "audioEncoding",
                "voiceName",
                "languageCode",
            )
            if key in audio
        }
    return receipt


def _script_provider(args: argparse.Namespace) -> ScriptProvider | None:
    provider_name = args.script_provider
    has_gemini_options = args.gemini_model is not None or args.allow_gemini_network
    has_provider_options = any(
        (
            args.agent_script_file is not None,
            has_gemini_options,
        )
    )
    if args.execution_mode == MANUAL_AGENT_EXECUTION_MODE and (
        provider_name == "gemini"
        or (provider_name is None and has_gemini_options)
    ):
        raise ScriptProviderError(
            "GEMINI_EXECUTION_MODE_FORBIDDEN",
            "Gemini script generation is available only in unattended mode",
        )

    if args.run_mode == "shadow" and provider_name == "gemini":
        raise ScriptProviderError(
            "GEMINI_SHADOW_FORBIDDEN",
            "Gemini is available only in the explicit integration run mode",
        )

    if provider_name is None:
        if has_provider_options:
            raise ValueError("select --script-provider to use provider-specific options")
        return None

    if provider_name == "agent-supplied":
        if args.agent_script_file is None:
            raise ValueError("--agent-script-file is required for agent-supplied scripts")
        if args.gemini_model is not None or args.allow_gemini_network:
            raise ValueError("Gemini options cannot be used with agent-supplied scripts")
        return AgentSuppliedScriptProvider(args.agent_script_file)

    if args.agent_script_file is not None:
        raise ValueError("--agent-script-file cannot be used with the Gemini provider")
    if args.execution_mode != UNATTENDED_EXECUTION_MODE:
        raise ScriptProviderError(
            "GEMINI_EXECUTION_MODE_FORBIDDEN",
            "Gemini script generation is available only in unattended mode",
        )
    if not args.gemini_model and not args.allow_gemini_network:
        return None
    if not args.gemini_model:
        raise ScriptProviderError(
            "GEMINI_MODEL_REQUIRED", "provide an explicit Gemini model name"
        )
    if not args.allow_gemini_network:
        raise ScriptProviderError(
            "GEMINI_NETWORK_OPT_IN_REQUIRED",
            "--allow-gemini-network is required in unattended mode",
        )

    credentials = load_runtime_credentials(required=("gemini",))
    return GeminiScriptProvider(
        execution_mode=args.execution_mode,
        api_key=credentials.gemini_api_key,
        model=args.gemini_model,
        network_enabled=True,
    )


def _apply_script_provider(
    result: dict[str, Any],
    *,
    provider: ScriptProvider,
    provider_name: str,
    article_fixture: Path | None,
    auto_topic: bool,
    language: str,
    tts_output_dir: Path | None,
    google_tts_options: dict[str, str] | None,
    model: str | None = None,
) -> None:
    if article_fixture is None:
        raise ValueError("--article-fixture is required when selecting a script provider")
    request = result["request"]
    article_url = request["article_url"]
    if not article_url:
        raise ValueError("articleUrl is required when selecting a script provider")
    evidence = evaluate_article_file(
        article_fixture,
        article_url=article_url,
        topic=request["topic"],
        auto_topic=(request["topic_mode"] == "auto") if auto_topic else None,
    )
    draft: ScriptDraft = provider.generate(evidence, language=language)
    result["script"] = draft.to_dict()
    result["scriptProvider"] = provider_name
    if model is not None:
        result["scriptModel"] = model
    if tts_output_dir is not None:
        audio = FakeTTSAdapter().synthesize(
            draft.narration,
            output_dir=tts_output_dir,
            request_id=request["request_id"],
        )
        result["audio"] = audio.to_dict()
    if google_tts_options is not None:
        audio = GoogleCloudTTSAdapter(allow_network=True).synthesize(
            draft.narration,
            voice_name=google_tts_options["voiceName"],
            language_code=google_tts_options["languageCode"],
            audio_encoding=google_tts_options["audioEncoding"],
            output_dir=google_tts_options["outputDir"],
            request_id=request["request_id"],
        )
        result["audio"] = audio.to_dict()


def _google_tts_options(args: argparse.Namespace) -> dict[str, str] | None:
    values = {
        "outputDir": args.google_tts_output_dir,
        "voiceName": args.google_tts_voice_name,
        "languageCode": args.google_tts_language_code,
    }
    requested = args.allow_google_tts_network or any(value is not None for value in values.values())
    if not requested:
        return None
    if args.run_mode != "integration":
        raise ValueError("Google TTS is available only in --run-mode integration")
    if args.script_provider is None:
        raise ValueError("Google TTS requires a validated --script-provider")
    if not args.allow_google_tts_network:
        raise ValueError("--allow-google-tts-network is required for Google TTS")
    missing = [key for key, value in values.items() if value is None]
    if missing:
        raise ValueError(f"Google TTS requires: {', '.join(missing)}")
    if args.fake_tts_dir is not None:
        raise ValueError("--fake-tts-dir cannot be combined with Google TTS")
    return {
        "outputDir": str(values["outputDir"]),
        "voiceName": str(values["voiceName"]),
        "languageCode": str(values["languageCode"]),
        "audioEncoding": args.google_tts_audio_encoding,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build K-pop Shorts metadata without publishing."
    )
    parser.add_argument(
        "--input",
        default="-",
        help="JSON file path, or '-' for stdin (default).",
    )
    parser.add_argument(
        "--article-fixture",
        type=Path,
        help="Optional local HTML fixture to pass through the evidence gate.",
    )
    parser.add_argument(
        "--auto-topic",
        action="store_true",
        help="Require rumor or official-response evidence for the fixture.",
    )
    parser.add_argument(
        "--fake-tts-dir",
        type=Path,
        help="Optional external directory for deterministic fake WAV output.",
    )
    parser.add_argument(
        "--run-mode",
        choices=("shadow", "integration"),
        default="shadow",
        help="shadow never contacts providers; integration permits explicitly opted-in providers.",
    )
    parser.add_argument(
        "--execution-mode",
        choices=SCRIPT_EXECUTION_MODES,
        default=MANUAL_AGENT_EXECUTION_MODE,
        help="Execution policy for script providers (default: manual-agent).",
    )
    parser.add_argument(
        "--script-provider",
        choices=("agent-supplied", "gemini"),
        help="Optional validated script provider; omitted keeps the existing shadow path.",
    )
    parser.add_argument(
        "--agent-script-file",
        type=Path,
        help="External JSON file containing the agent-authored script.",
    )
    parser.add_argument(
        "--gemini-model",
        help="Explicit Gemini model name; required when selecting Gemini.",
    )
    parser.add_argument(
        "--allow-gemini-network",
        action="store_true",
        help="Explicitly permit the selected Gemini provider to make an HTTPS request.",
    )
    parser.add_argument(
        "--google-tts-output-dir",
        type=Path,
        help="External directory for opt-in Google TTS audio output.",
    )
    parser.add_argument(
        "--google-tts-voice-name",
        help="Explicit Google Cloud TTS voice name.",
    )
    parser.add_argument(
        "--google-tts-language-code",
        help="Explicit Google Cloud TTS language code.",
    )
    parser.add_argument(
        "--google-tts-audio-encoding",
        default="LINEAR16",
        help="Google Cloud TTS audio encoding (default: LINEAR16).",
    )
    parser.add_argument(
        "--allow-google-tts-network",
        action="store_true",
        help="Explicitly permit one Google Cloud TTS HTTPS request in integration mode.",
    )
    parser.add_argument(
        "--receipt-dir",
        type=Path,
        help="Optional external directory for the redacted receipt.",
    )
    args = parser.parse_args(argv)

    try:
        payload = _load_payload(args.input)
        provider = _script_provider(args)
        google_tts_options = _google_tts_options(args)
        result = build_shadow_result(
            payload,
            article_fixture=args.article_fixture,
            auto_topic=True if args.auto_topic else None,
            tts_output_dir=args.fake_tts_dir if provider is None else None,
            run_mode=args.run_mode,
        )
        if provider is not None:
            _apply_script_provider(
                result,
                provider=provider,
                provider_name=args.script_provider,
                article_fixture=args.article_fixture,
                auto_topic=args.auto_topic,
                language=result["request"]["script_language"],
                tts_output_dir=args.fake_tts_dir,
                google_tts_options=google_tts_options,
                model=args.gemini_model if args.script_provider == "gemini" else None,
            )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as error:
        print(
            json.dumps(
                {"status": "VALIDATION_FAILED", "error": str(error)},
                ensure_ascii=False,
            )
        )
        return 2

    try:
        receipt_path = write_receipt(
            _receipt_payload(result),
            result["request"]["request_id"],
            args.receipt_dir,
        )
    except (OSError, ValueError) as error:
        print(
            json.dumps(
                {"status": "RECEIPT_FAILED", "error": str(error)},
                ensure_ascii=False,
            )
        )
        return 3

    result["receiptPath"] = str(receipt_path)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
