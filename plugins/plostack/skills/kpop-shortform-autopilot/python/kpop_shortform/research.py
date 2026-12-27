"""Fixture-first article extraction and evidence gates."""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
import re
from typing import Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


_MIN_BODY_CHARS = 400
_GENERIC_TOPIC_TERMS = {
    "news",
    "rumor",
    "rumors",
    "online",
    "update",
    "관련",
    "소식",
    "논란",
}
_RUMOR_PATTERNS = (
    "rumor",
    "rumors",
    "speculation",
    "speculations",
    "unconfirmed",
    "alleged",
    "fans discussed",
    "루머",
    "추측",
    "의혹",
    "논란",
)
_OFFICIAL_RESPONSE_PATTERNS = (
    "official statement",
    "clarified",
    "clarification",
    "denied",
    "responded",
    "refuted",
    "apologized",
    "agency response",
    "label response",
    "소속사 공식 입장",
    "소속사 해명",
    "소속사 부인",
    "소속사 반박",
    "공식 입장",
    "해명",
    "부인",
    "반박",
)
_CONTROVERSY_PATTERNS = (
    "controversy",
    "controversies",
    "controversial",
    "backlash",
    "debate",
    "tension",
    "criticism",
    "criticized",
    "opposition",
)
_SENSITIVE_PATTERNS = (
    "탈퇴",
    "계약분쟁",
    "계약 분쟁",
    "건강",
    "사망",
    "혐의",
    "폭행",
    "열애",
    "해체",
    "퇴출",
    "마약",
    "성범죄",
    "health",
    "death",
    "assault",
    "drug",
    "sexual assault",
    "contract dispute",
    "dating rumor",
)


class EvidenceBlocked(ValueError):
    """Raised when source evidence fails a fail-closed gate."""

    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class ArticleEvidence:
    """Validated article evidence that later generation stages may consume."""

    status: str
    article_url: str
    source_domain: str
    title: str
    body: str
    published_at: str | None
    topic_matches: tuple[str, ...]
    rumor_signals: tuple[str, ...]
    official_response_signals: tuple[str, ...]
    controversy_signals: tuple[str, ...]
    sensitive_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "articleUrl": self.article_url,
            "sourceDomain": self.source_domain,
            "title": self.title,
            "body": self.body,
            "publishedAt": self.published_at,
            "topicMatches": list(self.topic_matches),
            "rumorSignals": list(self.rumor_signals),
            "officialResponseSignals": list(self.official_response_signals),
            "controversySignals": list(self.controversy_signals),
            "sensitiveTerms": list(self.sensitive_terms),
        }


class _ArticleHTMLParser(HTMLParser):
    _SKIP_TAGS = {"script", "style", "nav", "header", "footer", "aside", "noscript"}
    _BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "blockquote", "li"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.blocks: list[str] = []
        self._skip_depth = 0
        self._title_depth = 0
        self._block_tag: str | None = None
        self._block_parts: list[str] = []
        self._time_depth = 0
        self._time_datetime: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = {key.lower(): value or "" for key, value in attrs}
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "meta":
            key = attrs_dict.get("property") or attrs_dict.get("name")
            content = attrs_dict.get("content", "").strip()
            if key and content:
                self.meta[key.lower()] = content
            return
        if tag == "title":
            self._title_depth += 1
            return
        if tag == "time":
            self._time_depth += 1
            self._time_datetime = attrs_dict.get("datetime") or self._time_datetime
        if tag in self._BLOCK_TAGS and self._block_tag is None:
            self._block_tag = tag
            self._block_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "title" and self._title_depth:
            self._title_depth -= 1
            return
        if tag == "time" and self._time_depth:
            self._time_depth -= 1
        if tag == self._block_tag:
            text = _clean_text(" ".join(self._block_parts))
            if text:
                self.blocks.append(text)
            self._block_tag = None
            self._block_parts = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._title_depth:
            self.title_parts.append(data)
        if self._block_tag is not None:
            self._block_parts.append(data)


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _deduplicate_repeated_title(value: str) -> str:
    words = value.split()
    for width in range(1, len(words) // 2 + 1):
        if len(words) % width:
            continue
        phrase = words[:width]
        if all(words[start : start + width] == phrase for start in range(width, len(words), width)):
            return " ".join(phrase)
    return value


def _source_domain(article_url: str) -> str:
    parsed = urlsplit(article_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise EvidenceBlocked("INVALID_SOURCE_URL", "article URL must be http(s)")
    return parsed.hostname.lower().removeprefix("www.")


def _matches(text: str, patterns: Iterable[str]) -> tuple[str, ...]:
    lowered = text.lower()
    return tuple(pattern for pattern in patterns if pattern.lower() in lowered)


def _topic_tokens(topic: str | None) -> tuple[str, ...]:
    if not topic:
        return ()
    tokens = re.findall(r"[\w가-힣]{2,}", topic.lower())
    return tuple(token for token in tokens if token not in _GENERIC_TOPIC_TERMS)


def _extract(html: str) -> tuple[str, str, str | None]:
    parser = _ArticleHTMLParser()
    parser.feed(html)
    parser.close()
    title = _clean_text(" ".join(parser.title_parts))
    title = title or parser.meta.get("og:title", "").strip()
    title = _deduplicate_repeated_title(title)
    body = "\n\n".join(parser.blocks).strip()
    published_at = (
        parser.meta.get("article:published_time")
        or parser.meta.get("date")
        or parser._time_datetime
    )
    return title, body, published_at


def evaluate_article_html(
    html: str,
    *,
    article_url: str,
    topic: str | None,
    auto_topic: bool = False,
    min_body_chars: int = _MIN_BODY_CHARS,
) -> ArticleEvidence:
    """Parse and fail-closed validate one article HTML document."""

    source_domain = _source_domain(article_url)
    title, body, published_at = _extract(html)
    if not title:
        raise EvidenceBlocked("ARTICLE_TITLE_MISSING", "article title was not extracted")
    if len(body) < min_body_chars:
        raise EvidenceBlocked(
            "ARTICLE_TOO_SHORT",
            f"article body has {len(body)} characters; requires {min_body_chars}",
        )

    combined = f"{title}\n{body}"
    tokens = _topic_tokens(topic)
    matches = tuple(token for token in tokens if token in combined.lower())
    if tokens and not matches:
        raise EvidenceBlocked("TOPIC_MISMATCH", "article does not contain the requested topic")

    sensitive_terms = _matches(combined, _SENSITIVE_PATTERNS)
    rumor_signals = _matches(combined, _RUMOR_PATTERNS)
    official_response_signals = _matches(combined, _OFFICIAL_RESPONSE_PATTERNS)
    controversy_signals = _matches(combined, _CONTROVERSY_PATTERNS)
    if auto_topic and not (rumor_signals or official_response_signals or controversy_signals):
        raise EvidenceBlocked(
            "RUMOR_SIGNAL_MISSING",
            "automatic topic selection requires a rumor, controversy, or official-response signal",
        )

    return ArticleEvidence(
        status="PASS",
        article_url=article_url,
        source_domain=source_domain,
        title=title,
        body=body,
        published_at=published_at,
        topic_matches=matches,
        rumor_signals=rumor_signals,
        official_response_signals=official_response_signals,
        controversy_signals=controversy_signals,
        sensitive_terms=sensitive_terms,
    )


def evaluate_article_url(
    article_url: str,
    *,
    topic: str | None,
    auto_topic: bool = False,
    fetcher: Callable[[str], bytes | str] | None = None,
    timeout: float = 15.0,
    max_bytes: int = 2_000_000,
) -> ArticleEvidence:
    """Fetch one URL through an injectable adapter, then apply the same gates."""

    html = fetch_article_html(
        article_url,
        fetcher=fetcher,
        timeout=timeout,
        max_bytes=max_bytes,
    )
    return evaluate_article_html(
        html,
        article_url=article_url,
        topic=topic,
        auto_topic=auto_topic,
    )


def fetch_article_html(
    article_url: str,
    *,
    fetcher: Callable[[str], bytes | str] | None = None,
    timeout: float = 15.0,
    max_bytes: int = 2_000_000,
) -> str:
    """Fetch HTML with a bounded response; tests can inject a local fetcher."""

    _source_domain(article_url)
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be greater than zero")

    try:
        if fetcher is not None:
            raw = fetcher(article_url)
        else:
            request = Request(
                article_url,
                headers={
                    "Accept": "text/html,application/xhtml+xml",
                    "User-Agent": "kpop-shortform-python-shadow/0.1",
                },
            )
            with urlopen(request, timeout=timeout) as response:
                raw = response.read(max_bytes + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise EvidenceBlocked("SOURCE_FETCH_FAILED", str(error)[:500]) from error

    if isinstance(raw, str):
        encoded = raw.encode("utf-8")
    elif isinstance(raw, (bytes, bytearray)):
        encoded = bytes(raw)
    else:
        raise EvidenceBlocked("SOURCE_FETCH_FAILED", "fetcher returned an unsupported type")
    if len(encoded) > max_bytes:
        raise EvidenceBlocked(
            "SOURCE_TOO_LARGE",
            f"source has more than {max_bytes} bytes",
        )
    return encoded.decode("utf-8", errors="replace")


def evaluate_article_file(
    path: str | Path,
    *,
    article_url: str,
    topic: str | None,
    auto_topic: bool = False,
    min_body_chars: int = _MIN_BODY_CHARS,
) -> ArticleEvidence:
    """Evaluate a local HTML fixture without making a network request."""

    html = Path(path).read_text(encoding="utf-8")
    return evaluate_article_html(
        html,
        article_url=article_url,
        topic=topic,
        auto_topic=auto_topic,
        min_body_chars=min_body_chars,
    )
