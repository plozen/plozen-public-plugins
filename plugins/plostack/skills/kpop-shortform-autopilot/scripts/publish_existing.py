#!/usr/bin/env python3
"""Publish one already-rendered K-pop MP4 to explicit platform targets."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from python.kpop_shortform.contracts import normalize_request  # noqa: E402
from python.kpop_shortform.metadata import build_youtube_metadata  # noqa: E402
from python.kpop_shortform.publishers.tiktok import (  # noqa: E402
    PlaywrightTikTokPublisher,
    TikTokUploadRequest,
)
from python.kpop_shortform.publishers.youtube import (  # noqa: E402
    YouTubeUploadRequest,
)
from python.kpop_shortform.research import evaluate_article_file  # noqa: E402
from python.kpop_shortform.youtube_oauth import build_kpop_youtube_publisher  # noqa: E402


def load_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def verify_video(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"video does not exist: {path}")
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(probe.stdout)
    streams = {item.get("codec_type"): item for item in result.get("streams", [])}
    video = streams.get("video", {})
    audio = streams.get("audio", {})
    if (video.get("codec_name"), video.get("width"), video.get("height")) != (
        "h264",
        1080,
        1920,
    ):
        raise ValueError("video must be a decoded 1080x1920 H.264 artifact")
    if audio.get("codec_name") != "aac":
        raise ValueError("video must contain an AAC audio stream")
    duration = float(result.get("format", {}).get("duration", 0))
    if duration <= 0:
        raise ValueError("video duration is invalid")
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "duration": duration,
        "width": video["width"],
        "height": video["height"],
        "videoCodec": video["codec_name"],
        "audioCodec": audio["codec_name"],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Publish an existing rendered MP4 to YouTube and/or TikTok.")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--article-fixture", required=True, type=Path)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--targets", required=True, help="youtube, tiktok, or both")
    parser.add_argument("--publish", action="store_true", help="Required for any external side effect")
    parser.add_argument(
        "--contains-synthetic-media",
        action="store_true",
        help="Disclose realistic AI-generated or meaningfully altered content to YouTube",
    )
    parser.add_argument("--youtube-state-dir", type=Path, required=True)
    parser.add_argument("--tiktok-state-dir", type=Path, required=True)
    parser.add_argument("--tiktok-cdp-url")
    parser.add_argument("--tiktok-browser-timeout", type=int, default=300)
    parser.add_argument("--receipt", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.publish:
        print(json.dumps({"status": "PUBLISH_FLAG_REQUIRED", "published": False}))
        return 2
    try:
        payload = load_object(args.input)
        request = normalize_request({**payload, "publishTargets": [part.strip() for part in args.targets.split(",")]})
        evidence = evaluate_article_file(
            args.article_fixture,
            article_url=request.article_url,
            topic=request.topic,
            auto_topic=request.topic_mode == "auto",
        )
        metadata = build_youtube_metadata(
            article_body=request.youtube_description or evidence.body,
            article_url=evidence.article_url,
            hashtags=payload.get("hashtags", payload.get("youtubeHashtags", ())),
            first_comment=payload.get("firstComment", payload.get("youtubeFirstComment")),
            language=request.script_language,
        )
        video = verify_video(args.video)
        results: dict[str, Any] = {}
        if "youtube" in request.publish_targets:
            youtube = build_kpop_youtube_publisher(
                state_directory=args.youtube_state_dir,
                allow_network=True,
            )
            receipt = youtube.publish(
                YouTubeUploadRequest(
                    request_id=request.request_id,
                    video_path=args.video,
                    title=(request.youtube_title or evidence.title)[:100].strip(),
                    description=metadata.description,
                    tags=tuple(tag.lstrip("#") for tag in metadata.hashtags),
                    privacy_status=request.youtube_privacy_status,
                    first_comment=metadata.first_comment,
                    idempotency_key=request.idempotency_key,
                    contains_synthetic_media=args.contains_synthetic_media,
                )
            )
            results["youtube"] = receipt.to_dict()
        if "tiktok" in request.publish_targets:
            if not request.tiktok_caption:
                raise ValueError("TIKTOK_CAPTION_REQUIRED: provide tiktokCaption in --input")
            if evidence.article_url not in request.tiktok_caption:
                raise ValueError("TIKTOK_SOURCE_LINK_REQUIRED: caption must include the validated article URL")
            tiktok = PlaywrightTikTokPublisher(
                cdp_url=args.tiktok_cdp_url,
                timeout_seconds=args.tiktok_browser_timeout,
                state_directory=args.tiktok_state_dir,
            )
            receipt = tiktok.publish(
                TikTokUploadRequest(
                    request_id=request.request_id,
                    video_path=args.video,
                    caption=request.tiktok_caption,
                    hashtags=metadata.hashtags,
                    privacy_status="private",
                    idempotency_key=request.idempotency_key,
                )
            )
            results["tiktok"] = receipt.to_dict()
        verified = all(item.get("status") == "VERIFIED" for item in results.values())
        output = {
            "status": "PUBLISHED_VERIFIED" if verified else "PUBLISH_UNVERIFIED",
            "published": verified,
            "requestId": request.request_id,
            "targets": list(request.publish_targets),
            "video": video,
            "results": results,
        }
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        args.receipt.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({**output, "receiptPath": str(args.receipt)}, ensure_ascii=False, indent=2))
        return 0 if verified else 3
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        output = {"status": "PUBLISH_BLOCKED", "published": False, "error": str(error)[:500]}
        print(json.dumps(output, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
