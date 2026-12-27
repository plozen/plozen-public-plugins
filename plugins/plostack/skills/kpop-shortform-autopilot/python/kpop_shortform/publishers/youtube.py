"""YouTube upload/comment/readback contracts and provider adapters.

The shadow pipeline never constructs the live transport.  A live caller must
inject a runtime access token and explicitly enable network access on the
stdlib transport.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


_REQUEST_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class YouTubePolicyBlocked(ValueError):
    """Raised when an upload violates the explicit YouTube policy."""

    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class YouTubeUploadRequest:
    request_id: str
    video_path: Path
    title: str
    description: str
    tags: tuple[str, ...]
    privacy_status: str
    first_comment: str | None = None
    idempotency_key: str | None = None
    contains_synthetic_media: bool = False


@dataclass(frozen=True)
class YouTubePublishReceipt:
    status: str
    request_id: str
    video_id: str
    video_url: str
    channel_id: str
    requested_privacy: str
    readback_privacy: str
    metadata_match: bool
    comment_match: bool
    comment_id: str | None
    idempotency_key: str = ""
    request_fingerprint: str = ""
    duplicate_prevented: bool = False
    processing_status: str | None = None
    player_verified: bool = False
    contains_synthetic_media: bool = False

    def to_dict(self) -> dict[str, object]:
        """Return a non-secret receipt payload."""

        return {
            "status": self.status,
            "requestId": self.request_id,
            "videoId": self.video_id,
            "videoUrl": self.video_url,
            "channelId": self.channel_id,
            "requestedPrivacy": self.requested_privacy,
            "readbackPrivacy": self.readback_privacy,
            "metadataMatch": self.metadata_match,
            "commentMatch": self.comment_match,
            "commentId": self.comment_id,
            "idempotencyKey": self.idempotency_key,
            "requestFingerprint": self.request_fingerprint,
            "duplicatePrevented": self.duplicate_prevented,
            "processingStatus": self.processing_status,
            "playerVerified": self.player_verified,
            "containsSyntheticMedia": self.contains_synthetic_media,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "YouTubePublishReceipt":
        """Restore a receipt from the local idempotency ledger."""

        return cls(
            status=str(payload["status"]),
            request_id=str(payload["requestId"]),
            video_id=str(payload["videoId"]),
            video_url=str(payload["videoUrl"]),
            channel_id=str(payload["channelId"]),
            requested_privacy=str(payload["requestedPrivacy"]),
            readback_privacy=str(payload["readbackPrivacy"]),
            metadata_match=bool(payload["metadataMatch"]),
            comment_match=bool(payload["commentMatch"]),
            comment_id=(
                str(payload["commentId"])
                if payload.get("commentId") is not None
                else None
            ),
            idempotency_key=str(payload.get("idempotencyKey", "")),
            request_fingerprint=str(payload.get("requestFingerprint", "")),
            duplicate_prevented=bool(payload.get("duplicatePrevented", False)),
            processing_status=(
                str(payload["processingStatus"])
                if payload.get("processingStatus") is not None
                else None
            ),
            player_verified=bool(payload.get("playerVerified", False)),
            contains_synthetic_media=bool(payload.get("containsSyntheticMedia", False)),
        )


class YouTubeIdempotencyStore:
    """Memory or file-backed store containing only verified non-secret receipts."""

    def __init__(self, directory: str | Path | None = None) -> None:
        self.directory = Path(directory).expanduser() if directory else None
        self._memory: dict[str, YouTubePublishReceipt] = {}

    @staticmethod
    def _validate_key(key: str) -> str:
        if not _REQUEST_KEY_RE.fullmatch(key):
            raise YouTubePolicyBlocked(
                "YOUTUBE_IDEMPOTENCY_KEY_INVALID", "invalid idempotency key"
            )
        return key

    def _path(self, key: str) -> Path | None:
        if self.directory is None:
            return None
        return self.directory / f"{self._validate_key(key)}.youtube.json"

    def get(self, key: str) -> YouTubePublishReceipt | None:
        key = self._validate_key(key)
        if key in self._memory:
            return self._memory[key]
        path = self._path(key)
        if path is None or not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            receipt = YouTubePublishReceipt.from_dict(payload)
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise YouTubePolicyBlocked(
                "YOUTUBE_IDEMPOTENCY_LEDGER_INVALID", str(path)
            ) from error
        self._memory[key] = receipt
        return receipt

    def put(self, key: str, receipt: YouTubePublishReceipt) -> None:
        key = self._validate_key(key)
        self._memory[key] = receipt
        path = self._path(key)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{key}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(receipt.to_dict(), handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            os.chmod(path, 0o600)
        except OSError as error:
            raise YouTubePolicyBlocked(
                "YOUTUBE_IDEMPOTENCY_LEDGER_WRITE_FAILED", str(path)
            ) from error
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()


class YouTubeTransport(Protocol):
    """Minimal transport boundary used by the Data API client and tests."""

    def upload_multipart(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        metadata: Mapping[str, Any],
        media_path: Path,
    ) -> Mapping[str, Any]: ...

    def request_json(
        self,
        *,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]: ...


class UrllibYouTubeTransport:
    """Stdlib HTTP transport; network access is opt-in and off by default."""

    def __init__(self, *, allow_network: bool = False, timeout_seconds: int = 60) -> None:
        self.allow_network = allow_network
        self.timeout_seconds = timeout_seconds

    def _ensure_network(self) -> None:
        if not self.allow_network:
            raise YouTubePolicyBlocked(
                "LIVE_NETWORK_DISABLED",
                "explicitly enable the live transport before contacting YouTube",
            )

    @staticmethod
    def _decode_response(raw: bytes) -> Mapping[str, Any]:
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise YouTubePolicyBlocked(
                "YOUTUBE_API_INVALID_JSON", "provider returned invalid JSON"
            ) from error
        if not isinstance(payload, Mapping):
            raise YouTubePolicyBlocked(
                "YOUTUBE_API_INVALID_JSON", "provider returned a non-object response"
            )
        return payload

    def _send(self, request: Request) -> Mapping[str, Any]:
        self._ensure_network()
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                return self._decode_response(response.read())
        except HTTPError as error:
            raise YouTubePolicyBlocked(
                "YOUTUBE_API_HTTP_ERROR", f"provider returned HTTP {error.code}"
            ) from error
        except (URLError, OSError, TimeoutError) as error:
            raise YouTubePolicyBlocked(
                "YOUTUBE_API_NETWORK_ERROR", "provider request failed"
            ) from error

    def request_json(
        self,
        *,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None
        request_headers = dict(headers)
        if payload is not None:
            request_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        return self._send(Request(url, data=payload, headers=request_headers, method=method))

    def upload_multipart(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        metadata: Mapping[str, Any],
        media_path: Path,
    ) -> Mapping[str, Any]:
        if not media_path.is_file():
            raise YouTubePolicyBlocked("VIDEO_ARTIFACT_MISSING", str(media_path))
        boundary = f"youtube-boundary-{hashlib.sha256(os.urandom(16)).hexdigest()}"
        metadata_bytes = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
        media_bytes = media_path.read_bytes()
        boundary_bytes = boundary.encode("ascii")
        body = b"".join(
            (
                b"--" + boundary_bytes + b"\r\n",
                b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
                metadata_bytes,
                b"\r\n--" + boundary_bytes + b"\r\n",
                b"Content-Type: video/mp4\r\n\r\n",
                media_bytes,
                b"\r\n--" + boundary_bytes + b"--\r\n",
            )
        )
        request_headers = dict(headers)
        request_headers["Content-Type"] = f"multipart/related; boundary={boundary}"
        request_headers["Content-Length"] = str(len(body))
        return self._send(Request(url, data=body, headers=request_headers, method="POST"))


class YouTubeDataApiClient:
    """YouTube Data API v3 request model with an injected transport."""

    def __init__(
        self,
        access_token: str,
        transport: YouTubeTransport,
        *,
        api_base: str = "https://www.googleapis.com/youtube/v3",
        upload_base: str = "https://www.googleapis.com/upload/youtube/v3",
    ) -> None:
        if not str(access_token).strip():
            raise ValueError("access_token must be supplied at runtime")
        self._access_token = str(access_token)
        self._transport = transport
        self.api_base = api_base.rstrip("/")
        self.upload_base = upload_base.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }

    def insert_video(self, request: YouTubeUploadRequest) -> Mapping[str, Any]:
        metadata = {
            "snippet": {
                "title": request.title,
                "description": request.description,
                "tags": list(request.tags),
            },
            "status": {
                "privacyStatus": request.privacy_status,
                "containsSyntheticMedia": request.contains_synthetic_media,
            },
        }
        return self._transport.upload_multipart(
            url=(
                f"{self.upload_base}/videos?"
                f"{urlencode({'part': 'snippet,status', 'uploadType': 'multipart'})}"
            ),
            headers=self._headers(),
            metadata=metadata,
            media_path=request.video_path,
        )

    def insert_first_comment(
        self, video_id: str, comment_text: str
    ) -> Mapping[str, Any]:
        return self._transport.request_json(
            method="POST",
            url=f"{self.api_base}/commentThreads?{urlencode({'part': 'snippet'})}",
            headers=self._headers(),
            body={
                "snippet": {
                    "videoId": video_id,
                    "topLevelComment": {
                        "snippet": {"textOriginal": comment_text}
                    },
                }
            },
        )

    def read_authenticated_channel(self) -> Mapping[str, Any]:
        query = urlencode({"part": "id,snippet", "mine": "true"})
        return self._transport.request_json(
            method="GET",
            url=f"{self.api_base}/channels?{query}",
            headers=self._headers(),
        )

    def read_video(self, video_id: str) -> Mapping[str, Any]:
        query = urlencode(
            {"part": "id,snippet,status,processingDetails,player", "id": video_id}
        )
        return self._transport.request_json(
            method="GET",
            url=f"{self.api_base}/videos?{query}",
            headers=self._headers(),
        )

    def update_video_status(
        self, video_id: str, status: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Update mutable status fields and return YouTube's accepted values."""

        if not video_id.strip() or not status:
            raise ValueError("video_id and status are required")
        return self._transport.request_json(
            method="PUT",
            url=f"{self.api_base}/videos?{urlencode({'part': 'status'})}",
            headers=self._headers(),
            body={"id": video_id, "status": dict(status)},
        )

    def read_comments(self, video_id: str) -> Mapping[str, Any]:
        query = urlencode(
            {
                "part": "id,snippet",
                "videoId": video_id,
                "maxResults": "100",
                "order": "time",
            }
        )
        return self._transport.request_json(
            method="GET",
            url=f"{self.api_base}/commentThreads?{query}",
            headers=self._headers(),
        )


def _validate_request(request: YouTubeUploadRequest) -> None:
    if not request.video_path.is_file():
        raise YouTubePolicyBlocked("VIDEO_ARTIFACT_MISSING", str(request.video_path))
    if not request.title.strip() or not request.description.strip():
        raise YouTubePolicyBlocked(
            "YOUTUBE_METADATA_REQUIRED", "title and description are required"
        )
    if request.privacy_status != "unlisted":
        raise YouTubePolicyBlocked(
            "YOUTUBE_PRIVACY_POLICY",
            "the comment/readback workflow requires an unlisted video",
        )
    if request.first_comment is not None and not request.first_comment.strip():
        raise YouTubePolicyBlocked(
            "YOUTUBE_COMMENT_POLICY", "first comment cannot be empty"
        )
    if type(request.contains_synthetic_media) is not bool:
        raise YouTubePolicyBlocked(
            "YOUTUBE_SYNTHETIC_MEDIA_POLICY",
            "contains_synthetic_media must be an explicit boolean",
        )


def _request_fingerprint(request: YouTubeUploadRequest) -> str:
    try:
        artifact_hash = hashlib.sha256(request.video_path.read_bytes()).hexdigest()
    except OSError as error:
        raise YouTubePolicyBlocked(
            "VIDEO_ARTIFACT_READ_FAILED", str(request.video_path)
        ) from error
    canonical = {
        "artifactSha256": artifact_hash,
        "title": request.title,
        "description": request.description,
        "tags": list(request.tags),
        "privacyStatus": request.privacy_status,
        "firstComment": request.first_comment,
        "containsSyntheticMedia": request.contains_synthetic_media,
    }
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _idempotency_key(request: YouTubeUploadRequest) -> str:
    key = request.idempotency_key or request.request_id
    if not _REQUEST_KEY_RE.fullmatch(key):
        raise YouTubePolicyBlocked(
            "YOUTUBE_IDEMPOTENCY_KEY_INVALID", "invalid idempotency key"
        )
    return key


def _first_item(payload: Mapping[str, Any], code: str) -> Mapping[str, Any]:
    items = payload.get("items")
    if not isinstance(items, list) or not items or not isinstance(items[0], Mapping):
        raise YouTubePolicyBlocked(code, "provider returned no matching item")
    return items[0]


def _comment_id(payload: Mapping[str, Any]) -> str | None:
    top_level = payload.get("snippet", {}).get("topLevelComment", {})
    if isinstance(top_level, Mapping) and top_level.get("id"):
        return str(top_level["id"])
    if payload.get("id"):
        return str(payload["id"])
    return None


def _tags_match(readback_tags: Any, requested_tags: tuple[str, ...]) -> bool:
    """Compare tags as a multiset because YouTube may reorder them on readback."""

    if not isinstance(readback_tags, list):
        readback_tags = [] if readback_tags is None else [readback_tags]
    return sorted(str(tag) for tag in readback_tags) == sorted(requested_tags)


class YouTubeDataApiPublisher:
    """Upload, comment, and verify one YouTube video through the API client."""

    def __init__(
        self,
        client: YouTubeDataApiClient,
        *,
        expected_channel_id: str,
        idempotency_store: YouTubeIdempotencyStore | None = None,
    ) -> None:
        if not expected_channel_id.strip():
            raise ValueError("expected_channel_id is required")
        self.client = client
        self.expected_channel_id = expected_channel_id
        self.idempotency_store = idempotency_store or YouTubeIdempotencyStore()

    def _ensure_synthetic_media_disclosure(
        self, request: YouTubeUploadRequest, *, video_id: str
    ) -> bool:
        """Set disclosure and verify YouTube's videos.update response."""

        if not request.contains_synthetic_media:
            return False

        video = _first_item(
            self.client.read_video(video_id), "YOUTUBE_VIDEO_READBACK_NOT_FOUND"
        )
        if str(video.get("id") or "") != video_id:
            raise YouTubePolicyBlocked(
                "YOUTUBE_VIDEO_ID_MISMATCH", "readback ID differs from upload ID"
            )
        snippet = video.get("snippet")
        current_status = video.get("status")
        if not isinstance(snippet, Mapping) or not isinstance(current_status, Mapping):
            raise YouTubePolicyBlocked(
                "YOUTUBE_VIDEO_READBACK_INVALID", "snippet/status are required"
            )
        if str(snippet.get("channelId") or "") != self.expected_channel_id:
            raise YouTubePolicyBlocked(
                "YOUTUBE_CHANNEL_MISMATCH", "readback channel differs from target"
            )
        if str(current_status.get("privacyStatus") or "") != request.privacy_status:
            raise YouTubePolicyBlocked(
                "YOUTUBE_PRIVACY_READBACK_MISMATCH",
                "privacy differs before synthetic media disclosure update",
            )

        # videos.update replaces mutable properties in the supplied status part.
        # Preserve the current values while changing only the disclosure flag.
        status_update = {
            name: current_status[name]
            for name in (
                "privacyStatus",
                "embeddable",
                "license",
                "publicStatsViewable",
                "selfDeclaredMadeForKids",
            )
            if name in current_status
        }
        status_update["containsSyntheticMedia"] = True
        updated = self.client.update_video_status(video_id, status_update)
        updated_status = updated.get("status")
        if (
            str(updated.get("id") or "") != video_id
            or not isinstance(updated_status, Mapping)
            or updated_status.get("containsSyntheticMedia") is not True
        ):
            raise YouTubePolicyBlocked(
                "YOUTUBE_SYNTHETIC_MEDIA_UPDATE_MISMATCH",
                "videos.update did not confirm the requested disclosure",
            )
        return True

    def _verify_uploaded_video(
        self,
        request: YouTubeUploadRequest,
        *,
        video_id: str,
        inserted_comment_id: str | None,
        synthetic_media_update_confirmed: bool = False,
    ) -> YouTubePublishReceipt:
        """Read back one uploaded video without creating another upload."""

        video = _first_item(
            self.client.read_video(video_id), "YOUTUBE_VIDEO_READBACK_NOT_FOUND"
        )
        snippet = video.get("snippet")
        status = video.get("status")
        if not isinstance(snippet, Mapping) or not isinstance(status, Mapping):
            raise YouTubePolicyBlocked(
                "YOUTUBE_VIDEO_READBACK_INVALID", "snippet/status are required"
            )
        if str(video.get("id")) != video_id:
            raise YouTubePolicyBlocked(
                "YOUTUBE_VIDEO_ID_MISMATCH", "readback ID differs from upload ID"
            )
        channel_id = str(snippet.get("channelId") or "")
        if channel_id != self.expected_channel_id:
            raise YouTubePolicyBlocked(
                "YOUTUBE_CHANNEL_MISMATCH", "readback channel differs from target"
            )
        readback_privacy = str(status.get("privacyStatus") or "")
        readback_value = status.get("containsSyntheticMedia")
        readback_contains_synthetic_media = readback_value is True
        disclosure_confirmed = (
            readback_contains_synthetic_media
            or synthetic_media_update_confirmed
        )
        if (
            (request.contains_synthetic_media and not disclosure_confirmed)
            or (readback_value is False and request.contains_synthetic_media)
            or (not request.contains_synthetic_media and readback_value is True)
        ):
            raise YouTubePolicyBlocked(
                "YOUTUBE_SYNTHETIC_MEDIA_READBACK_MISMATCH",
                "synthetic media disclosure differs from the requested value",
            )
        metadata_match = (
            str(snippet.get("title") or "") == request.title
            and str(snippet.get("description") or "") == request.description
            and _tags_match(snippet.get("tags"), request.tags)
            and readback_privacy == request.privacy_status
        )
        if not metadata_match:
            raise YouTubePolicyBlocked(
                "YOUTUBE_METADATA_READBACK_MISMATCH",
                "title, description, tags, or privacy differs",
            )

        processing_status: str | None = None
        processing = video.get("processingDetails")
        if processing is not None:
            if not isinstance(processing, Mapping):
                raise YouTubePolicyBlocked(
                    "YOUTUBE_PROCESSING_READBACK_INVALID",
                    "processingDetails is not an object",
                )
            processing_status = str(processing.get("processingStatus") or "") or None
            if processing_status in {"failed", "rejected"}:
                raise YouTubePolicyBlocked(
                    "YOUTUBE_PROCESSING_FAILED",
                    "YouTube reported a failed processing state",
                )

        player_verified = False
        player = video.get("player")
        if player is not None:
            player_verified = isinstance(player, Mapping) and bool(
                player.get("embedHtml")
                or player.get("embedWidth")
                or player.get("embedHeight")
            )
            if not player_verified:
                raise YouTubePolicyBlocked(
                    "YOUTUBE_PLAYER_READBACK_INVALID",
                    "player readback does not contain an embeddable representation",
                )

        comment_match = True
        readback_comment_id: str | None = None
        if request.first_comment:
            comment_match = False
            for attempt in range(5):
                comments = self.client.read_comments(video_id).get("items")
                if isinstance(comments, list):
                    for item in comments:
                        if not isinstance(item, Mapping):
                            continue
                        item_snippet = item.get("snippet")
                        if not isinstance(item_snippet, Mapping):
                            continue
                        top_level = item_snippet.get("topLevelComment")
                        if not isinstance(top_level, Mapping):
                            continue
                        top_snippet = top_level.get("snippet")
                        if not isinstance(top_snippet, Mapping):
                            continue
                        candidate_ids = {
                            str(item.get("id")) if item.get("id") else "",
                            str(top_level.get("id")) if top_level.get("id") else "",
                        }
                        comment_id_match = (
                            inserted_comment_id is None
                            or inserted_comment_id in candidate_ids
                        )
                        if (
                            str(item_snippet.get("videoId") or "") == video_id
                            and str(top_snippet.get("textOriginal") or "")
                            == request.first_comment
                            and comment_id_match
                        ):
                            comment_match = True
                            readback_comment_id = str(
                                top_level.get("id")
                                or item.get("id")
                                or inserted_comment_id
                            )
                            break
                if comment_match or attempt == 4:
                    break
                # YouTube commentThreads can lag comments.insert. Only retry
                # the readback; never insert the upload or comment a second time.
                time.sleep(0.5 * (2**attempt))
            if not comment_match:
                raise YouTubePolicyBlocked(
                    "YOUTUBE_COMMENT_READBACK_MISMATCH",
                    "first comment text or video ID differs",
                )

        return YouTubePublishReceipt(
            status="VERIFIED",
            request_id=request.request_id,
            video_id=video_id,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            channel_id=channel_id,
            requested_privacy=request.privacy_status,
            readback_privacy=readback_privacy,
            metadata_match=True,
            comment_match=comment_match,
            comment_id=readback_comment_id or inserted_comment_id,
            idempotency_key=_idempotency_key(request),
            request_fingerprint=_request_fingerprint(request),
            processing_status=processing_status,
            player_verified=player_verified,
            contains_synthetic_media=disclosure_confirmed,
        )

    def publish(self, request: YouTubeUploadRequest) -> YouTubePublishReceipt:
        _validate_request(request)
        key = _idempotency_key(request)
        fingerprint = _request_fingerprint(request)
        existing = self.idempotency_store.get(key)
        if existing is not None:
            if (
                existing.request_fingerprint
                and existing.request_fingerprint != fingerprint
            ):
                raise YouTubePolicyBlocked(
                    "YOUTUBE_IDEMPOTENCY_CONFLICT",
                    "idempotency key was already used for different content",
                )
            if existing.status == "VERIFIED":
                return replace(existing, duplicate_prevented=True)
            if existing.status != "PENDING_READBACK":
                raise YouTubePolicyBlocked(
                    "YOUTUBE_IDEMPOTENCY_LEDGER_INVALID",
                    "idempotency key has an unrecoverable receipt state",
                )
            disclosure_confirmed = self._ensure_synthetic_media_disclosure(
                request, video_id=existing.video_id
            )
            recovered = self._verify_uploaded_video(
                request,
                video_id=existing.video_id,
                inserted_comment_id=existing.comment_id,
                synthetic_media_update_confirmed=disclosure_confirmed,
            )
            self.idempotency_store.put(key, recovered)
            return replace(recovered, duplicate_prevented=True)

        upload_response = self.client.insert_video(request)
        video_id = str(upload_response.get("id") or "").strip()
        if not video_id:
            raise YouTubePolicyBlocked(
                "YOUTUBE_UPLOAD_ID_MISSING", "videos.insert returned no video ID"
            )

        pending = YouTubePublishReceipt(
            status="PENDING_READBACK",
            request_id=request.request_id,
            video_id=video_id,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            channel_id=self.expected_channel_id,
            requested_privacy=request.privacy_status,
            readback_privacy=request.privacy_status,
            metadata_match=False,
            comment_match=False if request.first_comment else True,
            comment_id=None,
            idempotency_key=key,
            request_fingerprint=fingerprint,
        )
        self.idempotency_store.put(key, pending)

        disclosure_confirmed = self._ensure_synthetic_media_disclosure(
            request, video_id=video_id
        )

        inserted_comment_id: str | None = None
        if request.first_comment:
            comment_response = self.client.insert_first_comment(
                video_id, request.first_comment
            )
            inserted_comment_id = _comment_id(comment_response)
            if not inserted_comment_id:
                raise YouTubePolicyBlocked(
                    "YOUTUBE_COMMENT_ID_MISSING",
                    "commentThreads.insert returned no comment ID",
                )
            self.idempotency_store.put(
                key, replace(pending, comment_id=inserted_comment_id)
            )

        receipt = self._verify_uploaded_video(
            request,
            video_id=video_id,
            inserted_comment_id=inserted_comment_id,
            synthetic_media_update_confirmed=disclosure_confirmed,
        )
        self.idempotency_store.put(key, receipt)
        return receipt


class FakeYouTubePublisher:
    """Local provider double; no network, OAuth, or external side effect."""

    def __init__(
        self,
        channel_id: str = "fake-channel",
        *,
        idempotency_store: YouTubeIdempotencyStore | None = None,
    ) -> None:
        self.channel_id = channel_id
        self._videos: dict[str, dict[str, Any]] = {}
        self.idempotency_store = idempotency_store or YouTubeIdempotencyStore()

    def publish(self, request: YouTubeUploadRequest) -> YouTubePublishReceipt:
        _validate_request(request)
        key = _idempotency_key(request)
        fingerprint = _request_fingerprint(request)
        existing = self.idempotency_store.get(key)
        if existing is not None:
            if (
                existing.request_fingerprint
                and existing.request_fingerprint != fingerprint
            ):
                raise YouTubePolicyBlocked(
                    "YOUTUBE_IDEMPOTENCY_CONFLICT",
                    "idempotency key was already used for different content",
                )
            return replace(existing, duplicate_prevented=True)

        video_id = f"fake-{request.request_id}"
        comment_id = f"fake-comment-{request.request_id}" if request.first_comment else None
        self._videos[video_id] = {
            "videoId": video_id,
            "channelId": self.channel_id,
            "title": request.title,
            "description": request.description,
            "tags": list(request.tags),
            "privacyStatus": request.privacy_status,
            "containsSyntheticMedia": request.contains_synthetic_media,
            "firstComment": request.first_comment,
            "commentId": comment_id,
        }
        readback = self.readback(video_id)
        metadata_match = (
            readback["channelId"] == self.channel_id
            and readback["title"] == request.title
            and readback["description"] == request.description
            and _tags_match(readback.get("tags"), request.tags)
            and readback["privacyStatus"] == request.privacy_status
        )
        comment_match = readback["firstComment"] == request.first_comment
        status = "VERIFIED" if metadata_match and comment_match else "UNVERIFIED"
        receipt = YouTubePublishReceipt(
            status=status,
            request_id=request.request_id,
            video_id=video_id,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            channel_id=self.channel_id,
            requested_privacy=request.privacy_status,
            readback_privacy=str(readback["privacyStatus"]),
            metadata_match=metadata_match,
            comment_match=comment_match,
            comment_id=readback["commentId"],
            idempotency_key=key,
            request_fingerprint=fingerprint,
            processing_status="succeeded",
            player_verified=True,
            contains_synthetic_media=request.contains_synthetic_media,
        )
        if status == "VERIFIED":
            self.idempotency_store.put(key, receipt)
        return receipt

    def readback(self, video_id: str) -> dict[str, Any]:
        try:
            return dict(self._videos[video_id])
        except KeyError as error:
            raise YouTubePolicyBlocked(
                "YOUTUBE_READBACK_NOT_FOUND", video_id
            ) from error
