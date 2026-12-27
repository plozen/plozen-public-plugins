"""Input contract normalization for the Python shadow pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
import re
import uuid


_VALID_TARGETS = ("youtube", "tiktok")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ALLOWED_YOUTUBE_PRIVACY = ("unlisted",)
_ALLOWED_SCRIPT_LANGUAGES = ("en", "ko")


@dataclass(frozen=True)
class CanonicalRequest:
    """Provider-neutral request used by later pipeline stages."""

    request_id: str
    idempotency_key: str
    client_version: str
    topic: str | None
    article_url: str | None
    publish_targets: tuple[str, ...]
    topic_mode: str
    image_subject: str | None
    youtube_privacy_status: str
    youtube_title: str | None = None
    tiktok_title: str | None = None
    youtube_description: str | None = None
    script_language: str = "ko"
    tiktok_caption: str | None = None
    tiktok_privacy_status: str | None = None


def _first_present(payload: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_targets(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        values = [part.strip().lower() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(part).strip().lower() for part in raw]
    else:
        values = []

    targets: list[str] = []
    for value in values:
        if not value:
            continue
        expanded = _VALID_TARGETS if value == "both" else (value,)
        for target in expanded:
            if target not in _VALID_TARGETS:
                raise ValueError(
                    f"unsupported publish target {target!r}; "
                    "choose youtube, tiktok, or both"
                )
            if target not in targets:
                targets.append(target)
    if not targets:
        raise ValueError("at least one publish target is required")
    return tuple(targets)


def _validate_request_id(value: str) -> str:
    if not _REQUEST_ID_RE.fullmatch(value):
        raise ValueError(
            "requestId must contain only letters, numbers, '.', '_' or '-' "
            "and be 1-128 characters"
        )
    return value


def normalize_request(payload: Mapping[str, Any]) -> CanonicalRequest:
    """Normalize form and skill request payloads."""

    if not isinstance(payload, Mapping):
        raise TypeError("request payload must be a mapping")

    topic = _optional_text(_first_present(payload, "topicInput", "topic"))
    article_url = _optional_text(payload.get("articleUrl"))
    image_subject = _optional_text(
        _first_present(payload, "imageSubject", "image_subject")
    )
    raw_targets = _first_present(
        payload, "publishTargets", "targetPlatform", "publishTarget"
    )
    publish_targets = _parse_targets(raw_targets)

    request_id = _optional_text(payload.get("requestId")) or uuid.uuid4().hex
    request_id = _validate_request_id(request_id)

    idempotency_key = _optional_text(payload.get("idempotencyKey")) or request_id
    idempotency_key = _validate_request_id(idempotency_key)
    if idempotency_key != request_id:
        raise ValueError("idempotencyKey must match requestId")
    client_version = _optional_text(payload.get("clientVersion")) or "python-shadow-0.1"

    privacy = (
        _optional_text(payload.get("youtubePrivacyStatus")) or "unlisted"
    ).lower()
    if privacy not in _ALLOWED_YOUTUBE_PRIVACY:
        raise ValueError(
            "youtubePrivacyStatus must be 'unlisted'; "
            "public release requires an explicit later promotion step"
        )

    script_language = (
        _optional_text(_first_present(payload, "scriptLanguage", "language")) or "ko"
    ).lower()
    if script_language not in _ALLOWED_SCRIPT_LANGUAGES:
        raise ValueError("scriptLanguage must be 'en' or 'ko'")
    youtube_title = _optional_text(
        _first_present(payload, "youtubeTitle", "youtube_title")
    )
    tiktok_title = _optional_text(
        _first_present(payload, "tiktokTitle", "tiktok_title")
    )
    if tiktok_title and "tiktok" not in publish_targets:
        raise ValueError("tiktokTitle requires the tiktok publish target")
    youtube_description = _optional_text(
        _first_present(payload, "youtubeDescription", "youtube_description")
    )
    tiktok_caption = _optional_text(
        _first_present(payload, "tiktokCaption", "tiktok_caption")
    )
    tiktok_privacy_status = _optional_text(
        _first_present(payload, "tiktokPrivacyStatus", "tiktok_privacy_status")
    )

    if not topic and not article_url:
        topic_mode = "auto"
    elif article_url and not topic:
        topic_mode = "manual-url"
    else:
        topic_mode = "manual"

    return CanonicalRequest(
        request_id=request_id,
        idempotency_key=idempotency_key,
        client_version=client_version,
        topic=topic,
        article_url=article_url,
        publish_targets=publish_targets,
        topic_mode=topic_mode,
        image_subject=image_subject,
        youtube_privacy_status=privacy,
        youtube_title=youtube_title,
        tiktok_title=tiktok_title,
        youtube_description=youtube_description,
        script_language=script_language,
        tiktok_caption=tiktok_caption,
        tiktok_privacy_status=(
            tiktok_privacy_status.lower() if tiktok_privacy_status else None
        ),
    )
