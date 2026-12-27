"""Opt-in Google Cloud Text-to-Speech REST adapter."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .runtime_config import RuntimeConfigError, load_runtime_credentials
from .tts import (
    DEFAULT_TTS_SPEED,
    EncodedAudioArtifact,
    validate_external_audio_output_dir,
    write_encoded_audio_artifact,
)


class GoogleCloudTTSError(ValueError):
    """Sanitized TTS failure that never includes credentials or response bodies."""

    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


GoogleTTSTransport = Callable[[str, Mapping[str, str], bytes, float], bytes]

_SYNTHESIZE_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
_VOICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_LANGUAGE_CODE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AUDIO_ENCODINGS = {
    "LINEAR16": "wav",
    "MP3": "mp3",
    "OGG_OPUS": "ogg",
    "MULAW": "wav",
    "ALAW": "wav",
}
_MAX_TEXT_BYTES = 5000


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _strict_json_loads(raw: bytes) -> Any:
    text = raw.decode("utf-8", errors="strict")
    return json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_constant=_reject_json_constant,
    )


def _https_transport(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout: float,
) -> bytes:
    request = Request(url, data=body, headers=dict(headers), method="POST")
    with urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", 200)
        if not 200 <= status < 300:
            raise HTTPError(url, status, "HTTP request failed", response.headers, None)
        return response.read()


@dataclass(frozen=True)
class _ValidatedSynthesisInput:
    text: str
    voice_name: str
    language_code: str
    audio_encoding: str
    speed: float


class GoogleCloudTTSAdapter:
    """Synthesize speech through Cloud TTS after explicit network opt-in."""

    def __init__(
        self,
        *,
        allow_network: bool = False,
        transport: GoogleTTSTransport | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.allow_network = allow_network
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    def __repr__(self) -> str:
        return f"GoogleCloudTTSAdapter(allow_network={self.allow_network})"

    @staticmethod
    def _validate_inputs(
        text: str,
        *,
        voice_name: str,
        language_code: str,
        audio_encoding: str,
        speed: float,
        request_id: str,
    ) -> _ValidatedSynthesisInput:
        if type(text) is not str or not text.strip():
            raise GoogleCloudTTSError("GOOGLE_TTS_TEXT_REQUIRED", "non-empty text is required")
        try:
            text_size = len(text.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            raise GoogleCloudTTSError("GOOGLE_TTS_TEXT_INVALID", "text must be valid UTF-8") from None
        if text_size > _MAX_TEXT_BYTES:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_TEXT_TOO_LONG", "text exceeds the 5000-byte request limit"
            )
        if type(voice_name) is not str or not _VOICE_NAME_RE.fullmatch(voice_name):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_VOICE_INVALID", "voice_name must be a valid voice identifier"
            )
        if type(language_code) is not str or not _LANGUAGE_CODE_RE.fullmatch(language_code):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_LANGUAGE_INVALID", "language_code must be a valid language tag"
            )
        if type(audio_encoding) is not str:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_ENCODING_INVALID", "audio_encoding is not supported"
            )
        normalized_encoding = audio_encoding.upper()
        if normalized_encoding not in _AUDIO_ENCODINGS:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_ENCODING_INVALID", "audio_encoding is not supported"
            )
        if type(speed) not in (int, float) or not 0.25 <= float(speed) <= 2.0:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_SPEED_INVALID", "speed must be between 0.25 and 2.0"
            )
        if type(request_id) is not str or not _REQUEST_ID_RE.fullmatch(request_id):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_REQUEST_ID_INVALID", "request_id is invalid"
            )
        return _ValidatedSynthesisInput(
            text=text,
            voice_name=voice_name,
            language_code=language_code,
            audio_encoding=normalized_encoding,
            speed=float(speed),
        )

    def synthesize(
        self,
        text: str,
        *,
        voice_name: str,
        language_code: str,
        output_dir: str | Path,
        request_id: str,
        audio_encoding: str = "LINEAR16",
        speed: float = DEFAULT_TTS_SPEED,
    ) -> EncodedAudioArtifact:
        synthesis = self._validate_inputs(
            text,
            voice_name=voice_name,
            language_code=language_code,
            audio_encoding=audio_encoding,
            speed=speed,
            request_id=request_id,
        )
        if not self.allow_network:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_NETWORK_DISABLED", "explicit network opt-in is required"
            )
        try:
            destination = validate_external_audio_output_dir(output_dir)
        except (OSError, RuntimeError, TypeError, ValueError):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_OUTPUT_INVALID", "output_dir must be external to the skill source"
            ) from None

        try:
            credentials = load_runtime_credentials(required=("googleTts",))
        except RuntimeConfigError:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_API_KEY_REQUIRED", "Google TTS runtime credential is unavailable"
            ) from None
        api_key = credentials.google_tts_api_key
        if type(api_key) is not str or not api_key.strip():
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_API_KEY_REQUIRED", "Google TTS runtime credential is unavailable"
            )
        api_key = api_key.strip()

        request_metadata = (
            synthesis.text,
            synthesis.voice_name,
            synthesis.language_code,
            request_id,
            str(destination),
        )
        if any(api_key in value for value in request_metadata):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_SECRET_INPUT_BLOCKED", "credential value cannot be used as request data"
            )

        request_body = json.dumps(
            {
                "input": {"text": synthesis.text},
                "voice": {
                    "languageCode": synthesis.language_code,
                    "name": synthesis.voice_name,
                },
                "audioConfig": {
                    "audioEncoding": synthesis.audio_encoding,
                    "speakingRate": synthesis.speed,
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "x-goog-api-key": api_key,
        }
        transport = self._transport or _https_transport
        try:
            response_body = transport(
                _SYNTHESIZE_URL, headers, request_body, self._timeout_seconds
            )
        except HTTPError as error:
            error.close()
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_HTTP_FAILURE", "Google Cloud TTS request failed"
            ) from None
        except (URLError, TimeoutError, OSError):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_HTTP_FAILURE", "Google Cloud TTS request failed"
            ) from None
        except Exception:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_HTTP_FAILURE", "Google Cloud TTS request failed"
            ) from None

        try:
            response = _strict_json_loads(response_body)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_RESPONSE_INVALID", "Google Cloud TTS returned malformed JSON"
            ) from None
        if not isinstance(response, dict):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_RESPONSE_INVALID", "Google Cloud TTS returned malformed JSON"
            )
        audio_content = response.get("audioContent")
        if type(audio_content) is not str or not audio_content:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_AUDIO_MISSING", "Google Cloud TTS response has no audioContent"
            )
        try:
            audio_bytes = base64.b64decode(audio_content, validate=True)
        except (binascii.Error, ValueError):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_AUDIO_INVALID", "Google Cloud TTS returned invalid base64 audio"
            ) from None
        if not audio_bytes:
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_AUDIO_INVALID", "Google Cloud TTS returned empty audio"
            )

        try:
            return write_encoded_audio_artifact(
                audio_bytes,
                output_dir=destination,
                request_id=request_id,
                extension=_AUDIO_ENCODINGS[synthesis.audio_encoding],
                audio_encoding=synthesis.audio_encoding,
                voice_name=synthesis.voice_name,
                language_code=synthesis.language_code,
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            raise GoogleCloudTTSError(
                "GOOGLE_TTS_OUTPUT_FAILED", "could not write the external audio artifact"
            ) from None
