"""TikTok Studio browser publisher with explicit privacy/readback gates."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Protocol


_REQUEST_KEY_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"


class TikTokPolicyBlocked(ValueError):
    """Raised when TikTok publishing cannot safely continue."""

    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class TikTokUploadRequest:
    request_id: str
    video_path: Path
    caption: str
    hashtags: tuple[str, ...]
    privacy_status: str
    idempotency_key: str | None = None

    @property
    def caption_with_hashtags(self) -> str:
        tags = " ".join(
            tag if tag.startswith("#") else f"#{tag}"
            for tag in self.hashtags
            if str(tag).strip()
        )
        return f"{self.caption.strip()}\n\n{tags}".strip() if tags else self.caption.strip()

    def validate(self) -> None:
        import re

        if not re.fullmatch(_REQUEST_KEY_RE, self.request_id):
            raise TikTokPolicyBlocked("TIKTOK_REQUEST_ID_INVALID", "invalid request id")
        if self.idempotency_key and not re.fullmatch(_REQUEST_KEY_RE, self.idempotency_key):
            raise TikTokPolicyBlocked("TIKTOK_IDEMPOTENCY_KEY_INVALID", "invalid idempotency key")
        if not self.video_path.is_file():
            raise TikTokPolicyBlocked("TIKTOK_VIDEO_ARTIFACT_MISSING", str(self.video_path))
        if not self.caption.strip():
            raise TikTokPolicyBlocked("TIKTOK_CAPTION_REQUIRED", "caption is required")
        if self.privacy_status != "private":
            raise TikTokPolicyBlocked(
                "TIKTOK_PRIVACY_POLICY",
                "the Python CDP adapter currently supports only an explicit private/Only you choice",
            )


@dataclass(frozen=True)
class TikTokPublishReceipt:
    status: str
    request_id: str
    video_id: str | None
    video_url: str | None
    account_handle: str | None
    requested_privacy: str
    readback_privacy: str | None
    metadata_match: bool
    privacy_match: bool
    player_verified: bool
    idempotency_key: str = ""
    request_fingerprint: str = ""
    duplicate_prevented: bool = False
    error_code: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "requestId": self.request_id,
            "videoId": self.video_id,
            "videoUrl": self.video_url,
            "accountHandle": self.account_handle,
            "requestedPrivacy": self.requested_privacy,
            "readbackPrivacy": self.readback_privacy,
            "metadataMatch": self.metadata_match,
            "privacyMatch": self.privacy_match,
            "playerVerified": self.player_verified,
            "idempotencyKey": self.idempotency_key,
            "requestFingerprint": self.request_fingerprint,
            "duplicatePrevented": self.duplicate_prevented,
            "errorCode": self.error_code,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TikTokPublishReceipt":
        return cls(
            status=str(payload["status"]),
            request_id=str(payload["requestId"]),
            video_id=(str(payload["videoId"]) if payload.get("videoId") else None),
            video_url=(str(payload["videoUrl"]) if payload.get("videoUrl") else None),
            account_handle=(
                str(payload["accountHandle"]) if payload.get("accountHandle") else None
            ),
            requested_privacy=str(payload["requestedPrivacy"]),
            readback_privacy=(
                str(payload["readbackPrivacy"])
                if payload.get("readbackPrivacy")
                else None
            ),
            metadata_match=bool(payload.get("metadataMatch", False)),
            privacy_match=bool(payload.get("privacyMatch", False)),
            player_verified=bool(payload.get("playerVerified", False)),
            idempotency_key=str(payload.get("idempotencyKey", "")),
            request_fingerprint=str(payload.get("requestFingerprint", "")),
            duplicate_prevented=bool(payload.get("duplicatePrevented", False)),
            error_code=(str(payload["errorCode"]) if payload.get("errorCode") else None),
        )


class TikTokIdempotencyStore:
    """Stores only non-secret TikTok outcome receipts."""

    def __init__(self, directory: str | Path | None = None) -> None:
        self.directory = Path(directory).expanduser() if directory else None
        self._memory: dict[str, TikTokPublishReceipt] = {}

    def _path(self, key: str) -> Path | None:
        if self.directory is None:
            return None
        return self.directory / f"{key}.tiktok.json"

    def get(self, key: str) -> TikTokPublishReceipt | None:
        if key in self._memory:
            return self._memory[key]
        path = self._path(key)
        if path is None or not path.is_file():
            return None
        try:
            receipt = TikTokPublishReceipt.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise TikTokPolicyBlocked("TIKTOK_IDEMPOTENCY_LEDGER_INVALID", str(path)) from error
        self._memory[key] = receipt
        return receipt

    def put(self, key: str, receipt: TikTokPublishReceipt) -> None:
        self._memory[key] = receipt
        path = self._path(key)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=f".{key}.", suffix=".tmp", delete=False
            ) as handle:
                temporary = Path(handle.name)
                json.dump(receipt.to_dict(), handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            os.chmod(path, 0o600)
        except OSError as error:
            raise TikTokPolicyBlocked("TIKTOK_IDEMPOTENCY_LEDGER_WRITE_FAILED", str(path)) from error
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()


def _request_fingerprint(request: TikTokUploadRequest) -> str:
    request.validate()
    payload = {
        "artifactSha256": hashlib.sha256(request.video_path.read_bytes()).hexdigest(),
        "caption": request.caption_with_hashtags,
        "privacyStatus": request.privacy_status,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


class FakeTikTokPublisher:
    """Deterministic publisher for contract tests only."""

    def __init__(self, account_handle: str = "@fake-account") -> None:
        self.account_handle = account_handle if account_handle.startswith("@") else f"@{account_handle}"
        self.store = TikTokIdempotencyStore()

    def publish(self, request: TikTokUploadRequest) -> TikTokPublishReceipt:
        request.validate()
        key = request.idempotency_key or request.request_id
        fingerprint = _request_fingerprint(request)
        existing = self.store.get(key)
        if existing is not None:
            return replace(existing, duplicate_prevented=True)
        video_id = hashlib.sha256(fingerprint.encode("ascii")).hexdigest()[:18]
        receipt = TikTokPublishReceipt(
            status="VERIFIED",
            request_id=request.request_id,
            video_id=video_id,
            video_url=f"https://www.tiktok.com/{self.account_handle}/video/{video_id}",
            account_handle=self.account_handle,
            requested_privacy=request.privacy_status,
            readback_privacy=request.privacy_status,
            metadata_match=True,
            privacy_match=True,
            player_verified=True,
            idempotency_key=key,
            request_fingerprint=fingerprint,
        )
        self.store.put(key, receipt)
        return receipt


class TikTokPublisher(Protocol):
    def publish(self, request: TikTokUploadRequest) -> TikTokPublishReceipt: ...


class PlaywrightTikTokPublisher:
    """Publish through a user-authenticated TikTok Studio browser session."""

    def __init__(
        self,
        *,
        cdp_url: str | None = None,
        node_script: str | Path | None = None,
        node_bin: str | None = None,
        timeout_seconds: int = 300,
        state_directory: str | Path | None = None,
    ) -> None:
        self.cdp_url = (
            cdp_url
            or os.environ.get("TIKTOK_PLAYWRIGHT_CDP_URL")
            or os.environ.get("PLAYWRIGHT_SYSTEM_CDP_URL")
            or "http://127.0.0.1:9222"
        )
        self.node_script = Path(node_script) if node_script else (
            Path(__file__).resolve().parents[3] / "scripts" / "tiktok_playwright_runner.mjs"
        )
        self.node_bin = node_bin or os.environ.get("TIKTOK_PLAYWRIGHT_NODE", "node")
        self.timeout_seconds = timeout_seconds
        self.store = TikTokIdempotencyStore(state_directory)

    def publish(self, request: TikTokUploadRequest) -> TikTokPublishReceipt:
        request.validate()
        if not self.node_script.is_file():
            raise TikTokPolicyBlocked("TIKTOK_PLAYWRIGHT_SCRIPT_MISSING", str(self.node_script))
        key = request.idempotency_key or request.request_id
        fingerprint = _request_fingerprint(request)
        existing = self.store.get(key)
        if existing is not None:
            return replace(existing, duplicate_prevented=True)
        payload = {
            "requestId": request.request_id,
            "videoPath": str(request.video_path.resolve()),
            "caption": request.caption,
            "hashtags": list(request.hashtags),
            "captionWithHashtags": request.caption_with_hashtags,
            "privacyStatus": request.privacy_status,
            "cdpUrl": self.cdp_url,
            "timeoutSeconds": self.timeout_seconds,
        }
        env = os.environ.copy()
        try:
            result = subprocess.run(
                [self.node_bin, str(self.node_script)],
                input=json.dumps(payload, ensure_ascii=False),
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds + 30,
                env=env,
                check=False,
            )
        except FileNotFoundError as error:
            raise TikTokPolicyBlocked("TIKTOK_NODE_MISSING", self.node_bin) from error
        except subprocess.TimeoutExpired as error:
            if os.environ.get("TIKTOK_PLAYWRIGHT_DEBUG") == "1" and error.stderr:
                partial = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
                sys.stderr.write(partial)
            raise TikTokPolicyBlocked("TIKTOK_PLAYWRIGHT_TIMEOUT", "browser worker timed out") from error
        if os.environ.get("TIKTOK_PLAYWRIGHT_DEBUG") == "1" and result.stderr:
            sys.stderr.write(result.stderr)
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        parsed: Mapping[str, Any] | None = None
        if lines:
            try:
                parsed = json.loads(lines[-1])
            except json.JSONDecodeError:
                parsed = None
        if parsed is None:
            detail = "browser worker returned no JSON result"
            if result.returncode:
                detail = f"browser worker exited with code {result.returncode}"
            raise TikTokPolicyBlocked("TIKTOK_PLAYWRIGHT_PROTOCOL", detail)
        receipt = TikTokPublishReceipt.from_dict({
            **parsed,
            "requestFingerprint": parsed.get("requestFingerprint") or fingerprint,
            "idempotencyKey": parsed.get("idempotencyKey") or key,
            "requestId": parsed.get("requestId") or request.request_id,
            "requestedPrivacy": parsed.get("requestedPrivacy") or request.privacy_status,
        })
        self.store.put(key, receipt)
        return receipt
