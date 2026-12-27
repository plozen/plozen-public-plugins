"""Visual asset provenance and production quality gates."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit


_REQUIRED_ASSET_COUNT = 8
_MIN_LONG_EDGE = 1600
_MIN_AREA = 1_500_000
_ALLOWED_RIGHTS = {
    "approved",
    "licensed",
    "official",
    "not_verified_source_attributed",
}
_PROGRAMMATIC_CARD_KIND = "programmatic_info_card"
_SUBJECT_STOPWORDS = {"news", "rumor", "update", "관련", "소식"}
_JPEG_SOF_MARKERS = {
    0xC0,
    0xC1,
    0xC2,
    0xC3,
    0xC5,
    0xC6,
    0xC7,
    0xC9,
    0xCA,
    0xCB,
    0xCD,
    0xCE,
    0xCF,
}


class AssetGateBlocked(ValueError):
    """Raised when visual assets fail a production gate."""

    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class VisualAsset:
    slot: int
    path: Path
    source_url: str
    source_page_url: str | None
    subject: str
    rights_status: str
    media_type: str
    width: int
    height: int
    sha256: str
    asset_kind: str = "source_image"
    source_urls: tuple[str, ...] = ()
    generated_by_code: bool = False
    attribution: str | None = None
    fact_claims: tuple[str, ...] = ()
    generator: str | None = None

    def to_dict(self) -> dict[str, object]:
        value: dict[str, object] = {
            "slot": self.slot,
            "path": str(self.path),
            "sourceUrl": self.source_url,
            "subject": self.subject,
            "rightsStatus": self.rights_status,
            "licenseStatus": self.rights_status,
            "mediaType": self.media_type,
            "width": self.width,
            "height": self.height,
            "sha256": self.sha256,
        }
        if self.source_page_url:
            value["sourcePageUrl"] = self.source_page_url
        if self.attribution:
            value["attribution"] = self.attribution
        if self.asset_kind == _PROGRAMMATIC_CARD_KIND:
            value.update(
                {
                    "assetKind": self.asset_kind,
                    "sourceUrls": list(self.source_urls),
                    "generatedByCode": self.generated_by_code,
                    "attribution": self.attribution,
                    "factClaims": list(self.fact_claims),
                    "generator": self.generator,
                }
            )
        return value


@dataclass(frozen=True)
class AssetManifest:
    subject: str
    assets: tuple[VisualAsset, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "count": len(self.assets),
            "assets": [asset.to_dict() for asset in self.assets],
        }


def _dimensions_from_png(data: bytes) -> tuple[int, int] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24 and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return None


def _dimensions_from_gif(data: bytes) -> tuple[int, int] | None:
    if data[:6] in {b"GIF87a", b"GIF89a"} and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    return None


def _dimensions_from_webp(data: bytes) -> tuple[int, int] | None:
    if not (data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
        return None
    if data[12:16] == b"VP8X" and len(data) >= 30:
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    return None


def _dimensions_from_jpeg(data: bytes) -> tuple[int, int] | None:
    if not data.startswith(b"\xff\xd8"):
        return None
    index = 2
    while index + 4 <= len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        while index < len(data) and data[index] == 0xFF:
            index += 1
        if index >= len(data):
            break
        marker = data[index]
        index += 1
        if marker in {0xD8, 0xD9}:
            continue
        if index + 2 > len(data):
            break
        segment_length = int.from_bytes(data[index : index + 2], "big")
        if segment_length < 2 or index + segment_length > len(data):
            break
        if marker in _JPEG_SOF_MARKERS and segment_length >= 7:
            height = int.from_bytes(data[index + 3 : index + 5], "big")
            width = int.from_bytes(data[index + 5 : index + 7], "big")
            return width, height
        index += segment_length
    return None


def probe_image_dimensions(path: Path) -> tuple[int, int]:
    """Read dimensions from a common image header without trusting metadata."""

    data = path.read_bytes()
    dimensions = (
        _dimensions_from_png(data)
        or _dimensions_from_gif(data)
        or _dimensions_from_webp(data)
        or _dimensions_from_jpeg(data)
    )
    if not dimensions or dimensions[0] <= 0 or dimensions[1] <= 0:
        raise AssetGateBlocked("IMAGE_FORMAT_GATE", f"unsupported or invalid image: {path}")
    return dimensions


def _subject_tokens(value: str) -> tuple[str, ...]:
    tokens = re.findall(r"[\w가-힣]{2,}", value.lower())
    return tuple(token for token in tokens if token not in _SUBJECT_STOPWORDS)


def _subject_matches(candidate: str, requested: str) -> bool:
    candidate_lower = candidate.lower()
    tokens = _subject_tokens(requested)
    return bool(tokens) and all(token in candidate_lower for token in tokens)


def _required_text(candidate: Mapping[str, Any], key: str) -> str:
    value = candidate.get(key)
    if value is None or not str(value).strip():
        raise AssetGateBlocked("IMAGE_SCHEMA_GATE", f"missing {key}")
    return str(value).strip()


def _validate_source_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AssetGateBlocked("IMAGE_SOURCE_URL_GATE", "sourceUrl must be an http(s) URL")
    if parsed.username or parsed.password:
        raise AssetGateBlocked(
            "IMAGE_SOURCE_URL_GATE", "sourceUrl must not contain credentials"
        )
    return value


def build_asset_manifest(
    candidates: Iterable[Mapping[str, Any]],
    *,
    requested_subject: str,
    required_count: int = _REQUIRED_ASSET_COUNT,
) -> AssetManifest:
    """Validate and deterministically order image candidates."""

    items = list(candidates)
    if len(items) != required_count:
        raise AssetGateBlocked(
            "IMAGE_COUNT_GATE",
            f"received {len(items)} assets; requires exactly {required_count}",
        )
    if required_count <= 0:
        raise ValueError("required_count must be greater than zero")

    assets: list[VisualAsset] = []
    seen_sources: set[str] = set()
    seen_paths: set[Path] = set()
    seen_hashes: set[str] = set()
    seen_slots: set[int] = set()
    for candidate in items:
        try:
            slot = int(candidate["slot"])
        except (KeyError, TypeError, ValueError) as error:
            raise AssetGateBlocked("IMAGE_SCHEMA_GATE", "slot must be an integer") from error
        if slot in seen_slots:
            raise AssetGateBlocked("IMAGE_ORDER_GATE", f"duplicate slot: {slot}")
        seen_slots.add(slot)

        path = Path(_required_text(candidate, "path")).expanduser()
        source_url = _validate_source_url(_required_text(candidate, "sourceUrl"))
        subject = _required_text(candidate, "subject")
        rights_value = candidate.get("licenseStatus") or candidate.get("rightsStatus")
        rights_status = _required_text({"rightsStatus": rights_value}, "rightsStatus").lower()
        media_type = _required_text(candidate, "mediaType").lower()
        asset_kind = str(candidate.get("assetKind") or "source_image").strip().lower()
        is_card = asset_kind == _PROGRAMMATIC_CARD_KIND
        source_page_value = candidate.get("sourcePageUrl") or candidate.get("pageUrl")
        source_page_url = (
            _validate_source_url(str(source_page_value).strip())
            if source_page_value and str(source_page_value).strip()
            else None
        )
        attribution = str(candidate.get("attribution") or "").strip() or None
        source_urls_raw = candidate.get("sourceUrls", [])
        if not isinstance(source_urls_raw, (list, tuple)):
            raise AssetGateBlocked("IMAGE_SCHEMA_GATE", "sourceUrls must be a list")
        source_urls = tuple(
            _validate_source_url(str(value).strip())
            for value in source_urls_raw
            if str(value).strip()
        )
        if is_card and (
            not source_urls
            or source_url not in source_urls
            or candidate.get("generatedByCode") is not True
            or bool(candidate.get("aiGenerated"))
            or bool(candidate.get("isPlaceholder"))
            or rights_status != "self_created"
        ):
            raise AssetGateBlocked(
                "IMAGE_PROVENANCE_GATE",
                f"programmatic card requires code provenance and verified source URLs: {path}",
            )
        if not is_card and asset_kind != "source_image":
            raise AssetGateBlocked("IMAGE_SCHEMA_GATE", f"unsupported assetKind: {asset_kind}")
        if (
            not is_card
            and rights_status == "not_verified_source_attributed"
            and (not source_page_url or not attribution)
        ):
            raise AssetGateBlocked(
                "IMAGE_PROVENANCE_GATE",
                f"unverified source images require sourcePageUrl and attribution: {path}",
            )
        if not path.is_file():
            raise AssetGateBlocked("IMAGE_MISSING_GATE", f"missing asset: {path}")
        if (not is_card and source_url in seen_sources) or path in seen_paths:
            raise AssetGateBlocked("IMAGE_DUPLICATE_GATE", f"duplicate asset: {path}")
        if not is_card:
            seen_sources.add(source_url)
        seen_paths.add(path)
        if media_type != "image":
            raise AssetGateBlocked("IMAGE_MEDIA_GATE", f"not a still image: {path}")
        if rights_status not in (_ALLOWED_RIGHTS | ({"self_created"} if is_card else set())):
            raise AssetGateBlocked("IMAGE_RIGHTS_GATE", f"unapproved rights: {path}")
        if (
            bool(candidate.get("isPlaceholder"))
            or (bool(candidate.get("generated")) and not is_card)
            or bool(candidate.get("aiGenerated"))
            or not _subject_matches(subject, requested_subject)
        ):
            raise AssetGateBlocked("IMAGE_SUBJECT_GATE", f"subject mismatch or fallback: {path}")

        width, height = probe_image_dimensions(path)
        if max(width, height) < _MIN_LONG_EDGE or width * height < _MIN_AREA:
            raise AssetGateBlocked(
                "IMAGE_QUALITY_GATE",
                f"{path} is {width}x{height}; requires long edge >= {_MIN_LONG_EDGE} "
                f"and area >= {_MIN_AREA}",
            )
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest in seen_hashes:
            raise AssetGateBlocked("IMAGE_DUPLICATE_GATE", f"duplicate image content: {path}")
        seen_hashes.add(digest)
        claims_raw = candidate.get("factClaims", [])
        if is_card and (
            not isinstance(claims_raw, (list, tuple))
            or not any(str(claim).strip() for claim in claims_raw)
            or not str(candidate.get("attribution") or "").strip()
            or not str(candidate.get("generator") or "").strip()
        ):
            raise AssetGateBlocked(
                "IMAGE_PROVENANCE_GATE", f"programmatic card requires factClaims and attribution: {path}"
            )
        assets.append(
            VisualAsset(
                slot=slot,
                path=path,
                source_url=source_url,
                source_page_url=source_page_url,
                subject=subject,
                rights_status=rights_status,
                media_type=media_type,
                width=width,
                height=height,
                sha256=digest,
                asset_kind=asset_kind,
                source_urls=source_urls,
                generated_by_code=is_card,
                attribution=attribution,
                fact_claims=(tuple(str(claim).strip() for claim in claims_raw if str(claim).strip()) if is_card else ()),
                generator=(str(candidate.get("generator")).strip() if is_card else None),
            )
        )

    if set(seen_slots) != set(range(required_count)):
        raise AssetGateBlocked(
            "IMAGE_ORDER_GATE",
            f"slots must be exactly 0 through {required_count - 1}",
        )
    assets.sort(key=lambda asset: asset.slot)
    return AssetManifest(subject=requested_subject, assets=tuple(assets))
