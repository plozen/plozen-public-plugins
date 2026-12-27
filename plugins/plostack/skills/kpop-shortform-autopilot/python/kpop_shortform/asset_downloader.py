"""Explicit, provenance-preserving image materialization for the full pipeline."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .tts import validate_external_audio_output_dir
from .visual_assets import AssetGateBlocked


class AssetDownloadError(AssetGateBlocked):
    """Raised when an explicitly requested source image cannot be materialized."""


AssetFetcher = Callable[[str], bytes]
_DEFAULT_MAX_BYTES = 12 * 1024 * 1024


def _source_url(value: object) -> str:
    url = str(value or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise AssetDownloadError(
            "IMAGE_SOURCE_URL_GATE", "download sources must be HTTPS URLs"
        )
    if parsed.username or parsed.password:
        raise AssetDownloadError(
            "IMAGE_SOURCE_URL_GATE", "source URLs must not contain credentials"
        )
    return url


def _extension(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpg"
    if data[:6] in {b"GIF87a", b"GIF89a"}:
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    raise AssetDownloadError(
        "IMAGE_FORMAT_GATE", "downloaded source is not a supported image"
    )


def _fetch_source(
    url: str,
    *,
    fetcher: AssetFetcher | None,
    timeout: float,
    max_bytes: int,
) -> bytes:
    try:
        if fetcher is not None:
            raw = fetcher(url)
        else:
            request = Request(
                url,
                headers={
                    "Accept": "image/avif,image/webp,image/jpeg,image/png,image/*",
                    "User-Agent": "plostack-shortform/1.0",
                },
            )
            with urlopen(request, timeout=timeout) as response:
                raw = response.read(max_bytes + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise AssetDownloadError(
            "IMAGE_SOURCE_FETCH_FAILED", "source image request failed"
        ) from error
    if not isinstance(raw, (bytes, bytearray)):
        raise AssetDownloadError(
            "IMAGE_SOURCE_FETCH_FAILED", "source image adapter returned invalid data"
        )
    data = bytes(raw)
    if len(data) > max_bytes:
        raise AssetDownloadError(
            "IMAGE_SOURCE_TOO_LARGE", f"source image exceeds {max_bytes} bytes"
        )
    return data


def materialize_asset_candidates(
    candidates: Iterable[Mapping[str, object]],
    *,
    output_dir: str | Path | None,
    allow_network: bool = False,
    fetcher: AssetFetcher | None = None,
    timeout: float = 30.0,
    max_bytes: int = _DEFAULT_MAX_BYTES,
) -> list[dict[str, object]]:
    """Ensure every candidate has a local file while preserving its provenance.

    Existing local files are never replaced.  Missing files are downloaded only
    when the caller explicitly enables the image network and supplies an
    external output directory.  The final exact-eight/rights/subject/quality
    gates remain in :func:`build_asset_manifest`.
    """

    if timeout <= 0 or max_bytes <= 0:
        raise ValueError("timeout and max_bytes must be greater than zero")
    items = [dict(candidate) for candidate in candidates]
    missing = [item for item in items if not Path(str(item.get("path", ""))).expanduser().is_file()]
    if not missing:
        return items
    if not allow_network:
        raise AssetDownloadError(
            "IMAGE_NETWORK_DISABLED",
            "missing image files require explicit image network opt-in",
        )
    if output_dir is None:
        raise AssetDownloadError(
            "IMAGE_OUTPUT_REQUIRED", "an external image output directory is required"
        )
    try:
        destination = validate_external_audio_output_dir(output_dir)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise AssetDownloadError(
            "IMAGE_OUTPUT_INVALID", "image output directory must be external"
        ) from error
    destination.mkdir(parents=True, exist_ok=True)
    destination = validate_external_audio_output_dir(destination)

    result: list[dict[str, object]] = []
    for index, item in enumerate(items):
        path_value = str(item.get("path", "")).strip()
        path = Path(path_value).expanduser() if path_value else None
        if path is not None and path.is_file():
            result.append(item)
            continue
        source = _source_url(item.get("sourceUrl"))
        data = _fetch_source(
            source,
            fetcher=fetcher,
            timeout=timeout,
            max_bytes=max_bytes,
        )
        extension = _extension(data)
        slot = str(item.get("slot", index))
        target = destination / f"asset-{slot}-{index}.{extension}"
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.stem}.", suffix=".tmp", dir=destination
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
            os.chmod(target, 0o600)
        finally:
            if temporary.exists():
                temporary.unlink()
        item["path"] = str(target)
        item.setdefault("mediaType", "image")
        result.append(item)
    return result
