#!/usr/bin/env python3
"""Authorize and keep named, local YouTube OAuth profiles.

This utility intentionally uses only the standard library.  It never prints
tokens or client credentials, retains the legacy single-profile file untouched,
and verifies the selected YouTube channel before saving a new profile.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen


SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from python.kpop_shortform.settings import CONFIG_DIR, local_path

CONFIG_ROOT = local_path("oauth_dir", CONFIG_DIR / "youtube-oauth")
LEGACY_CONFIG = local_path("legacy_client_file", CONFIG_DIR / "youtube-oauth.json")
AUTHORIZATION_URI = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
)


class OAuthProfileError(RuntimeError):
    """A user-actionable authorization or local profile error."""


def _fail(message: str) -> None:
    raise OAuthProfileError(message)


def _profile_name(value: str) -> str:
    if not value or len(value) > 64 or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in value):
        _fail("profile must use lowercase letters, digits, and hyphens only")
    return value


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    _ensure_private_directory(path.parent)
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


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        _fail(f"cannot read {label}; check its local file")
    if not isinstance(payload, dict):
        _fail(f"{label} has an invalid JSON object")
    return payload


def _client_path(config_root: Path) -> Path:
    return config_root / "client.json"


def _profiles_path(config_root: Path) -> Path:
    return config_root / "profiles"


def _normalized_client_config(payload: dict[str, Any], *, label: str) -> dict[str, str]:
    """Extract a client configuration from Google OAuth JSON or our legacy shape."""
    candidate: Any = payload
    for key in ("installed", "web"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            candidate = nested
            break
    client_id = candidate.get("client_id", candidate.get("clientId"))
    client_secret = candidate.get("client_secret", candidate.get("clientSecret"))
    authorization_uri = candidate.get("auth_uri", candidate.get("authorizationUri", AUTHORIZATION_URI))
    token_uri = candidate.get("token_uri", candidate.get("tokenUri", DEFAULT_TOKEN_URI))
    if not isinstance(client_id, str) or not client_id:
        _fail(f"{label} has no reusable client ID")
    if not isinstance(client_secret, str) or not client_secret:
        _fail(f"{label} has no reusable client secret")
    if not isinstance(authorization_uri, str) or not authorization_uri.startswith("https://"):
        _fail(f"{label} has an invalid authorization endpoint")
    if not isinstance(token_uri, str) or not token_uri.startswith("https://"):
        _fail(f"{label} has an invalid token endpoint")
    return {
        "schemaVersion": 1,
        "authorizationUri": authorization_uri,
        "tokenUri": token_uri,
        "clientId": client_id,
        "clientSecret": client_secret,
    }


def bootstrap_client(*, legacy_path: Path, config_root: Path) -> Path:
    """Copy only OAuth client configuration; never migrate a legacy token."""
    destination = _client_path(config_root)
    if destination.exists():
        _fail(f"client configuration already exists: {destination}")
    legacy = _read_json(legacy_path, label="legacy OAuth configuration")
    _write_private_json(destination, _normalized_client_config(legacy, label="legacy OAuth configuration"))
    return destination


def import_client(*, client_json_path: Path, config_root: Path, replace: bool) -> Path:
    """Import a downloaded Google OAuth client JSON, backing up an existing client."""
    destination = _client_path(config_root)
    if destination.exists():
        if not replace:
            _fail(f"client configuration already exists: {destination}; pass --replace to back it up")
        backup = config_root / f"client.previous-{int(time.time())}.json"
        destination.replace(backup)
        os.chmod(backup, 0o600)
    payload = _read_json(client_json_path, label="downloaded Google OAuth client JSON")
    _write_private_json(
        destination,
        _normalized_client_config(payload, label="downloaded Google OAuth client JSON"),
    )
    return destination


def _load_client(config_root: Path) -> dict[str, str]:
    payload = _read_json(_client_path(config_root), label="OAuth client configuration")
    required = ("authorizationUri", "tokenUri", "clientId", "clientSecret")
    if any(not isinstance(payload.get(key), str) or not payload[key] for key in required):
        _fail("OAuth client configuration is incomplete")
    if not payload["authorizationUri"].startswith("https://") or not payload["tokenUri"].startswith("https://"):
        _fail("OAuth client configuration has an invalid endpoint")
    return {key: payload[key] for key in required}


def _pkce_verifier() -> str:
    return secrets.token_urlsafe(64)


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class _CallbackServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.code: str | None = None
        self.state: str | None = None
        self.error: str | None = None


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    server: _CallbackServer

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        query = parse_qs(urlparse(self.path).query)
        self.server.code = query.get("code", [None])[0]
        self.server.state = query.get("state", [None])[0]
        self.server.error = query.get("error", [None])[0]
        if self.server.code:
            message = "Authorization received. You may close this tab and return to the terminal."
            status = 200
        else:
            message = "Authorization was not completed. You may close this tab and return to the terminal."
            status = 400
        encoded = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def _open_system_browser(url: str) -> None:
    """Ask Windows to open the signed-in system browser without handling login."""
    try:
        subprocess.Popen(
            ["explorer.exe", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        raise OAuthProfileError(
            "could not open the Windows system browser; open the displayed URL manually"
        ) from error


def _wait_for_callback(server: _CallbackServer, *, expected_state: str, timeout: int) -> str:
    deadline = time.monotonic() + timeout
    server.timeout = 1
    while time.monotonic() < deadline:
        server.handle_request()
        if server.code is not None or server.error is not None:
            break
    if server.error:
        _fail(f"Google authorization was not completed ({server.error})")
    if server.state != expected_state:
        _fail("OAuth state validation failed; no token was saved")
    if not server.code:
        _fail("authorization timed out; no token was saved")
    return server.code


def _post_form(url: str, fields: dict[str, str]) -> dict[str, Any]:
    request = Request(
        url,
        data=urlencode(fields).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read()
    except HTTPError as error:
        _fail(f"Google token exchange failed (HTTP {error.code}); no token was saved")
    except (URLError, OSError, TimeoutError):
        _fail("Google token exchange could not be reached; no token was saved")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _fail("Google token exchange returned an invalid response; no token was saved")
    if not isinstance(payload, dict):
        _fail("Google token exchange returned an invalid response; no token was saved")
    return payload


def _authenticated_channel(access_token: str) -> dict[str, str]:
    request = Request(
        "https://www.googleapis.com/youtube/v3/channels?part=id%2Csnippet&mine=true",
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, OSError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError):
        _fail("YouTube channel readback failed; no token was saved")
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        _fail("authenticated YouTube channel was ambiguous or unavailable; no token was saved")
    snippet = items[0].get("snippet")
    channel_id = items[0].get("id")
    title = snippet.get("title") if isinstance(snippet, dict) else None
    if not isinstance(channel_id, str) or not channel_id or not isinstance(title, str) or not title:
        _fail("authenticated YouTube channel was invalid; no token was saved")
    return {"id": channel_id, "title": title}


def _save_authorized_profile(
    *,
    profile: str,
    config_root: Path,
    payload: dict[str, Any],
    expected_channel_id: str | None,
    replace_existing: bool,
) -> tuple[Path, Path | None]:
    profile = _profile_name(profile)
    destination = _profiles_path(config_root) / f"{profile}.json"
    channel = payload.get("channel")
    if payload.get("profile") != profile or not isinstance(channel, dict):
        _fail("authorized profile identity is invalid; no token was saved")
    if expected_channel_id and channel.get("id") != expected_channel_id:
        _fail("authenticated channel does not match the expected channel; no token was saved")

    backup: Path | None = None
    if destination.exists():
        if not replace_existing:
            _fail(f"profile already exists: {destination}; pass --replace-existing to back it up")
        if not expected_channel_id:
            _fail("--replace-existing requires --expected-channel-id; no profile was changed")
        previous = _read_json(destination, label="existing OAuth profile")
        previous_channel = previous.get("channel")
        if (
            previous.get("profile") != profile
            or not isinstance(previous_channel, dict)
            or previous_channel.get("id") != expected_channel_id
        ):
            _fail("existing OAuth profile does not match the expected channel; no profile was changed")

        backup_directory = config_root / "backups"
        _ensure_private_directory(backup_directory)
        timestamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        try:
            descriptor, filename = tempfile.mkstemp(
                prefix=f"{profile}-pre-recovery-{timestamp}-",
                suffix=".json",
                dir=backup_directory,
            )
            backup = Path(filename)
            with os.fdopen(descriptor, "wb") as output, destination.open("rb") as source:
                shutil.copyfileobj(source, output)
        except OSError:
            if backup is not None:
                backup.unlink(missing_ok=True)
            _fail("could not create a private backup; existing OAuth profile was not changed")

    _write_private_json(destination, payload)
    return destination, backup


def authorize(
    *,
    profile: str,
    config_root: Path,
    timeout: int,
    open_system_browser: bool,
    expected_channel_id: str | None = None,
    replace_existing: bool = False,
) -> tuple[Path, Path | None]:
    profile = _profile_name(profile)
    destination = _profiles_path(config_root) / f"{profile}.json"
    if destination.exists() and not replace_existing:
        _fail(f"profile already exists: {destination}; pass --replace-existing to back it up")
    if replace_existing and not expected_channel_id:
        _fail("--replace-existing requires --expected-channel-id; no profile was changed")
    client = _load_client(config_root)
    server = _CallbackServer()
    try:
        redirect_uri = f"http://127.0.0.1:{server.server_port}"
        state = secrets.token_urlsafe(32)
        verifier = _pkce_verifier()
        authorization_params = {
            'client_id': client['clientId'],
            'redirect_uri': redirect_uri,
            'response_type': 'code',
            'scope': ' '.join(SCOPES),
            'access_type': 'offline',
            'prompt': 'consent',
            'state': state,
            'code_challenge': _pkce_challenge(verifier),
            'code_challenge_method': 'S256',
        }
        authorization_url = f"{client['authorizationUri']}?{urlencode(authorization_params)}"
        print("Open the following URL in the signed-in Windows Chrome browser:", flush=True)
        print(authorization_url, flush=True)
        if open_system_browser:
            _open_system_browser(authorization_url)
        code = _wait_for_callback(server, expected_state=state, timeout=timeout)
    finally:
        server.server_close()
    token = _post_form(
        client["tokenUri"],
        {
            "client_id": client["clientId"],
            "client_secret": client["clientSecret"],
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
    )
    access_token = token.get("access_token")
    refresh_token = token.get("refresh_token")
    expires_in = token.get("expires_in")
    if not isinstance(access_token, str) or not access_token or not isinstance(refresh_token, str) or not refresh_token:
        _fail("Google did not return an offline refresh token; no token was saved")
    if not isinstance(expires_in, int):
        _fail("Google returned an invalid expiry; no token was saved")
    channel = _authenticated_channel(access_token)
    if expected_channel_id and channel["id"] != expected_channel_id:
        _fail("authenticated channel does not match the expected channel; no token was saved")
    now = int(time.time())
    return _save_authorized_profile(
        profile=profile,
        config_root=config_root,
        payload={
            "schemaVersion": 1,
            "profile": profile,
            "channel": channel,
            "token": {
                "accessToken": access_token,
                "refreshToken": refresh_token,
                "tokenType": token.get("token_type", "Bearer"),
                "scope": token.get("scope", " ".join(SCOPES)),
                "createdAt": now,
                "expiresAt": now + expires_in,
            },
        },
        expected_channel_id=expected_channel_id,
        replace_existing=replace_existing,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Authorize named local YouTube OAuth profiles")
    parser.add_argument("--config-root", type=Path, default=CONFIG_ROOT, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    bootstrap = commands.add_parser("bootstrap-client", help="copy reusable client configuration from legacy local config")
    bootstrap.add_argument("--legacy-config", type=Path, default=LEGACY_CONFIG)
    imported = commands.add_parser("import-client", help="import a downloaded Google OAuth client JSON")
    imported.add_argument("--client-json", type=Path, required=True)
    imported.add_argument("--replace", action="store_true")
    authorization = commands.add_parser("authorize", help="create and verify one new YouTube channel profile")
    authorization.add_argument("--profile", required=True)
    authorization.add_argument("--timeout", type=int, default=300)
    authorization.add_argument("--open-system-browser", action="store_true")
    authorization.add_argument("--expected-channel-id")
    authorization.add_argument("--replace-existing", action="store_true")
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        if args.command == "bootstrap-client":
            saved = bootstrap_client(legacy_path=args.legacy_config.expanduser(), config_root=args.config_root.expanduser())
            print(f"CLIENT_BOOTSTRAPPED path={saved}")
        elif args.command == "import-client":
            saved = import_client(
                client_json_path=args.client_json.expanduser(),
                config_root=args.config_root.expanduser(),
                replace=args.replace,
            )
            print(f"CLIENT_IMPORTED path={saved}")
        else:
            if args.timeout < 30 or args.timeout > 900:
                _fail("timeout must be between 30 and 900 seconds")
            saved, backup = authorize(
                profile=args.profile,
                config_root=args.config_root.expanduser(),
                timeout=args.timeout,
                open_system_browser=args.open_system_browser,
                expected_channel_id=args.expected_channel_id,
                replace_existing=args.replace_existing,
            )
            profile = _read_json(saved, label="saved OAuth profile")
            channel = profile["channel"]
            backup_info = f" backupPath={backup}" if backup else ""
            print(
                f"PROFILE_VERIFIED profile={args.profile} channelId={channel['id']} "
                f"channelTitle={channel['title']}{backup_info}"
            )
        return 0
    except OAuthProfileError as error:
        print(f"OAUTH_PROFILE_BLOCKED: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
