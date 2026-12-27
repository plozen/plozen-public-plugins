"""End-to-end Python K-pop Shorts pipeline with explicit publish gates."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .asset_downloader import materialize_asset_candidates
from .bgm import DEFAULT_BGM_VOLUME_DB, select_bgm
from .contracts import CanonicalRequest, normalize_request
from .google_tts import GoogleCloudTTSAdapter
from .metadata import (
    DEFAULT_ENGLISH_FIRST_COMMENT,
    DEFAULT_KOREAN_FIRST_COMMENT,
    YoutubeMetadata,
    build_youtube_metadata,
)
from .openai_tts import (
    DEFAULT_OPENAI_TTS_INSTRUCTIONS,
    DEFAULT_OPENAI_TTS_MODEL,
    DEFAULT_OPENAI_TTS_VOICE,
    OpenAITTSAdapter,
)
from .publishers.youtube import YouTubePublishReceipt, YouTubeUploadRequest
from .publishers.tiktok import (
    PlaywrightTikTokPublisher,
    TikTokPublishReceipt,
    TikTokUploadRequest,
)
from .receipts import default_output_root, default_receipt_dir
from .research import ArticleEvidence, evaluate_article_file, evaluate_article_url
from .runtime_config import load_runtime_credentials
from .script_generation import (
    ScriptDraft,
    build_script_draft,
    validate_script_language,
    validate_title_readout,
)
from .script_providers import (
    AgentSuppliedScriptProvider,
    GeminiScriptProvider,
    MANUAL_AGENT_EXECUTION_MODE,
    UNATTENDED_EXECUTION_MODE,
)
from .tts import (
    AudioArtifact,
    DEFAULT_TTS_SPEED,
    FakeTTSAdapter,
    materialize_encoded_audio_artifact,
    validate_external_audio_output_dir,
)
from .video_renderer import (
    VideoArtifact,
    brand_cta_text_for_language,
    render_video,
)
from .visual_assets import AssetGateBlocked, AssetManifest, build_asset_manifest
from .youtube_oauth import build_kpop_youtube_publisher


DEFAULT_TTS_MODE = "openai"


class FullPipelineError(ValueError):
    """A sanitized, actionable failure from an end-to-end stage."""

    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _first_present(payload: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def _external_path(path: str | Path, *, label: str) -> Path:
    destination = Path(path).expanduser().resolve()
    source_root = Path(__file__).resolve().parents[2]
    try:
        destination.relative_to(source_root)
    except ValueError:
        return destination
    raise FullPipelineError(
        "OUTPUT_SOURCE_TREE_BLOCKED", f"{label} must be outside the skill source tree"
    )


def _evidence(
    request: CanonicalRequest,
    *,
    article_fixture: str | Path | None,
    allow_source_network: bool,
    auto_topic: bool | None,
) -> ArticleEvidence:
    require_auto_topic = request.topic_mode == "auto" if auto_topic is None else auto_topic
    if article_fixture is not None:
        if not request.article_url:
            raise FullPipelineError(
                "ARTICLE_URL_REQUIRED", "articleUrl is required with an article fixture"
            )
        return evaluate_article_file(
            article_fixture,
            article_url=request.article_url,
            topic=request.topic,
            auto_topic=require_auto_topic,
        )
    if not request.article_url:
        raise FullPipelineError(
            "ARTICLE_SOURCE_REQUIRED", "full pipeline requires articleUrl or articleFixture"
        )
    if not allow_source_network:
        raise FullPipelineError(
            "SOURCE_NETWORK_DISABLED",
            "live article fetching requires explicit source network opt-in",
        )
    return evaluate_article_url(
        request.article_url,
        topic=request.topic,
        auto_topic=require_auto_topic,
    )


def _script(
    evidence: ArticleEvidence,
    *,
    provider_name: str,
    agent_script_file: str | Path | None,
    execution_mode: str,
    gemini_model: str | None,
    allow_gemini_network: bool,
    language: str,
    editorial_title: str | None = None,
) -> tuple[ScriptDraft, str, str | None]:
    if provider_name == "deterministic":
        return build_script_draft(evidence, language=language), provider_name, None
    if provider_name == "agent-supplied":
        if agent_script_file is None:
            raise FullPipelineError(
                "AGENT_SCRIPT_REQUIRED", "agent-supplied provider requires a JSON script file"
            )
        return (
            AgentSuppliedScriptProvider(Path(agent_script_file)).generate(
                evidence, language=language
            ),
            provider_name,
            None,
        )
    if provider_name != "gemini":
        raise FullPipelineError("SCRIPT_PROVIDER_INVALID", "unsupported script provider")
    if execution_mode != UNATTENDED_EXECUTION_MODE:
        raise FullPipelineError(
            "GEMINI_EXECUTION_MODE_FORBIDDEN",
            "Gemini script generation is available only in unattended mode",
        )
    if not gemini_model:
        raise FullPipelineError("GEMINI_MODEL_REQUIRED", "an explicit Gemini model is required")
    if not allow_gemini_network:
        raise FullPipelineError(
            "GEMINI_NETWORK_OPT_IN_REQUIRED",
            "Gemini requires explicit network opt-in",
        )
    credentials = load_runtime_credentials(required=("gemini",))
    draft = GeminiScriptProvider(
        execution_mode=execution_mode,
        api_key=credentials.gemini_api_key,
        model=gemini_model,
        network_enabled=True,
        editorial_title=editorial_title,
    ).generate(evidence, language=language)
    return draft, provider_name, gemini_model


def _synthesize(
    draft: ScriptDraft,
    request: CanonicalRequest,
    *,
    tts_mode: str,
    audio_output_dir: str | Path | None,
    google_tts_voice_name: str | None,
    google_tts_language_code: str | None,
    google_tts_audio_encoding: str,
    google_tts_speed: float,
    allow_google_tts_network: bool,
    openai_tts_model: str,
    openai_tts_voice: str,
    openai_tts_instructions: str,
    openai_tts_speed: float,
    allow_openai_tts_network: bool,
) -> tuple[AudioArtifact, dict[str, object]]:
    if audio_output_dir is None:
        raise FullPipelineError("AUDIO_OUTPUT_REQUIRED", "audio output directory is required")
    try:
        destination = validate_external_audio_output_dir(audio_output_dir)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise FullPipelineError(
            "AUDIO_OUTPUT_INVALID", "audio output directory must be external"
        ) from error
    if tts_mode == "fake":
        audio = FakeTTSAdapter().synthesize(
            draft.narration,
            output_dir=destination,
            request_id=request.request_id,
        )
        return audio, {"provider": "fake", **audio.to_dict()}
    if tts_mode == "openai":
        if not allow_openai_tts_network:
            raise FullPipelineError(
                "OPENAI_TTS_NETWORK_OPT_IN_REQUIRED",
                "OpenAI TTS requires explicit network opt-in",
            )
        try:
            encoded = OpenAITTSAdapter(allow_network=True).synthesize(
                draft.narration,
                model=openai_tts_model,
                voice=openai_tts_voice,
                instructions=openai_tts_instructions or DEFAULT_OPENAI_TTS_INSTRUCTIONS,
                response_format="mp3",
                speed=openai_tts_speed,
                language_code="ko-KR" if request.script_language == "ko" else "en-US",
                output_dir=destination,
                request_id=request.request_id,
            )
            audio = materialize_encoded_audio_artifact(encoded)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            raise FullPipelineError("OPENAI_TTS_FAILED", str(error)) from error
        return audio, {
            "provider": "openai",
            **audio.to_dict(),
            "audioEncoding": encoded.audio_encoding,
            "voiceName": encoded.voice_name,
            "languageCode": encoded.language_code,
            "model": openai_tts_model,
            "speed": openai_tts_speed,
            "instructionsApplied": openai_tts_model not in {"tts-1", "tts-1-hd"},
        }
    if tts_mode != "google":
        raise FullPipelineError("TTS_PROVIDER_INVALID", "tts must be fake, google, or openai")
    if not allow_google_tts_network:
        raise FullPipelineError(
            "GOOGLE_TTS_NETWORK_OPT_IN_REQUIRED",
            "Google TTS requires explicit network opt-in",
        )
    if not google_tts_voice_name or not google_tts_language_code:
        raise FullPipelineError(
            "GOOGLE_TTS_VOICE_REQUIRED",
            "Google TTS voice and language must be explicit",
        )
    if google_tts_audio_encoding.upper() != "LINEAR16":
        raise FullPipelineError(
            "AUDIO_ENCODING_UNSUPPORTED",
            "the FFmpeg stage currently requires Google TTS LINEAR16/WAV",
        )
    encoded = GoogleCloudTTSAdapter(allow_network=True).synthesize(
        draft.narration,
        voice_name=google_tts_voice_name,
        language_code=google_tts_language_code,
        audio_encoding=google_tts_audio_encoding,
        speed=google_tts_speed,
        output_dir=destination,
        request_id=request.request_id,
    )
    audio = materialize_encoded_audio_artifact(encoded)
    return audio, {
        "provider": "google-cloud-tts",
        **audio.to_dict(),
        "audioEncoding": encoded.audio_encoding,
        "voiceName": encoded.voice_name,
        "languageCode": encoded.language_code,
        "speed": google_tts_speed,
    }


def _candidate_list(
    candidates: Iterable[Mapping[str, object]] | Mapping[str, object],
) -> tuple[str | None, list[Mapping[str, object]]]:
    if isinstance(candidates, Mapping):
        subject = str(candidates.get("subject") or "").strip() or None
        raw = candidates.get("assets")
    else:
        subject = None
        raw = candidates
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes, Mapping)):
        raise FullPipelineError(
            "IMAGE_MANIFEST_SCHEMA", "asset manifest must contain an assets array"
        )
    values = list(raw)
    if any(not isinstance(value, Mapping) for value in values):
        raise FullPipelineError("IMAGE_MANIFEST_SCHEMA", "every asset candidate must be an object")
    return subject, values


def _assets(
    request: CanonicalRequest,
    *,
    candidates: Iterable[Mapping[str, object]] | Mapping[str, object] | None,
    output_dir: str | Path | None,
    allow_network: bool,
) -> AssetManifest:
    if candidates is None:
        raise FullPipelineError(
            "IMAGE_MANIFEST_REQUIRED",
            "full pipeline requires an explicit eight-image provenance manifest",
        )
    manifest_subject, values = _candidate_list(candidates)
    subject = request.image_subject or manifest_subject
    if not subject:
        raise FullPipelineError(
            "IMAGE_SUBJECT_REQUIRED", "imageSubject or manifest subject is required"
        )
    try:
        materialized = materialize_asset_candidates(
            values,
            output_dir=output_dir,
            allow_network=allow_network,
        )
        return build_asset_manifest(materialized, requested_subject=subject)
    except FullPipelineError:
        raise
    except (AssetGateBlocked, OSError, TypeError, ValueError) as error:
        raise FullPipelineError("IMAGE_GATE_BLOCKED", str(error)) from error


def _publish(
    request: CanonicalRequest,
    evidence: ArticleEvidence,
    script: ScriptDraft,
    metadata: YoutubeMetadata,
    video: VideoArtifact,
    *,
    publisher: Any | None,
    tiktok_publisher: Any | None,
    allow_youtube_network: bool,
    youtube_state_directory: str | Path | None,
    tiktok_cdp_url: str | None,
    tiktok_browser_timeout: int,
    tiktok_state_directory: str | Path | None,
    contains_synthetic_media: bool = False,
) -> dict[str, Any]:
    published: dict[str, Any] = {}
    if "youtube" in request.publish_targets:
        if publisher is None:
            if not allow_youtube_network:
                raise FullPipelineError(
                    "YOUTUBE_NETWORK_OPT_IN_REQUIRED",
                    "YouTube publishing requires explicit network opt-in",
                )
            state_directory = (
                _external_path(youtube_state_directory, label="YouTube state directory")
                if youtube_state_directory is not None
                else None
            )
            publisher = build_kpop_youtube_publisher(
                state_directory=state_directory,
                allow_network=True,
            )
        title = (request.youtube_title or script.hook or evidence.title)[:100].strip()
        tags = tuple(tag.lstrip("#") for tag in metadata.hashtags if tag.lstrip("#"))
        youtube_request = YouTubeUploadRequest(
            request_id=request.request_id,
            video_path=video.path,
            title=title,
            description=metadata.description,
            tags=tags,
            privacy_status=request.youtube_privacy_status,
            first_comment=metadata.first_comment,
            idempotency_key=request.idempotency_key,
            contains_synthetic_media=contains_synthetic_media,
        )
        youtube_receipt = publisher.publish(youtube_request)
        published["youtube"] = (
            youtube_receipt.to_dict()
            if hasattr(youtube_receipt, "to_dict")
            else dict(youtube_receipt)
        )

    if "tiktok" in request.publish_targets:
        if not request.tiktok_caption:
            raise FullPipelineError(
                "TIKTOK_CAPTION_REQUIRED",
                "TikTok publishing requires an explicit platform caption",
            )
        if not request.tiktok_privacy_status:
            raise FullPipelineError(
                "TIKTOK_PRIVACY_REQUIRED",
                "TikTok publishing requires an explicit privacy choice; no default is selected",
            )
        if evidence.article_url not in request.tiktok_caption:
            raise FullPipelineError(
                "TIKTOK_SOURCE_LINK_REQUIRED",
                "TikTok caption must include the validated article URL",
            )
        if tiktok_publisher is None:
            state_directory = (
                _external_path(tiktok_state_directory, label="TikTok state directory")
                if tiktok_state_directory is not None
                else None
            )
            tiktok_publisher = PlaywrightTikTokPublisher(
                cdp_url=tiktok_cdp_url,
                timeout_seconds=tiktok_browser_timeout,
                state_directory=state_directory,
            )
        tiktok_request = TikTokUploadRequest(
            request_id=request.request_id,
            video_path=video.path,
            caption=request.tiktok_caption,
            hashtags=metadata.hashtags,
            privacy_status=request.tiktok_privacy_status,
            idempotency_key=request.idempotency_key,
        )
        tiktok_receipt = tiktok_publisher.publish(tiktok_request)
        published["tiktok"] = (
            tiktok_receipt.to_dict()
            if hasattr(tiktok_receipt, "to_dict")
            else dict(tiktok_receipt)
        )

    if len(published) == 1:
        return next(iter(published.values()))
    return published


def run_full_pipeline(
    payload: Mapping[str, Any],
    *,
    article_fixture: str | Path | None = None,
    allow_source_network: bool = False,
    auto_topic: bool | None = None,
    script_provider: str = "deterministic",
    agent_script_file: str | Path | None = None,
    execution_mode: str = MANUAL_AGENT_EXECUTION_MODE,
    gemini_model: str | None = None,
    allow_gemini_network: bool = False,
    tts_mode: str = DEFAULT_TTS_MODE,
    audio_output_dir: str | Path | None = None,
    bgm_enabled: bool = True,
    bgm_directory: str | Path | None = None,
    bgm_file: str | Path | None = None,
    bgm_volume_db: float = DEFAULT_BGM_VOLUME_DB,
    google_tts_voice_name: str | None = None,
    google_tts_language_code: str | None = None,
    google_tts_audio_encoding: str = "LINEAR16",
    google_tts_speed: float = DEFAULT_TTS_SPEED,
    allow_google_tts_network: bool = False,
    openai_tts_model: str = DEFAULT_OPENAI_TTS_MODEL,
    openai_tts_voice: str = DEFAULT_OPENAI_TTS_VOICE,
    openai_tts_instructions: str = DEFAULT_OPENAI_TTS_INSTRUCTIONS,
    openai_tts_speed: float = DEFAULT_TTS_SPEED,
    allow_openai_tts_network: bool = True,
    asset_candidates: Iterable[Mapping[str, object]] | Mapping[str, object] | None = None,
    asset_output_dir: str | Path | None = None,
    allow_image_network: bool = False,
    video_output_path: str | Path | None = None,
    publish: bool = False,
    publisher: Any | None = None,
    tiktok_publisher: Any | None = None,
    allow_youtube_network: bool = False,
    youtube_state_directory: str | Path | None = None,
    tiktok_cdp_url: str | None = None,
    tiktok_browser_timeout: int = 300,
    tiktok_state_directory: str | Path | None = None,
) -> dict[str, Any]:
    """Run all local stages and publish only when the caller explicitly asks."""

    request = normalize_request(payload)
    if video_output_path is None:
        raise FullPipelineError("VIDEO_OUTPUT_REQUIRED", "video output path is required")
    if set(request.publish_targets) == {"youtube", "tiktok"}:
        raise FullPipelineError(
            "SEPARATE_LANGUAGE_RUNS_REQUIRED",
            "YouTube and TikTok localized versions must be rendered in separate single-target runs",
        )
    if (
        request.publish_targets == ("tiktok",)
        and request.script_language == "en"
        and not request.tiktok_title
    ):
        raise FullPipelineError(
            "TIKTOK_TITLE_REQUIRED",
            "English TikTok renders require tiktokTitle",
        )
    display_title = (
        request.tiktok_title
        if request.publish_targets == ("tiktok",) and request.tiktok_title
        else request.youtube_title
    )
    evidence = _evidence(
        request,
        article_fixture=article_fixture,
        allow_source_network=allow_source_network,
        auto_topic=auto_topic,
    )
    draft, provider_name, provider_model = _script(
        evidence,
        provider_name=script_provider,
        agent_script_file=agent_script_file,
        execution_mode=execution_mode,
        gemini_model=gemini_model,
        allow_gemini_network=allow_gemini_network,
        language=request.script_language,
        editorial_title=display_title,
    )
    try:
        validate_script_language(draft, request.script_language)
    except ValueError as error:
        raise FullPipelineError("SCRIPT_LANGUAGE_GATE", str(error)) from error
    if display_title and provider_name != "deterministic":
        try:
            validate_title_readout(draft, display_title)
        except ValueError as error:
            raise FullPipelineError("SCRIPT_TITLE_GATE", str(error)) from error
    default_first_comment = (
        DEFAULT_KOREAN_FIRST_COMMENT
        if request.script_language == "ko"
        else DEFAULT_ENGLISH_FIRST_COMMENT
    )
    metadata = build_youtube_metadata(
        article_body=request.youtube_description or draft.narration,
        article_url=evidence.article_url,
        hashtags=_first_present(payload, "hashtags", "youtubeHashtags") or (),
        first_comment=(
            _first_present(payload, "firstComment", "youtubeFirstComment")
            or default_first_comment
        ),
        language=request.script_language,
    )
    destination = _external_path(video_output_path, label="video output")
    bgm = select_bgm(
        directory=bgm_directory,
        file_path=bgm_file,
        selection_path=destination.with_suffix(".bgm.json"),
        volume_db=bgm_volume_db,
    ) if bgm_enabled else None
    audio, audio_payload = _synthesize(
        draft,
        request,
        tts_mode=tts_mode,
        audio_output_dir=audio_output_dir,
        google_tts_voice_name=google_tts_voice_name,
        google_tts_language_code=google_tts_language_code,
        google_tts_audio_encoding=google_tts_audio_encoding,
        google_tts_speed=google_tts_speed,
        allow_google_tts_network=allow_google_tts_network,
        openai_tts_model=openai_tts_model,
        openai_tts_voice=openai_tts_voice,
        openai_tts_instructions=openai_tts_instructions,
        openai_tts_speed=openai_tts_speed,
        allow_openai_tts_network=allow_openai_tts_network,
    )
    manifest = _assets(
        request,
        candidates=asset_candidates,
        output_dir=asset_output_dir,
        allow_network=allow_image_network,
    )
    video = render_video(
        manifest,
        audio,
        output_path=destination,
        title_text=(
            display_title
            or (draft.on_screen_copy[0] if draft.on_screen_copy else draft.hook)
        ),
        subtitle_text=draft.narration,
        bgm=bgm,
        brand_cta_text=brand_cta_text_for_language(request.script_language),
    )

    result: dict[str, Any] = {
        "status": "INTEGRATION_READY",
        "executionMode": "integration",
        "pipeline": "python-full",
        "published": False,
        "publishGate": "BLOCKED_INTEGRATION_NO_UPLOAD",
        "request": {
            "requestId": request.request_id,
            "idempotencyKey": request.idempotency_key,
            "publishTargets": list(request.publish_targets),
            "youtubePrivacyStatus": request.youtube_privacy_status,
            "scriptLanguage": request.script_language,
        },
        "evidence": evidence.to_dict(),
        "metadata": metadata.to_payload(),
        "script": draft.to_dict(),
        "scriptProvider": provider_name,
        "audio": audio_payload,
        "bgm": bgm.to_dict() if bgm is not None else None,
        "assets": manifest.to_dict(),
        "video": video.to_dict(),
    }
    if request.tiktok_title:
        result["request"]["tiktokTitle"] = request.tiktok_title
    if provider_model is not None:
        result["scriptModel"] = provider_model
    if publish:
        receipt = _publish(
            request,
            evidence,
            draft,
            metadata,
            video,
            publisher=publisher,
            tiktok_publisher=tiktok_publisher,
            allow_youtube_network=allow_youtube_network,
            youtube_state_directory=youtube_state_directory,
            tiktok_cdp_url=tiktok_cdp_url,
            tiktok_browser_timeout=tiktok_browser_timeout,
            tiktok_state_directory=tiktok_state_directory,
            contains_synthetic_media=bgm is not None,
        )
        publish_payload = receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
        result["publish"] = publish_payload
        publish_receipts = (
            list(publish_payload.values())
            if isinstance(publish_payload, dict) and "youtube" in publish_payload
            else [publish_payload]
        )
        result["published"] = all(
            isinstance(value, dict) and value.get("status") == "VERIFIED"
            for value in publish_receipts
        )
        result["publishGate"] = (
            "VERIFIED_REMOTE_READBACK"
            if result["published"]
            else "BLOCKED_PUBLISH_READBACK"
        )
        result["status"] = "PUBLISHED_VERIFIED" if result["published"] else "PUBLISH_UNVERIFIED"
    return result


def default_full_run_dir() -> Path:
    return default_output_root() / "runs"
