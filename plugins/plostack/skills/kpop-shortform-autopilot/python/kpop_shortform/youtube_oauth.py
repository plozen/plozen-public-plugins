"""Runtime bridge from global YouTube OAuth profiles to the Python publisher.

The global profile store owns the client secret and refresh token.  This module
only reads it at runtime, refreshes an expired access token when explicitly
allowed, and constructs the existing publisher boundary.  It never writes OAuth data into the skill source tree.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .publishers.youtube import (
    UrllibYouTubeTransport,
    YouTubeDataApiClient,
    YouTubeDataApiPublisher,
    YouTubeIdempotencyStore,
)


from .settings import CONFIG_DIR, SETTINGS, local_path

DEFAULT_OAUTH_ROOT = local_path("oauth_dir", CONFIG_DIR / "youtube-oauth")
KPOP_SHORTFORM_PROFILE = SETTINGS.get("profile", "kpop-shortform")
KPOP_SHORTFORM_CHANNEL_ID = SETTINGS.get("channel_id", "").strip()
_PROFILE_NAME = re.compile(r"^[a-z0-9-]{1,64}$")


class YouTubeOAuthRuntimeError(ValueError):
    """A non-secret, user-actionable OAuth runtime failure."""


@dataclass(frozen=True)
class YouTubeAccessCredentials:
    profile: str
    channel_id: str
    channel_title: str
    access_token: str = field(repr=False)


def _ensure_private(path: Path, *, label: str) -> None:
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as error:
        raise YouTubeOAuthRuntimeError(f"cannot inspect {label}") from error
    if mode & 0o077:
        raise YouTubeOAuthRuntimeError(f"{label} must not be accessible by group or others")


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    _ensure_private(path, label=label)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise YouTubeOAuthRuntimeError(f"cannot read {label}") from error
    if not isinstance(payload, dict):
        raise YouTubeOAuthRuntimeError(f"{label} is invalid")
    return payload


def _profile_path(profile: str, root: Path) -> Path:
    if not _PROFILE_NAME.fullmatch(profile):
        raise YouTubeOAuthRuntimeError("OAuth profile name is invalid")
    return root / "profiles" / f"{profile}.json"


def _write_profile(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def _validated_profile(payload: Mapping[str, Any], profile: str, expected_channel_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if payload.get("profile") != profile:
        raise YouTubeOAuthRuntimeError("OAuth profile identity does not match its file name")
    channel = payload.get("channel")
    token = payload.get("token")
    if not isinstance(channel, dict) or not isinstance(token, dict):
        raise YouTubeOAuthRuntimeError("OAuth profile is incomplete")
    if channel.get("id") != expected_channel_id:
        raise YouTubeOAuthRuntimeError("OAuth profile channel does not match the K-pop target")
    if not isinstance(channel.get("title"), str) or not channel["title"].strip():
        raise YouTubeOAuthRuntimeError("OAuth profile channel metadata is invalid")
    for field_name in ("accessToken", "refreshToken"):
        if not isinstance(token.get(field_name), str) or not token[field_name].strip():
            raise YouTubeOAuthRuntimeError("OAuth profile token is incomplete")
    if not isinstance(token.get("expiresAt"), int):
        raise YouTubeOAuthRuntimeError("OAuth profile expiry is invalid")
    return channel, token


def _refresh_access_token(*, root: Path, profile_path: Path, payload: dict[str, Any], token: dict[str, Any]) -> dict[str, Any]:
    client = _read_json(root / "client.json", label="OAuth client configuration")
    client_id = client.get("clientId")
    client_secret = client.get("clientSecret")
    token_uri = client.get("tokenUri")
    if not all(isinstance(value, str) and value for value in (client_id, client_secret, token_uri)):
        raise YouTubeOAuthRuntimeError("OAuth client configuration is incomplete")
    if token_uri != "https://oauth2.googleapis.com/token":
        raise YouTubeOAuthRuntimeError("Invalid OAuth token endpoint")
    request = Request(
        token_uri,
        data=urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": token["refreshToken"],
                "grant_type": "refresh_token",
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            refreshed = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, OSError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise YouTubeOAuthRuntimeError("OAuth token refresh failed; reauthorize the profile if needed") from error
    if not isinstance(refreshed, dict) or not isinstance(refreshed.get("access_token"), str):
        raise YouTubeOAuthRuntimeError("OAuth token refresh returned an invalid response")
    expires_in = refreshed.get("expires_in")
    if not isinstance(expires_in, int) or expires_in <= 0:
        raise YouTubeOAuthRuntimeError("OAuth token refresh returned an invalid expiry")
    updated_token = dict(token)
    updated_token["accessToken"] = refreshed["access_token"]
    updated_token["expiresAt"] = int(time.time()) + expires_in
    if isinstance(refreshed.get("token_type"), str):
        updated_token["tokenType"] = refreshed["token_type"]
    payload = dict(payload)
    payload["token"] = updated_token
    _write_profile(profile_path, payload)
    return updated_token


def load_youtube_access_credentials(
    *,
    profile: str = KPOP_SHORTFORM_PROFILE,
    expected_channel_id: str = KPOP_SHORTFORM_CHANNEL_ID,
    root: Path = DEFAULT_OAUTH_ROOT,
    allow_network: bool = False,
    now: int | None = None,
) -> YouTubeAccessCredentials:
    """Load a verified global profile; refresh only with explicit network opt-in."""

    if not expected_channel_id.strip():
        raise YouTubeOAuthRuntimeError("Configure the expected YouTube channel in shortform.json first")
    root = root.expanduser()
    profile_path = _profile_path(profile, root)
    payload = _read_json(profile_path, label="OAuth profile")
    channel, token = _validated_profile(payload, profile, expected_channel_id)
    current_time = int(time.time()) if now is None else now
    if token["expiresAt"] <= current_time + 60:
        if not allow_network:
            raise YouTubeOAuthRuntimeError("OAuth access token refresh is required; live network is disabled")
        token = _refresh_access_token(
            root=root,
            profile_path=profile_path,
            payload=payload,
            token=token,
        )
    return YouTubeAccessCredentials(
        profile=profile,
        channel_id=str(channel["id"]),
        channel_title=str(channel["title"]),
        access_token=str(token["accessToken"]),
    )


def build_kpop_youtube_publisher(
    *,
    state_directory: Path | None = None,
    allow_network: bool = False,
    root: Path = DEFAULT_OAUTH_ROOT,
) -> YouTubeDataApiPublisher:
    """Construct the live-capable publisher for the configured channel."""

    credentials = load_youtube_access_credentials(
        root=root,
        allow_network=allow_network,
    )
    return YouTubeDataApiPublisher(
        YouTubeDataApiClient(
            credentials.access_token,
            UrllibYouTubeTransport(allow_network=allow_network),
        ),
        expected_channel_id=credentials.channel_id,
        idempotency_store=YouTubeIdempotencyStore(state_directory),
    )
