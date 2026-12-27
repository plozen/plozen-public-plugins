"""TTS adapter boundary with a deterministic local fake implementation."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import wave


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DEFAULT_TTS_SPEED = 1.1


@dataclass(frozen=True)
class AudioArtifact:
    path: Path
    format: str
    duration_seconds: float
    sample_rate: int
    channels: int
    sha256: str
    size_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "format": self.format,
            "durationSeconds": self.duration_seconds,
            "sampleRate": self.sample_rate,
            "channels": self.channels,
            "sha256": self.sha256,
            "sizeBytes": self.size_bytes,
        }


@dataclass(frozen=True)
class EncodedAudioArtifact:
    """Provider-produced audio metadata without assuming a WAV container."""

    path: Path
    format: str
    audio_encoding: str
    voice_name: str
    language_code: str
    sha256: str
    size_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "format": self.format,
            "audioEncoding": self.audio_encoding,
            "voiceName": self.voice_name,
            "languageCode": self.language_code,
            "sha256": self.sha256,
            "sizeBytes": self.size_bytes,
        }


def validate_external_audio_output_dir(output_dir: str | Path) -> Path:
    """Resolve an output directory and reject any path inside the skill source."""

    destination = Path(output_dir).expanduser().resolve()
    source_root = Path(__file__).resolve().parents[2]
    try:
        destination.relative_to(source_root)
    except ValueError:
        return destination
    raise ValueError("audio output directory must be outside the skill source tree")


def _read_wav_artifact(path: Path) -> AudioArtifact:
    """Read a WAV file into the renderer's normalized audio contract."""

    if not path.is_file():
        raise ValueError(f"audio artifact is missing: {path}")
    try:
        with wave.open(str(path), "rb") as audio:
            frames = audio.getnframes()
            sample_rate = audio.getframerate()
            channels = audio.getnchannels()
            if frames <= 0 or sample_rate <= 0 or channels <= 0:
                raise ValueError("audio artifact has no playable frames")
            duration = frames / sample_rate
    except (OSError, wave.Error) as error:
        raise ValueError("audio artifact is not a valid WAV file") from error
    return AudioArtifact(
        path=path,
        format="wav",
        duration_seconds=round(duration, 3),
        sample_rate=sample_rate,
        channels=channels,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        size_bytes=path.stat().st_size,
    )


def _read_probe_audio_artifact(path: Path) -> AudioArtifact:
    """Read a compressed audio artifact through ffprobe."""

    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise ValueError("audio artifact requires ffprobe")
    try:
        completed = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        payload = json.loads(completed.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        raise ValueError("audio artifact probe failed") from error

    streams = payload.get("streams") or []
    format_data = payload.get("format") or {}
    stream = next(
        (item for item in streams if item.get("codec_type") == "audio"), None
    )
    if not isinstance(stream, dict):
        raise ValueError("audio artifact has no audio stream")
    try:
        duration = float(stream.get("duration") or format_data.get("duration"))
        sample_rate = int(stream.get("sample_rate") or 0)
        channels = int(stream.get("channels") or 0)
    except (TypeError, ValueError) as error:
        raise ValueError("audio artifact metadata is invalid") from error
    if duration <= 0 or sample_rate <= 0 or channels <= 0:
        raise ValueError("audio artifact metadata is invalid")
    return AudioArtifact(
        path=path,
        format=path.suffix.lower().lstrip("."),
        duration_seconds=round(duration, 3),
        sample_rate=sample_rate,
        channels=channels,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        size_bytes=path.stat().st_size,
    )


def materialize_encoded_audio_artifact(artifact: EncodedAudioArtifact) -> AudioArtifact:
    """Validate and materialize provider audio for the FFmpeg renderer."""

    if not artifact.path.is_file():
        raise ValueError("AUDIO_ARTIFACT_MISSING: encoded audio file is missing")
    if artifact.size_bytes != artifact.path.stat().st_size:
        raise ValueError("AUDIO_ARTIFACT_INTEGRITY: encoded audio size changed")
    if hashlib.sha256(artifact.path.read_bytes()).hexdigest() != artifact.sha256:
        raise ValueError("AUDIO_ARTIFACT_INTEGRITY: encoded audio checksum changed")
    if artifact.format == "wav" and artifact.audio_encoding == "LINEAR16":
        return _read_wav_artifact(artifact.path)
    if artifact.format == "mp3" and artifact.audio_encoding == "MP3":
        return _read_probe_audio_artifact(artifact.path)
    raise ValueError(
        "AUDIO_ENCODING_UNSUPPORTED: supported provider audio is WAV/LINEAR16 or MP3/MP3"
    )


def write_encoded_audio_artifact(
    audio_bytes: bytes,
    *,
    output_dir: str | Path,
    request_id: str,
    extension: str,
    audio_encoding: str,
    voice_name: str,
    language_code: str,
) -> EncodedAudioArtifact:
    """Atomically persist encoded audio outside the source tree with safe metadata."""

    if type(audio_bytes) is not bytes or not audio_bytes:
        raise ValueError("audio bytes are required")
    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise ValueError("invalid request_id for audio artifact")
    if not re.fullmatch(r"[a-z0-9]{1,8}", extension):
        raise ValueError("invalid audio file extension")

    destination = validate_external_audio_output_dir(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    destination = validate_external_audio_output_dir(destination)
    path = destination / f"{request_id}.{extension}"

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{request_id}.", suffix=".tmp", dir=destination
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(audio_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()

    return EncodedAudioArtifact(
        path=path,
        format=extension,
        audio_encoding=audio_encoding,
        voice_name=voice_name,
        language_code=language_code,
        sha256=hashlib.sha256(audio_bytes).hexdigest(),
        size_bytes=path.stat().st_size,
    )


class FakeTTSAdapter:
    """Create silent WAV files for deterministic non-provider tests."""

    sample_rate = 22050
    channels = 1
    sample_width = 2

    def synthesize(
        self,
        text: str,
        *,
        output_dir: str | Path,
        request_id: str,
    ) -> AudioArtifact:
        clean_text = str(text).strip()
        if not clean_text:
            raise ValueError("TTS text is required")
        if not _REQUEST_ID_RE.fullmatch(request_id):
            raise ValueError("invalid request_id for audio artifact")

        duration = max(1.0, min(60.0, len(clean_text) / 14.0))
        frame_count = max(1, round(self.sample_rate * duration))
        destination = validate_external_audio_output_dir(output_dir)
        destination.mkdir(parents=True, exist_ok=True)
        path = destination / f"{request_id}.fake.wav"

        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(self.channels)
            audio.setsampwidth(self.sample_width)
            audio.setframerate(self.sample_rate)
            audio.writeframes(b"\x00\x00" * frame_count)

        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return AudioArtifact(
            path=path,
            format="wav",
            duration_seconds=round(frame_count / self.sample_rate, 3),
            sample_rate=self.sample_rate,
            channels=self.channels,
            sha256=digest,
            size_bytes=path.stat().st_size,
        )


def validate_audio_artifact(artifact: AudioArtifact) -> bool:
    """Verify file existence, checksum, structure, and non-zero duration."""

    if artifact.format not in {"wav", "mp3"} or not artifact.path.is_file():
        return False
    if hashlib.sha256(artifact.path.read_bytes()).hexdigest() != artifact.sha256:
        return False
    if artifact.format == "mp3":
        try:
            probed = _read_probe_audio_artifact(artifact.path)
        except ValueError:
            return False
        return (
            probed.duration_seconds > 0
            and probed.sample_rate == artifact.sample_rate
            and probed.channels == artifact.channels
            and probed.size_bytes == artifact.size_bytes
        )
    try:
        with wave.open(str(artifact.path), "rb") as audio:
            frames = audio.getnframes()
            if frames <= 0:
                return False
            if audio.getnchannels() != artifact.channels:
                return False
            if audio.getframerate() != artifact.sample_rate:
                return False
            actual_duration = frames / audio.getframerate()
    except (OSError, wave.Error):
        return False
    return abs(actual_duration - artifact.duration_seconds) < 0.01
