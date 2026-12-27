"""Redacted execution receipts for the Python shadow pipeline."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile

from .settings import local_path
from typing import Any, Mapping


_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|"
    r"cookie|authorization|credential|client[_-]?secret|private[_-]?key)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def redact(value: Any, key: str = "") -> Any:
    """Recursively redact secret-shaped keys and bearer values."""

    if _SECRET_KEY_RE.search(key):
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {str(k): redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(item, key) for item in value]
    if isinstance(value, tuple):
        return [redact(item, key) for item in value]
    if isinstance(value, str):
        return _BEARER_RE.sub("Bearer [REDACTED]", value)[:4000]
    return value


def default_output_root() -> Path:
    """Return the shared workspace for generated K-pop Shorts artifacts."""

    configured = os.environ.get("KPOP_OUTPUT_DIR")
    if configured:
        return Path(configured).expanduser()
    return local_path("output_dir", Path.home() / "workspace" / "kpop-shortform-autopilot")


def default_receipt_dir() -> Path:
    return default_output_root() / "receipts" / "python"


def default_platform_state_dir(platform: str) -> Path:
    if platform not in {"youtube", "tiktok"}:
        raise ValueError("platform must be youtube or tiktok")
    return default_output_root() / "state" / platform


def write_receipt(
    receipt: Mapping[str, Any], request_id: str, directory: Path | None = None
) -> Path:
    """Write one redacted receipt atomically with owner-only permissions."""

    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise ValueError("invalid request_id for receipt path")
    destination = (directory or default_receipt_dir()).expanduser()
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / f"{request_id}.json"
    payload = dict(redact(receipt))
    payload.setdefault("receiptVersion", 1)
    payload.setdefault("writtenAt", _utc_now())

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination,
            prefix=f".{request_id}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()
    return path
