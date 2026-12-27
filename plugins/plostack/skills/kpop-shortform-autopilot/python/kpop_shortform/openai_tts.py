"""Opt-in OpenAI Speech API adapter for Korean Shorts narration."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from pathlib import Path
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .runtime_config import RuntimeConfigError, load_runtime_credentials
from .tts import (
    DEFAULT_TTS_SPEED,
    EncodedAudioArtifact,
    validate_external_audio_output_dir,
    write_encoded_audio_artifact,
)


class OpenAITTSError(ValueError):
    """Sanitized OpenAI TTS failure that never exposes credentials or bodies."""

    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


OpenAITTSTransport = Callable[[str, Mapping[str, str], bytes, float], bytes]

_SPEECH_URL = "https://api.openai.com/v1/audio/speech"
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AUDIO_FORMATS = {"mp3", "opus", "aac", "flac", "wav", "pcm"}
_LANGUAGE_CODES = {"ko-KR", "en-US"}
_DEFAULT_MODEL = "tts-1-hd"
_DEFAULT_VOICE = "nova"
_DEFAULT_INSTRUCTIONS = (
    "한국어 케이팝 연예 뉴스 앵커처럼 또렷하고 자연스러운 표준 한국어로 읽으세요. "
    "입력된 대본을 요약하거나 바꾸지 말고 그대로 낭독하세요. "
    "인사, 해설, 답변, 추가 문장, 반복 문장을 덧붙이지 마세요. "
    "영문 고유명사는 원래 표기를 유지하며 자연스럽게 발음하세요. "
    "발음은 분명하게, 속도는 숏폼 뉴스에 맞게 경쾌하되 서두르지 않게 유지하세요."
)


def _https_transport(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout: float,
) -> bytes:
    request = Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if not 200 <= status < 300:
                raise HTTPError(url, status, "HTTP request failed", response.headers, None)
            return response.read()
    except HTTPError:
        raise
    except (URLError, TimeoutError, OSError):
        raise


@dataclass(frozen=True)
class _ValidatedSpeechInput:
    text: str
    model: str
    voice: str
    instructions: str
    response_format: str
    speed: float
    language_code: str


class OpenAITTSAdapter:
    """Call ``/v1/audio/speech`` only after explicit network opt-in."""

    def __init__(
        self,
        *,
        allow_network: bool = False,
        transport: OpenAITTSTransport | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.allow_network = allow_network
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    def __repr__(self) -> str:
        return f"OpenAITTSAdapter(allow_network={self.allow_network})"

    @staticmethod
    def _validate_inputs(
        text: str,
        *,
        model: str,
        voice: str,
        instructions: str,
        response_format: str,
        speed: float,
        request_id: str,
        language_code: str,
    ) -> _ValidatedSpeechInput:
        if type(text) is not str or not text.strip():
            raise OpenAITTSError("OPENAI_TTS_TEXT_REQUIRED", "non-empty text is required")
        try:
            text.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise OpenAITTSError("OPENAI_TTS_TEXT_INVALID", "text must be valid UTF-8") from None
        if type(model) is not str or not _MODEL_RE.fullmatch(model):
            raise OpenAITTSError("OPENAI_TTS_MODEL_INVALID", "model is invalid")
        if type(voice) is not str or not _VOICE_RE.fullmatch(voice):
            raise OpenAITTSError("OPENAI_TTS_VOICE_INVALID", "voice is invalid")
        if type(instructions) is not str:
            raise OpenAITTSError(
                "OPENAI_TTS_INSTRUCTIONS_INVALID", "instructions must be text"
            )
        normalized_format = str(response_format).lower().strip()
        if normalized_format not in _AUDIO_FORMATS:
            raise OpenAITTSError(
                "OPENAI_TTS_FORMAT_INVALID", "response format is not supported"
            )
        if type(speed) not in (int, float) or not 0.25 <= float(speed) <= 4.0:
            raise OpenAITTSError(
                "OPENAI_TTS_SPEED_INVALID", "speed must be between 0.25 and 4.0"
            )
        if type(request_id) is not str or not _REQUEST_ID_RE.fullmatch(request_id):
            raise OpenAITTSError("OPENAI_TTS_REQUEST_ID_INVALID", "request_id is invalid")
        if type(language_code) is not str or language_code not in _LANGUAGE_CODES:
            raise OpenAITTSError(
                "OPENAI_TTS_LANGUAGE_INVALID", "language_code must be ko-KR or en-US"
            )
        return _ValidatedSpeechInput(
            text=text,
            model=model,
            voice=voice,
            instructions=instructions,
            response_format=normalized_format,
            speed=float(speed),
            language_code=language_code,
        )

    def synthesize(
        self,
        text: str,
        *,
        output_dir: str | Path,
        request_id: str,
        model: str = _DEFAULT_MODEL,
        voice: str = _DEFAULT_VOICE,
        instructions: str = _DEFAULT_INSTRUCTIONS,
        response_format: str = "mp3",
        speed: float = DEFAULT_TTS_SPEED,
        language_code: str = "ko-KR",
    ) -> EncodedAudioArtifact:
        speech = self._validate_inputs(
            text,
            model=model,
            voice=voice,
            instructions=instructions,
            response_format=response_format,
            speed=speed,
            request_id=request_id,
            language_code=language_code,
        )
        if not self.allow_network:
            raise OpenAITTSError(
                "OPENAI_TTS_NETWORK_DISABLED", "explicit network opt-in is required"
            )
        try:
            destination = validate_external_audio_output_dir(output_dir)
        except (OSError, RuntimeError, TypeError, ValueError):
            raise OpenAITTSError(
                "OPENAI_TTS_OUTPUT_INVALID",
                "output_dir must be external to the skill source",
            ) from None

        try:
            credentials = load_runtime_credentials(required=("openai",))
        except RuntimeConfigError:
            raise OpenAITTSError(
                "OPENAI_TTS_API_KEY_REQUIRED",
                "OpenAI runtime credential is unavailable",
            ) from None
        api_key = credentials.openai_api_key
        if type(api_key) is not str or not api_key.strip():
            raise OpenAITTSError(
                "OPENAI_TTS_API_KEY_REQUIRED",
                "OpenAI runtime credential is unavailable",
            )
        api_key = api_key.strip()

        request_payload = {
            "model": speech.model,
            "input": speech.text,
            "voice": speech.voice,
            "response_format": speech.response_format,
            "speed": speech.speed,
        }
        if speech.model not in {"tts-1", "tts-1-hd"}:
            request_payload["instructions"] = speech.instructions
        request_body = json.dumps(
            request_payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "audio/*",
        }
        transport = self._transport or _https_transport
        try:
            audio_bytes = transport(
                _SPEECH_URL,
                headers,
                request_body,
                self._timeout_seconds,
            )
        except HTTPError as error:
            error.close()
            raise OpenAITTSError(
                "OPENAI_TTS_HTTP_FAILURE", "OpenAI Speech API request failed"
            ) from None
        except (URLError, TimeoutError, OSError):
            raise OpenAITTSError(
                "OPENAI_TTS_HTTP_FAILURE", "OpenAI Speech API request failed"
            ) from None
        except Exception:
            raise OpenAITTSError(
                "OPENAI_TTS_HTTP_FAILURE", "OpenAI Speech API request failed"
            ) from None

        if type(audio_bytes) is not bytes or not audio_bytes:
            raise OpenAITTSError(
                "OPENAI_TTS_AUDIO_INVALID", "OpenAI Speech API returned empty audio"
            )
        try:
            return write_encoded_audio_artifact(
                audio_bytes,
                output_dir=destination,
                request_id=request_id,
                extension=speech.response_format,
                audio_encoding=speech.response_format.upper(),
                voice_name=speech.voice,
                language_code=speech.language_code,
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            raise OpenAITTSError(
                "OPENAI_TTS_OUTPUT_FAILED", "could not write the external audio artifact"
            ) from None


DEFAULT_OPENAI_TTS_MODEL = _DEFAULT_MODEL
DEFAULT_OPENAI_TTS_VOICE = _DEFAULT_VOICE
DEFAULT_OPENAI_TTS_INSTRUCTIONS = _DEFAULT_INSTRUCTIONS
