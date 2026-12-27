"""Canonical YouTube metadata generation for the Python shadow pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urlsplit


from .settings import SETTINGS

DEFAULT_KOREAN_FIRST_COMMENT = SETTINGS.get("comment_ko", "")
DEFAULT_ENGLISH_FIRST_COMMENT = SETTINGS.get("comment_en", "")


@dataclass(frozen=True)
class YoutubeMetadata:
    """Description and comment are separate provider payloads."""

    description: str
    first_comment: str | None
    source_url: str
    source_domain: str
    hashtags: tuple[str, ...]

    def to_payload(self) -> dict[str, object]:
        """Return the fields consumed by the later publisher adapter."""

        return {
            "youtubeDescription": self.description,
            "youtubeFirstComment": self.first_comment,
            "sourceUrl": self.source_url,
            "sourceDomain": self.source_domain,
            "hashtags": list(self.hashtags),
        }


def _source_domain(article_url: str) -> str:
    parsed = urlsplit(article_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("article_url must be an http(s) URL")
    hostname = parsed.hostname.lower()
    return hostname.removeprefix("www.")


def _normalize_hashtags(values: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    for value in values:
        tag = str(value).strip()
        if not tag:
            continue
        if not tag.startswith("#"):
            tag = f"#{tag}"
        if tag not in result:
            result.append(tag)
    return tuple(result)


def build_youtube_metadata(
    *,
    article_body: str,
    article_url: str,
    hashtags: Iterable[str] = (),
    first_comment: str | None = None,
    language: str = "ko",
) -> YoutubeMetadata:
    """Build the description and keep promotion in first_comment."""

    body = str(article_body).replace("\r\n", "\n").strip()
    if not body:
        raise ValueError("article_body is required")

    source_url = str(article_url).strip()
    source_domain = _source_domain(source_url)
    normalized_hashtags = _normalize_hashtags(hashtags)

    normalized_language = str(language).strip().lower()
    if normalized_language not in {"en", "ko"}:
        raise ValueError("language must be 'en' or 'ko'")
    source_label = "출처" if normalized_language == "ko" else "Source"
    sections = [body, f"{source_label}: {source_url}"]
    if normalized_hashtags:
        sections.append(" ".join(normalized_hashtags))
    description = "\n\n".join(sections)

    comment = str(first_comment).strip() if first_comment is not None else ""
    return YoutubeMetadata(
        description=description,
        first_comment=comment or None,
        source_url=source_url,
        source_domain=source_domain,
        hashtags=normalized_hashtags,
    )
