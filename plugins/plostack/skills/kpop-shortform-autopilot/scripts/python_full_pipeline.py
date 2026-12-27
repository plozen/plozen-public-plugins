#!/usr/bin/env python3
"""Run the complete local Python K-pop Shorts pipeline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from python.kpop_shortform.pipeline import (  # noqa: E402
    DEFAULT_OPENAI_TTS_MODEL,
    DEFAULT_OPENAI_TTS_VOICE,
    DEFAULT_TTS_SPEED,
    DEFAULT_TTS_MODE,
    default_full_run_dir,
    run_full_pipeline,
)
from python.kpop_shortform.contracts import normalize_request  # noqa: E402
from python.kpop_shortform.bgm import DEFAULT_BGM_VOLUME_DB  # noqa: E402
from python.kpop_shortform.publishers.tiktok import FakeTikTokPublisher  # noqa: E402
from python.kpop_shortform.publishers.youtube import FakeYouTubePublisher  # noqa: E402
from python.kpop_shortform.receipts import (  # noqa: E402
    default_platform_state_dir,
    write_receipt,
)
from python.kpop_shortform.tts import validate_external_audio_output_dir  # noqa: E402


def _load_json(path: str, *, label: str) -> dict[str, Any]:
    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{label} JSON must be an object")
    return value


def _load_assets(path: Path | None) -> dict[str, Any] | list[Any] | None:
    if path is None:
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, dict) and isinstance(value.get("assets"), list):
        assets = value["assets"]
        for item in assets:
            if isinstance(item, dict) and item.get("path"):
                candidate_path = Path(str(item["path"])).expanduser()
                if not candidate_path.is_absolute():
                    item["path"] = str((path.parent / candidate_path).resolve())
        return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item.get("path"):
                candidate_path = Path(str(item["path"])).expanduser()
                if not candidate_path.is_absolute():
                    item["path"] = str((path.parent / candidate_path).resolve())
        return value
    raise ValueError("asset manifest JSON must be an assets object or array")


def _receipt_payload(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "request": result["request"],
        "status": result["status"],
        "executionMode": result["executionMode"],
        "pipeline": result["pipeline"],
        "published": result["published"],
        "publishGate": result["publishGate"],
        "evidence": {
            key: result["evidence"].get(key)
            for key in (
                "status",
                "articleUrl",
                "sourceDomain",
                "title",
                "publishedAt",
                "topicMatches",
                "rumorSignals",
                "officialResponseSignals",
                "controversySignals",
            )
        },
        "script": {
            "citations": result["script"]["citations"],
            "estimatedSeconds": result["script"]["estimatedSeconds"],
        },
        "scriptProvider": result["scriptProvider"],
        "audio": result["audio"],
        "bgm": result.get("bgm"),
        "assets": result["assets"],
        "video": result["video"],
        "publish": result.get("publish"),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run evidence, script, TTS, image-gate, render, and optional YouTube stages."
    )
    parser.add_argument("--input", default="-", help="request JSON file or '-' for stdin")
    parser.add_argument("--article-fixture", type=Path)
    parser.add_argument("--allow-source-network", action="store_true")
    parser.add_argument("--auto-topic", action="store_true")
    parser.add_argument("--asset-manifest", type=Path)
    parser.add_argument("--asset-output-dir", type=Path)
    parser.add_argument("--allow-image-network", action="store_true")
    parser.add_argument(
        "--script-provider",
        choices=("deterministic", "agent-supplied", "gemini"),
        default="deterministic",
    )
    parser.add_argument("--agent-script-file", type=Path)
    parser.add_argument("--execution-mode", choices=("manual-agent", "unattended"), default="manual-agent")
    parser.add_argument("--gemini-model")
    parser.add_argument("--allow-gemini-network", action="store_true")
    parser.add_argument(
        "--tts",
        choices=("fake", "google", "openai"),
        default=DEFAULT_TTS_MODE,
        help="OpenAI is the production default; use fake only for local tests.",
    )
    parser.add_argument("--audio-output-dir", type=Path)
    parser.add_argument("--bgm-dir", type=Path, help="Music pool; defaults to workspace assets/bgm/gemini.")
    parser.add_argument("--bgm-file", type=Path, help="Use one specific track instead of random selection.")
    parser.add_argument("--bgm-volume-db", type=float, default=DEFAULT_BGM_VOLUME_DB)
    parser.add_argument("--no-bgm", action="store_true", help="Explicitly render narration without music.")
    parser.add_argument("--google-tts-voice-name")
    parser.add_argument("--google-tts-language-code")
    parser.add_argument("--google-tts-audio-encoding", default="LINEAR16")
    parser.add_argument("--google-tts-speed", type=float, default=DEFAULT_TTS_SPEED)
    parser.add_argument("--allow-google-tts-network", action="store_true")
    parser.add_argument("--openai-tts-model", default=DEFAULT_OPENAI_TTS_MODEL)
    parser.add_argument("--openai-tts-voice", default=DEFAULT_OPENAI_TTS_VOICE)
    parser.add_argument("--openai-tts-instructions")
    parser.add_argument("--openai-tts-speed", type=float, default=DEFAULT_TTS_SPEED)
    parser.add_argument(
        "--allow-openai-tts-network",
        action="store_true",
        dest="allow_openai_tts_network",
        help="Retained for compatibility; OpenAI TTS is enabled by default.",
    )
    parser.add_argument(
        "--no-openai-tts-network",
        action="store_false",
        dest="allow_openai_tts_network",
        help="Block OpenAI TTS network use for a deliberately offline run.",
    )
    parser.set_defaults(allow_openai_tts_network=True)
    parser.add_argument("--video-output", type=Path)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--publisher", choices=("youtube", "fake"), default="youtube")
    parser.add_argument("--allow-youtube-network", action="store_true")
    parser.add_argument("--youtube-state-dir", type=Path)
    parser.add_argument("--tiktok-publisher", choices=("playwright", "fake"), default="playwright")
    parser.add_argument("--tiktok-cdp-url")
    parser.add_argument("--tiktok-browser-timeout", type=int, default=300)
    parser.add_argument("--tiktok-state-dir", type=Path)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--receipt-dir", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        payload = _load_json(args.input, label="request")
        request_id = normalize_request(payload).request_id
        run_dir = validate_external_audio_output_dir(
            (args.run_dir or default_full_run_dir() / request_id).expanduser()
        )
        run_dir.mkdir(parents=True, exist_ok=True)
        audio_output_dir = args.audio_output_dir or run_dir / "audio"
        video_output = args.video_output or run_dir / f"{payload.get('requestId', 'run')}.mp4"
        asset_output_dir = args.asset_output_dir or run_dir / "assets"
        candidates = _load_assets(args.asset_manifest)
        publisher = FakeYouTubePublisher() if args.publisher == "fake" else None
        tiktok_publisher = FakeTikTokPublisher() if args.tiktok_publisher == "fake" else None
        result = run_full_pipeline(
            payload,
            article_fixture=args.article_fixture,
            allow_source_network=args.allow_source_network,
            auto_topic=True if args.auto_topic else None,
            script_provider=args.script_provider,
            agent_script_file=args.agent_script_file,
            execution_mode=args.execution_mode,
            gemini_model=args.gemini_model,
            allow_gemini_network=args.allow_gemini_network,
            tts_mode=args.tts,
            audio_output_dir=audio_output_dir,
            bgm_enabled=not args.no_bgm,
            bgm_directory=args.bgm_dir,
            bgm_file=args.bgm_file,
            bgm_volume_db=args.bgm_volume_db,
            google_tts_voice_name=args.google_tts_voice_name,
            google_tts_language_code=args.google_tts_language_code,
            google_tts_audio_encoding=args.google_tts_audio_encoding,
            google_tts_speed=args.google_tts_speed,
            allow_google_tts_network=args.allow_google_tts_network,
            openai_tts_model=args.openai_tts_model,
            openai_tts_voice=args.openai_tts_voice,
            openai_tts_instructions=(
                args.openai_tts_instructions
                if args.openai_tts_instructions is not None
                else None
            ),
            openai_tts_speed=args.openai_tts_speed,
            allow_openai_tts_network=args.allow_openai_tts_network,
            asset_candidates=candidates,
            asset_output_dir=asset_output_dir,
            allow_image_network=args.allow_image_network,
            video_output_path=video_output,
            publish=args.publish,
            publisher=publisher,
            tiktok_publisher=tiktok_publisher,
            allow_youtube_network=args.allow_youtube_network,
            youtube_state_directory=(
                args.youtube_state_dir or default_platform_state_dir("youtube")
            ),
            tiktok_cdp_url=args.tiktok_cdp_url,
            tiktok_browser_timeout=args.tiktok_browser_timeout,
            tiktok_state_directory=(
                args.tiktok_state_dir or default_platform_state_dir("tiktok")
            ),
        )
        receipt_dir = (
            validate_external_audio_output_dir(args.receipt_dir)
            if args.receipt_dir is not None
            else None
        )
        receipt_path = write_receipt(
            _receipt_payload(result),
            result["request"]["requestId"],
            receipt_dir,
        )
        result["receiptPath"] = str(receipt_path)
    except (OSError, json.JSONDecodeError, TypeError, ValueError, RuntimeError) as error:
        print(json.dumps({"status": "VALIDATION_FAILED", "error": str(error)}, ensure_ascii=False))
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
