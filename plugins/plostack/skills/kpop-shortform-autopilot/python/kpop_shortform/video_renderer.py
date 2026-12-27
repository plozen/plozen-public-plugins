"""FFmpeg renderer and artifact readback for the Python shadow pipeline."""

from __future__ import annotations

from .settings import SETTINGS

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unicodedata
from typing import Any

from .bgm import BgmTrack
from .tts import AudioArtifact, validate_audio_artifact
from .visual_assets import AssetManifest


class VideoRenderError(RuntimeError):
    """Raised when rendering or video readback fails."""

    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class VideoArtifact:
    path: Path
    width: int
    height: int
    duration_seconds: float
    video_codec: str
    audio_codec: str
    sha256: str
    size_bytes: int
    subtitle_path: Path | None = None
    thumbnail_path: Path | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "width": self.width,
            "height": self.height,
            "durationSeconds": self.duration_seconds,
            "videoCodec": self.video_codec,
            "audioCodec": self.audio_codec,
            "sha256": self.sha256,
            "sizeBytes": self.size_bytes,
            "subtitlePath": str(self.subtitle_path) if self.subtitle_path else None,
            "thumbnailPath": str(self.thumbnail_path) if self.thumbnail_path else None,
        }


def _probe(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise VideoRenderError("FFPROBE_UNAVAILABLE", "ffprobe is not installed")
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
    except (OSError, subprocess.SubprocessError) as error:
        raise VideoRenderError("VIDEO_PROBE_FAILED", str(error)[:500]) from error
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise VideoRenderError("VIDEO_PROBE_FAILED", "ffprobe returned invalid JSON") from error


def _duration(stream: dict[str, Any], format_data: dict[str, Any]) -> float:
    value = stream.get("duration") or format_data.get("duration")
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def probe_video(path: str | Path) -> VideoArtifact:
    """Read video/audio streams and checksum one rendered file."""

    video_path = Path(path)
    if not video_path.is_file():
        raise VideoRenderError("VIDEO_MISSING", str(video_path))
    data = _probe(video_path)
    streams = data.get("streams") or []
    format_data = data.get("format") or {}
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if not video or not audio:
        raise VideoRenderError("VIDEO_STREAM_GATE", "video and audio streams are required")
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    duration = max(_duration(video, format_data), _duration(audio, format_data))
    if width <= 0 or height <= 0 or duration <= 0:
        raise VideoRenderError("VIDEO_METADATA_GATE", "invalid dimensions or duration")
    return VideoArtifact(
        path=video_path,
        width=width,
        height=height,
        duration_seconds=round(duration, 3),
        video_codec=str(video.get("codec_name") or ""),
        audio_codec=str(audio.get("codec_name") or ""),
        sha256=hashlib.sha256(video_path.read_bytes()).hexdigest(),
        size_bytes=video_path.stat().st_size,
    )


_SUBTITLE_DELAY_SECONDS = 0.0
_COVER_DURATION_SECONDS = 1.5
_ASS_MAX_CHARS = 80
_ASS_KOREAN_MAX_CHARS = 32
_TITLE_MAX_DISPLAY_WIDTH = 11.4
_BRAND_CTA_TEXT = SETTINGS.get("cta_ko", "")
_BRAND_CTA_TEXT_EN = SETTINGS.get("cta_en", "")


def brand_cta_text_for_language(language: str) -> str:
    """Return the configured brand CTA localized for the narration language."""

    normalized = str(language).strip().lower()
    if normalized == "ko":
        return _BRAND_CTA_TEXT
    if normalized == "en":
        return _BRAND_CTA_TEXT_EN
    raise ValueError("brand CTA language must be 'ko' or 'en'")


def _title_display_width(value: str) -> float:
    """Estimate a title line's width using full-width Korean and narrower Latin."""

    width = 0.0
    for character in value:
        if character == "\u2060":  # word joiner used to keep group names together
            continue
        if character.isspace():
            width += 0.34
        elif character in "·…,:!?|":
            width += 0.48
        elif unicodedata.east_asian_width(character) in {"W", "F"}:
            width += 1.0
        elif character.isalnum():
            width += 0.58
        else:
            width += 0.55
    return width


def _wrap_title_lines(title: str) -> list[str]:
    """Wrap only at word or editorial punctuation boundaries; never split syllables."""

    clean = " ".join(str(title).split())
    # Keep multi-token uppercase names (for example, A2O LITE) on one line.
    protected = re.sub(
        r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]*) ([A-Z][A-Z0-9]*)(?=[가-힣\s…·,:!?]|$)",
        lambda match: f"{match.group(1)}\u2060{match.group(2)}",
        clean,
    )
    segments = re.split(r"(?<=[·…,:!?])|(?<=\s)", protected)
    lines: list[str] = []
    current = ""
    for segment in segments:
        if not segment:
            continue
        candidate = current + segment
        if current and _title_display_width(candidate.rstrip()) > _TITLE_MAX_DISPLAY_WIDTH:
            lines.append(current.strip().replace("\u2060", " "))
            current = segment.lstrip()
        else:
            current = candidate
    if current.strip():
        lines.append(current.strip().replace("\u2060", " "))
    return lines or [clean]


def _video_encoder_args() -> list[str]:
    """Return an explicit video encoder policy without silent CPU fallback."""

    encoder = os.environ.get("KPOP_VIDEO_ENCODER", "libx264").strip().lower()
    if encoder == "libx264":
        return ["-c:v", "libx264", "-preset", "ultrafast"]
    if encoder == "h264_nvenc":
        preset = os.environ.get("KPOP_VIDEO_NVENC_PRESET", "p1").strip().lower()
        if preset not in {f"p{index}" for index in range(1, 8)}:
            raise VideoRenderError(
                "VIDEO_ENCODER_CONFIG_INVALID",
                "KPOP_VIDEO_NVENC_PRESET must be p1 through p7",
            )
        return [
            "-c:v",
            "h264_nvenc",
            "-preset",
            preset,
            "-rc",
            "vbr",
            "-cq",
            "23",
            "-b:v",
            "0",
        ]
    raise VideoRenderError(
        "VIDEO_ENCODER_UNSUPPORTED",
        "set KPOP_VIDEO_ENCODER to libx264 or h264_nvenc",
    )


def _ass_time(seconds: float) -> str:
    bounded = max(0.0, float(seconds))
    hours = int(bounded // 3600)
    minutes = int((bounded % 3600) // 60)
    whole_seconds = int(bounded % 60)
    centiseconds = int((bounded - int(bounded)) * 100)
    return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{centiseconds:02d}"


def _ass_escape(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("{", "\\{")
        .replace("}", "\\}")
        .replace("\r", "")
        .replace("\n", "\\N")
    )


def _split_subtitle_chunks(sentence: str, max_chars: int = _ASS_MAX_CHARS) -> list[str]:
    clean = " ".join(str(sentence).split())
    if len(clean) <= max_chars:
        return [clean]
    pieces = re.split(
        r"([,;]\s+|\s+(?:and|but|or|which|that|who|where|while|after|before|because|since|as|so)\s+)",
        clean,
        flags=re.IGNORECASE,
    )
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current + piece) > max_chars:
            chunks.append(current.strip())
            current = piece
        else:
            current += piece
    if current.strip():
        chunks.append(current.strip())

    result: list[str] = []
    for chunk in chunks or [clean]:
        if len(chunk) <= max_chars:
            result.append(chunk)
            continue
        words = chunk.split()
        line = ""
        for word in words:
            candidate = f"{line} {word}".strip()
            if line and len(candidate) > max_chars:
                result.append(line)
                line = word
            else:
                line = candidate
        if line:
            result.append(line)
    return result or [clean]


def generate_ass_subtitles(
    *,
    title_text: str | None,
    subtitle_text: str | None,
    total_duration: float,
    speech_duration: float,
    include_brand_cta: bool = True,
    brand_cta_text: str = _BRAND_CTA_TEXT,
) -> str:
    """Generate title and character-timed ASS captions in the script language."""

    ass = """[Script Info]
Title: K-pop News Shorts
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Thumbnail,DejaVu Sans,96,&H0033EFFF,&H000000FF,&H00000000,&H70000000,-1,0,0,0,100,100,2,0,4,16,0,5,80,80,0,1
Style: Subtitle,DejaVu Sans,64,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,3,1,2,40,40,520,1
Style: BrandCTA,DejaVu Sans,42,&H00FFFFFF,&H000000FF,&H00000000,&H88000000,-1,0,0,0,100,100,0,0,3,0,0,2,64,64,360,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    if title_text and str(title_text).strip():
        title = " ".join(str(title_text).split())
        lines = _wrap_title_lines(title)
        max_width = max(_title_display_width(line) for line in lines)
        font_size = min(
            96,
            int(930 / max(1.0, max_width)),
            int(380 / max(1, len(lines))),
        )
        font_size = max(28, font_size)
        title = "\n".join(lines)
        title_display_duration = min(_COVER_DURATION_SECONDS, total_duration)
        if subtitle_text and speech_duration > 0:
            title_phrase = "".join(
                character
                for character in unicodedata.normalize("NFKC", title).casefold()
                if character.isalnum()
            )
            narration_phrase = "".join(
                character
                for character in unicodedata.normalize(
                    "NFKC", str(subtitle_text)
                ).casefold()
                if character.isalnum()
            )
            if title_phrase and narration_phrase.startswith(title_phrase):
                estimated_readout = speech_duration * len(title_phrase) / len(narration_phrase)
                title_display_duration = min(
                    total_duration,
                    max(title_display_duration, min(3.0, estimated_readout + 0.2)),
                )
        ass += (
            f"Dialogue: 1,{_ass_time(0)},{_ass_time(title_display_duration)},"
            f"Thumbnail,,0,0,0,,{{\\fs{font_size}}}{_ass_escape(title)}\n"
        )

    if include_brand_cta and brand_cta_text.strip() and total_duration > 0:
        ass += (
            f"Dialogue: 2,{_ass_time(0)},{_ass_time(total_duration)},"
            f"BrandCTA,,0,0,0,,{_ass_escape(brand_cta_text)}\n"
        )

    if not subtitle_text or speech_duration <= 0:
        return ass

    sentences = re.findall(r"[^.!?]+[.!?]+|[^.!?]+$", str(subtitle_text))
    sentences = [sentence.strip() for sentence in sentences if sentence.strip()]
    if not sentences:
        return ass
    total_chars = sum(len(sentence) for sentence in sentences) or 1
    elapsed = _SUBTITLE_DELAY_SECONDS
    for sentence in sentences:
        sentence_duration = speech_duration * len(sentence) / total_chars
        start = elapsed
        end = min(_SUBTITLE_DELAY_SECONDS + speech_duration, elapsed + sentence_duration)
        max_chars = _ASS_KOREAN_MAX_CHARS if re.search(r"[가-힣]", sentence) else _ASS_MAX_CHARS
        chunks = _split_subtitle_chunks(sentence, max_chars=max_chars)
        chunk_chars = sum(len(chunk) for chunk in chunks) or 1
        chunk_elapsed = start
        for chunk in chunks:
            chunk_duration = (end - start) * len(chunk) / chunk_chars
            chunk_end = min(end, chunk_elapsed + chunk_duration)
            if chunk_end > chunk_elapsed:
                ass += (
                    f"Dialogue: 0,{_ass_time(chunk_elapsed)},{_ass_time(chunk_end)},"
                    f"Subtitle,,0,0,0,,{_ass_escape(chunk)}\n"
                )
            chunk_elapsed = chunk_end
        elapsed = end
    return ass


def _escape_ass_filter_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:")


def _burn_ass_subtitles(video_path: Path, ass_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VideoRenderError("FFMPEG_UNAVAILABLE", "ffmpeg is not installed")
    temporary = video_path.with_name(f"{video_path.stem}.without-subtitles{video_path.suffix}")
    video_path.replace(temporary)
    command = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-i",
        str(temporary),
        "-vf",
        f"ass={_escape_ass_filter_path(ass_path)}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        *_video_encoder_args(),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(video_path),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as error:
        if video_path.exists():
            video_path.unlink()
        temporary.replace(video_path)
        detail = getattr(error, "stderr", None) or str(error)
        raise VideoRenderError(
            "VIDEO_SUBTITLE_RENDER_FAILED", str(detail)[-2000:]
        ) from error
    temporary.unlink(missing_ok=True)


def _photo_canvas_filter(
    input_index: int,
    output_label: str,
    *,
    gpu_upload: bool = False,
    segment_seconds: float | None = None,
) -> str:
    """Keep each full source photo visible on a 9:16 canvas."""

    background = f"bg{input_index}"
    foreground = f"fg{input_index}"
    filled = f"fill{input_index}"
    contained = f"contain{input_index}"
    graph = (
        f"[{input_index}:v]split=2[{background}src][{foreground}src];"
        f"[{background}src]scale=1080:1920:force_original_aspect_ratio=increase,"
        f"crop=1080:1920,gblur=sigma=32,eq=brightness=-0.22:saturation=0.82[{filled}];"
        f"[{foreground}src]scale=1080:1920:force_original_aspect_ratio=decrease[{contained}];"
        f"[{filled}][{contained}]overlay=x=(W-w)/2:y=(H-h)/2,setsar=1,fps=30,"
        "format=yuv420p"
    )
    if segment_seconds is not None:
        graph += f",tpad=stop_mode=clone:stop_duration={segment_seconds:.3f}"
    if gpu_upload:
        graph += ",hwupload_cuda,scale_cuda=1080:1920,setsar=1"
    return graph + f"[{output_label}]"


def _render_title_thumbnail(
    ffmpeg: str,
    source_image: Path,
    destination: Path,
    title_text: str,
) -> None:
    """Render a clean vertical cover with the title and hero image, without captions or CTA."""

    with tempfile.TemporaryDirectory(prefix="kpop-title-cover-") as temporary_directory:
        ass_path = Path(temporary_directory) / "title-cover.ass"
        ass_path.write_text(
            generate_ass_subtitles(
                title_text=title_text,
                subtitle_text=None,
                total_duration=1.0,
                speech_duration=0.0,
                include_brand_cta=False,
            ),
            encoding="utf-8",
        )
        filter_graph = (
            f"{_photo_canvas_filter(0, 'coverbase')};"
            f"[coverbase]ass={_escape_ass_filter_path(ass_path)}[coverout]"
        )
        try:
            subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(source_image),
                    "-filter_complex",
                    filter_graph,
                    "-map",
                    "[coverout]",
                    "-frames:v",
                    "1",
                    "-update",
                    "1",
                    "-q:v",
                    "2",
                    str(destination),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as error:
            detail = getattr(error, "stderr", None) or str(error)
            raise VideoRenderError(
                "THUMBNAIL_EXPORT_FAILED", str(detail)[-1000:]
            ) from error


def _render_nvenc_segments(
    manifest: AssetManifest,
    audio: AudioArtifact,
    *,
    ffmpeg: str,
    destination: Path,
    segment_seconds: float,
    total_duration: float,
    has_subtitles: bool,
) -> None:
    """Render photo-preserving still segments and concatenate without re-encoding."""

    with tempfile.TemporaryDirectory(
        prefix="kpop-nvenc-segments-", dir=str(destination.parent)
    ) as temporary_directory:
        temporary = Path(temporary_directory)
        segment_paths: list[Path] = []
        for index, asset in enumerate(manifest.assets):
            segment = temporary / f"segment-{index:02d}.mp4"
            command = [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(asset.path),
                "-filter_complex",
                _photo_canvas_filter(
                    0,
                    "vout",
                    gpu_upload=True,
                    segment_seconds=segment_seconds,
                ),
                "-map",
                "[vout]",
                "-an",
                *_video_encoder_args(),
                "-r",
                "30",
                "-t",
                f"{segment_seconds:.3f}",
                str(segment),
            ]
            try:
                subprocess.run(
                    command,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
            except (OSError, subprocess.SubprocessError) as error:
                detail = getattr(error, "stderr", None) or str(error)
                raise VideoRenderError(
                    "VIDEO_GPU_SEGMENT_FAILED", str(detail)[-2000:]
                ) from error
            segment_paths.append(segment)

        concat_list = temporary / "segments.txt"
        concat_list.write_text(
            "".join(
                "file '" + str(path).replace("'", "'\\''") + "'\n"
                for path in segment_paths
            ),
            encoding="utf-8",
        )
        command = [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-i",
            str(audio.path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
        ]
        if has_subtitles:
            delay_ms = round(_SUBTITLE_DELAY_SECONDS * 1000)
            command.extend(["-af", f"adelay={delay_ms}|{delay_ms}"])
        command.extend(
            [
                "-shortest",
                "-t",
                f"{total_duration:.3f}",
                "-movflags",
                "+faststart",
                str(destination),
            ]
        )
        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except (OSError, subprocess.SubprocessError) as error:
            detail = getattr(error, "stderr", None) or str(error)
            raise VideoRenderError(
                "VIDEO_GPU_CONCAT_FAILED", str(detail)[-2000:]
            ) from error


def validate_video_artifact(artifact: VideoArtifact) -> bool:
    """Validate checksum and the production vertical H.264/AAC contract."""

    if not artifact.path.is_file():
        return False
    if hashlib.sha256(artifact.path.read_bytes()).hexdigest() != artifact.sha256:
        return False
    return (
        artifact.width == 1080
        and artifact.height == 1920
        and artifact.video_codec == "h264"
        and artifact.audio_codec == "aac"
        and artifact.duration_seconds > 0
        and artifact.size_bytes > 0
    )


def mix_background_music(video_path: Path, bgm: BgmTrack, *, duration_seconds: float) -> None:
    """Mix a quiet, looped music bed while copying the existing video stream."""

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VideoRenderError("FFMPEG_UNAVAILABLE", "ffmpeg is not installed")
    if not bgm.path.is_file() or hashlib.sha256(bgm.path.read_bytes()).hexdigest() != bgm.sha256:
        raise VideoRenderError("BGM_FILE_CHANGED", "selected background music is missing or changed")
    fade_in = min(1.0, duration_seconds / 4)
    fade_out = min(2.0, duration_seconds / 4)
    filters = (
        f"[1:a]volume={bgm.volume_db:.3f}dB,atrim=duration={duration_seconds:.3f},"
        "asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d={fade_in:.3f},"
        f"afade=t=out:st={duration_seconds - fade_out:.3f}:d={fade_out:.3f}[music];"
        "[0:a][music]amix=inputs=2:duration=first:normalize=0,"
        "alimiter=limit=0.95:level=0:latency=1[mixed]"
    )
    temporary = video_path.with_name(f"{video_path.stem}.mixing{video_path.suffix}")
    try:
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(video_path),
             "-stream_loop", "-1", "-i", str(bgm.path),
             "-filter_complex", filters, "-map", "0:v:0", "-map", "[mixed]",
             "-c:v", "copy", "-c:a", "aac", "-t", f"{duration_seconds:.3f}",
             "-movflags", "+faststart", str(temporary)],
            check=True, capture_output=True, text=True,
            timeout=max(120, int(duration_seconds * 5)),
        )
        temporary.replace(video_path)
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", None) or str(error)
        raise VideoRenderError("BGM_MIX_FAILED", str(detail)[-2000:]) from error
    finally:
        temporary.unlink(missing_ok=True)


def render_video(
    manifest: AssetManifest,
    audio: AudioArtifact,
    *,
    output_path: str | Path,
    title_text: str | None = None,
    subtitle_text: str | None = None,
    bgm: BgmTrack | None = None,
    brand_cta_text: str = _BRAND_CTA_TEXT,
) -> VideoArtifact:
    """Render ordered stills with optional burned ASS captions."""

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VideoRenderError("FFMPEG_UNAVAILABLE", "ffmpeg is not installed")
    if not manifest.assets:
        raise VideoRenderError("IMAGE_COUNT_GATE", "asset manifest is empty")
    if not validate_audio_artifact(audio):
        raise VideoRenderError("AUDIO_GATE", "audio artifact failed validation")

    destination = Path(output_path).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    has_subtitles = bool((title_text or "").strip() or (subtitle_text or "").strip())
    has_overlays = has_subtitles or bool(brand_cta_text.strip())
    subtitle_delay = _SUBTITLE_DELAY_SECONDS if has_subtitles else 0.0
    total_duration = audio.duration_seconds + subtitle_delay
    segment_seconds = max(1.0, total_duration / len(manifest.assets))
    command: list[str] = [ffmpeg, "-y", "-loglevel", "error"]
    for asset in manifest.assets:
        command.extend(
            [
                "-loop",
                "1",
                "-t",
                f"{segment_seconds:.3f}",
                "-i",
                str(asset.path),
            ]
        )
    audio_index = len(manifest.assets)
    command.extend(["-i", str(audio.path)])

    filters: list[str] = []
    labels: list[str] = []
    for index in range(len(manifest.assets)):
        label = f"v{index}"
        labels.append(label)
        filters.append(
            _photo_canvas_filter(index, label)
        )
    joined = "".join(f"[{label}]" for label in labels)
    filters.append(f"{joined}concat=n={len(labels)}:v=1:a=0[vout]")
    command.extend(
        [
            "-filter_complex",
            ";".join(filters)
            + (
                f";[{audio_index}:a]adelay={round(subtitle_delay * 1000)}|"
                f"{round(subtitle_delay * 1000)}[aout]"
                if has_subtitles
                else ""
            ),
            "-map",
            "[vout]",
            "-map",
            "[aout]" if has_subtitles else f"{audio_index}:a:0",
            *_video_encoder_args(),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            "-t",
            f"{total_duration:.3f}",
            "-movflags",
            "+faststart",
            str(destination),
        ]
    )

    if os.environ.get("KPOP_VIDEO_ENCODER", "libx264").strip().lower() == "h264_nvenc":
        _render_nvenc_segments(
            manifest,
            audio,
            ffmpeg=ffmpeg,
            destination=destination,
            segment_seconds=segment_seconds,
            total_duration=total_duration,
            has_subtitles=has_subtitles,
        )
    else:
        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                timeout=max(120, int(audio.duration_seconds * 10)),
            )
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or error.stdout or "ffmpeg failed")[-2000:]
            raise VideoRenderError("VIDEO_RENDER_FAILED", detail) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise VideoRenderError("VIDEO_RENDER_FAILED", str(error)[:500]) from error

    if bgm is not None:
        mix_background_music(destination, bgm, duration_seconds=total_duration)
    artifact = probe_video(destination)
    subtitle_path: Path | None = None
    if has_overlays:
        subtitle_path = destination.with_suffix(".ass")
        subtitle_path.write_text(
            generate_ass_subtitles(
                title_text=title_text,
                subtitle_text=subtitle_text,
                total_duration=total_duration,
                speech_duration=audio.duration_seconds,
                brand_cta_text=brand_cta_text,
            ),
            encoding="utf-8",
        )
        _burn_ass_subtitles(destination, subtitle_path)
        artifact = probe_video(destination)
    if not validate_video_artifact(artifact):
        raise VideoRenderError(
            "VIDEO_CONTRACT_GATE",
            "rendered artifact does not satisfy 1080x1920 H.264/AAC contract",
        )
    thumbnail_path: Path | None = None
    if title_text and str(title_text).strip():
        thumbnail_path = destination.with_suffix(".thumbnail.jpg")
        _render_title_thumbnail(
            ffmpeg,
            manifest.assets[0].path,
            thumbnail_path,
            str(title_text),
        )
    return VideoArtifact(
        path=artifact.path,
        width=artifact.width,
        height=artifact.height,
        duration_seconds=artifact.duration_seconds,
        video_codec=artifact.video_codec,
        audio_codec=artifact.audio_codec,
        sha256=artifact.sha256,
        size_bytes=artifact.size_bytes,
        subtitle_path=subtitle_path,
        thumbnail_path=thumbnail_path,
    )
