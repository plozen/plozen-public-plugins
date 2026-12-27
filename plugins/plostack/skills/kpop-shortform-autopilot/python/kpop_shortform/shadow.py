"""Non-publishing shadow execution for the Python migration."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping

from .contracts import normalize_request
from .metadata import build_youtube_metadata
from .research import evaluate_article_file
from .script_generation import build_script_draft
from .tts import FakeTTSAdapter


def _first_present(payload: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def _json_request(request: Any) -> dict[str, Any]:
    result = asdict(request)
    result["publish_targets"] = list(request.publish_targets)
    return result


def build_shadow_result(
    payload: Mapping[str, Any],
    *,
    article_fixture: str | Path | None = None,
    auto_topic: bool | None = None,
    tts_output_dir: str | Path | None = None,
    run_mode: str = "shadow",
) -> dict[str, Any]:
    """Build a non-publishing shadow or provider-integration result."""

    if run_mode not in {"shadow", "integration"}:
        raise ValueError("run_mode must be shadow or integration")

    request = normalize_request(payload)
    evidence_payload: dict[str, object] | None = None
    if article_fixture is not None:
        if not request.article_url:
            raise ValueError("articleUrl is required when article_fixture is supplied")
        evidence = evaluate_article_file(
            article_fixture,
            article_url=request.article_url,
            topic=request.topic,
            auto_topic=(request.topic_mode == "auto")
            if auto_topic is None
            else auto_topic,
        )
        article_body = evidence.body
        evidence_payload = evidence.to_dict()
    else:
        article_body = _first_present(payload, "articleBody", "article_body")
        if article_body is None:
            raise ValueError("articleBody is required for the metadata shadow stage")

    hashtags = _first_present(payload, "hashtags", "youtubeHashtags") or []
    first_comment = _first_present(
        payload, "firstComment", "youtubeFirstComment"
    )
    metadata = build_youtube_metadata(
        article_body=str(article_body),
        article_url=request.article_url or "",
        hashtags=hashtags,
        first_comment=first_comment,
        language=request.script_language,
    )

    result: dict[str, Any] = {
        "status": "SHADOW_READY" if run_mode == "shadow" else "INTEGRATION_READY",
        "executionMode": run_mode,
        "published": False,
        "publishGate": (
            "BLOCKED_SHADOW_ONLY"
            if run_mode == "shadow"
            else "BLOCKED_INTEGRATION_NO_UPLOAD"
        ),
        "request": _json_request(request),
        "metadata": metadata.to_payload(),
    }
    if evidence_payload is not None:
        draft = build_script_draft(evidence, language=request.script_language)
        result["evidence"] = evidence_payload
        result["script"] = draft.to_dict()
        if tts_output_dir is not None:
            audio = FakeTTSAdapter().synthesize(
                draft.narration,
                output_dir=tts_output_dir,
                request_id=request.request_id,
            )
            result["audio"] = audio.to_dict()
    elif tts_output_dir is not None:
        raise ValueError("tts_output_dir requires article_fixture")
    return result
