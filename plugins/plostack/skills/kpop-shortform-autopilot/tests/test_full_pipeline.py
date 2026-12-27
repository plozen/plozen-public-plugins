import binascii
import hashlib
import io
import inspect
import json
import os
import shutil
import subprocess
import struct
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from python.kpop_shortform.asset_downloader import (
    AssetDownloadError,
    materialize_asset_candidates,
)
from python.kpop_shortform.pipeline import FullPipelineError, run_full_pipeline
from python.kpop_shortform.publishers.tiktok import FakeTikTokPublisher
from python.kpop_shortform.publishers.youtube import FakeYouTubePublisher
from python.kpop_shortform.tts import (
    EncodedAudioArtifact,
    FakeTTSAdapter,
    materialize_encoded_audio_artifact,
)
from scripts.python_full_pipeline import build_parser, main as run_full_cli


FIXTURE = Path(__file__).parent / "fixtures" / "article_valid.html"
ARTICLE_URL = "https://www.news.example/news/demox-rey"


class CapturingTikTokPublisher(FakeTikTokPublisher):
    def publish(self, request):
        self.last_request = request
        return super().publish(request)


class CapturingYouTubePublisher(FakeYouTubePublisher):
    def publish(self, request):
        self.last_request = request
        return super().publish(request)


def solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    row = bytes([0]) + bytes(rgb) * width

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", binascii.crc32(kind + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * height, level=1))
        + chunk(b"IEND", b"")
    )


def request_payload() -> dict[str, object]:
    return {
        "requestId": "full-pipeline-test-001",
        "topicInput": "DEMOX Rey",
        "articleUrl": ARTICLE_URL,
        "imageSubject": "DEMOX Rey",
        "publishTargets": ["youtube"],
        "scriptLanguage": "en",
        "hashtags": ["#DEMOX", "#Rey"],
        "firstComment": "K-pop source readback test",
    }


def local_candidates(directory: Path) -> list[dict[str, object]]:
    directory.mkdir(parents=True, exist_ok=True)
    candidates = []
    for slot in range(8):
        path = directory / f"asset-{slot}.png"
        path.write_bytes(solid_png(1600, 1000, (slot * 20, 40, 100)))
        candidates.append(
            {
                "slot": slot,
                "path": str(path),
                "sourceUrl": f"https://official.example/demox-rey/{slot}",
                "subject": "DEMOX Rey",
                "rightsStatus": "approved",
                "mediaType": "image",
            }
        )
    return candidates


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg unavailable")
class FullPipelineTests(unittest.TestCase):
    def test_openai_tts_is_the_default_execution_configuration(self):
        parser_defaults = build_parser().parse_args([])
        pipeline_defaults = inspect.signature(run_full_pipeline).parameters

        self.assertEqual(parser_defaults.tts, "openai")
        self.assertTrue(parser_defaults.allow_openai_tts_network)
        self.assertEqual(parser_defaults.openai_tts_model, "tts-1-hd")
        self.assertEqual(parser_defaults.openai_tts_voice, "nova")
        self.assertEqual(pipeline_defaults["tts_mode"].default, "openai")
        self.assertTrue(pipeline_defaults["allow_openai_tts_network"].default)

    def test_connects_evidence_script_tts_assets_and_render_without_publishing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = run_full_pipeline(
                request_payload(),
                article_fixture=FIXTURE,
                auto_topic=True,
                tts_mode="fake",
                bgm_enabled=False,
                audio_output_dir=root / "audio",
                asset_candidates=local_candidates(root / "images"),
                video_output_path=root / "video" / "short.mp4",
            )

            self.assertEqual(result["status"], "INTEGRATION_READY")
            self.assertFalse(result["published"])
            self.assertEqual(result["publishGate"], "BLOCKED_INTEGRATION_NO_UPLOAD")
            self.assertEqual(result["assets"]["count"], 8)
            self.assertEqual(result["video"]["width"], 1080)
            self.assertEqual(result["video"]["height"], 1920)
            self.assertTrue(Path(result["video"]["path"]).is_file())

    def test_fake_youtube_publish_requires_and_verifies_the_rendered_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            publisher = CapturingYouTubePublisher(channel_id="fake-kpop-channel")
            music = FakeTTSAdapter().synthesize(
                "local background music", output_dir=root / "music", request_id="bgm-test-001"
            )
            result = run_full_pipeline(
                request_payload(),
                article_fixture=FIXTURE,
                auto_topic=True,
                tts_mode="fake",
                bgm_file=music.path,
                audio_output_dir=root / "audio",
                asset_candidates=local_candidates(root / "images"),
                video_output_path=root / "video" / "short.mp4",
                publish=True,
                publisher=publisher,
            )

            self.assertEqual(result["status"], "PUBLISHED_VERIFIED")
            self.assertTrue(result["published"])
            self.assertEqual(result["publishGate"], "VERIFIED_REMOTE_READBACK")
            self.assertEqual(result["publish"]["requestedPrivacy"], "unlisted")
            self.assertTrue(result["publish"]["metadataMatch"])
            self.assertTrue(result["publish"]["commentMatch"])
            self.assertEqual(result["bgm"]["path"], str(music.path))
            self.assertTrue(publisher.last_request.contains_synthetic_media)

    def test_both_requires_separate_language_runs(self):
        payload = dict(request_payload(), publishTargets=["youtube", "tiktok"])
        with self.assertRaisesRegex(FullPipelineError, "SEPARATE_LANGUAGE_RUNS_REQUIRED"):
            run_full_pipeline(payload, tts_mode="fake", video_output_path=Path("unused.mp4"))

    def test_verified_localized_publishers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            youtube = CapturingYouTubePublisher(channel_id="fake-kpop-channel")
            tiktok = CapturingTikTokPublisher(account_handle="@fake-kpop")
            for target, language in (("youtube", "ko"), ("tiktok", "en")):
                payload = dict(request_payload(), publishTargets=[target], scriptLanguage=language,
                               requestId=f"test-{target}")
                if target == "youtube":
                    payload.update(youtubeTitle="새 소식", youtubeDescription="검증된 소식")
                else:
                    payload.update(tiktokTitle="An update", tiktokPrivacyStatus="private",
                                   tiktokCaption=f"Concise update. Source: {ARTICLE_URL}")
                title = payload[f"{target}Title"]
                hook = "확인된 사실과 추측을 구분합니다." if language == "ko" else "The claim is still unconfirmed."
                script = root / f"{language}.json"
                script.write_text(json.dumps({
                    "hook": hook, "narration": f"{title}. {hook}",
                    "onScreenCopy": [title, hook], "citations": [ARTICLE_URL],
                    "uncertaintyLabels": ["unconfirmed"], "estimatedSeconds": 30,
                }))
                result = run_full_pipeline(
                    payload, article_fixture=FIXTURE, auto_topic=True,
                    script_provider="agent-supplied", agent_script_file=script,
                    tts_mode="fake", bgm_enabled=False, audio_output_dir=root / target,
                    asset_candidates=local_candidates(root / "images"),
                    video_output_path=root / target / "short.mp4",
                    publish=True, publisher=youtube, tiktok_publisher=tiktok,
                )
                self.assertEqual(result["status"], "PUBLISHED_VERIFIED")
                self.assertTrue(result["published"])
                self.assertEqual(result["publishGate"], "VERIFIED_REMOTE_READBACK")
                if target == "youtube":
                    self.assertTrue(result["publish"]["metadataMatch"])
                    self.assertEqual(youtube.last_request.title, payload["youtubeTitle"])
                    self.assertIn(payload["youtubeDescription"], youtube.last_request.description)
                else:
                    self.assertTrue(result["publish"]["privacyMatch"])
                    self.assertEqual(tiktok.last_request.caption, payload["tiktokCaption"])
            self.assertNotEqual(youtube.last_request.video_path, tiktok.last_request.video_path)

    def test_full_pipeline_requires_an_explicit_visual_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(FullPipelineError, "IMAGE_MANIFEST_REQUIRED"):
                run_full_pipeline(
                    request_payload(),
                    article_fixture=FIXTURE,
                    tts_mode="fake",
                    bgm_enabled=False,
                    audio_output_dir=root / "audio",
                    video_output_path=root / "video.mp4",
                )

    def test_full_cli_writes_receipt_and_runs_fake_publish_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request_file = root / "request.json"
            request_file.write_text(json.dumps(request_payload()), encoding="utf-8")
            manifest_file = root / "assets.json"
            manifest_file.write_text(
                json.dumps({"subject": "DEMOX Rey", "assets": local_candidates(root / "images")}),
                encoding="utf-8",
            )
            music = FakeTTSAdapter().synthesize(
                "receipt music", output_dir=root / "music", request_id="bgm-cli-001"
            )
            output = io.StringIO()
            with patch.dict(os.environ, {"KPOP_OUTPUT_DIR": str(root / "outputs")}):
                with redirect_stdout(output):
                    status = run_full_cli(
                        [
                            "--input",
                            str(request_file),
                            "--article-fixture",
                            str(FIXTURE),
                            "--auto-topic",
                            "--asset-manifest",
                            str(manifest_file),
                            "--tts",
                            "fake",
                            "--bgm-file",
                            str(music.path),
                            "--publisher",
                            "fake",
                            "--publish",
                        ]
                    )
            result = json.loads(output.getvalue())

            self.assertEqual(status, 0)
            self.assertEqual(result["status"], "PUBLISHED_VERIFIED")
            self.assertTrue(Path(result["receiptPath"]).is_file())
            receipt = json.loads(Path(result["receiptPath"]).read_text())
            self.assertEqual(receipt["bgm"], result["bgm"])
            self.assertEqual(receipt["bgm"]["path"], str(music.path))
            self.assertEqual(
                Path(result["video"]["path"]),
                root
                / "outputs"
                / "runs"
                / "full-pipeline-test-001"
                / "full-pipeline-test-001.mp4",
            )
            self.assertTrue(
                Path(result["receiptPath"]).is_relative_to(
                    root / "outputs" / "receipts" / "python"
                )
            )


class FullPipelineBoundaryTests(unittest.TestCase):
    def test_missing_image_files_are_blocked_without_network_opt_in(self):
        candidates = [
            {
                "slot": 0,
                "sourceUrl": "https://official.example/image.png",
                "subject": "DEMOX Rey",
                "rightsStatus": "approved",
                "mediaType": "image",
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(AssetDownloadError, "IMAGE_NETWORK_DISABLED"):
                materialize_asset_candidates(candidates, output_dir=Path(directory))

    def test_materializes_only_supported_injected_image_bytes(self):
        image = solid_png(1600, 1000, (10, 20, 30))
        candidates = [
            {
                "slot": 0,
                "sourceUrl": "https://official.example/image.png",
                "subject": "DEMOX Rey",
                "rightsStatus": "approved",
                "mediaType": "image",
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            result = materialize_asset_candidates(
                candidates,
                output_dir=Path(directory),
                allow_network=True,
                fetcher=lambda _url: image,
            )
            path = Path(result[0]["path"])
            self.assertEqual(path.suffix, ".png")
            self.assertEqual(path.read_bytes(), image)

    def test_linear16_encoded_audio_is_normalized_for_ffmpeg(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = FakeTTSAdapter().synthesize(
                "encoded audio test", output_dir=root / "source", request_id="audio-test-001"
            )
            encoded = EncodedAudioArtifact(
                path=source.path,
                format="wav",
                audio_encoding="LINEAR16",
                voice_name="ko-KR-Standard-A",
                language_code="ko-KR",
                sha256=source.sha256,
                size_bytes=source.size_bytes,
            )
            normalized = materialize_encoded_audio_artifact(encoded)
            self.assertEqual(normalized.path, source.path)
            self.assertGreater(normalized.duration_seconds, 0)

    def test_mp3_encoded_audio_is_normalized_for_ffmpeg(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "audio.mp3"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=0.5",
                    "-codec:a",
                    "libmp3lame",
                    str(source),
                ],
                check=True,
            )
            encoded = EncodedAudioArtifact(
                path=source,
                format="mp3",
                audio_encoding="MP3",
                voice_name="nova",
                language_code="en-US",
                sha256=__import__("hashlib").sha256(source.read_bytes()).hexdigest(),
                size_bytes=source.stat().st_size,
            )

            normalized = materialize_encoded_audio_artifact(encoded)

            self.assertEqual(normalized.path, source)
            self.assertEqual(normalized.format, "mp3")
            self.assertGreater(normalized.duration_seconds, 0)

    def test_non_linear16_audio_is_rejected_before_render(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "audio.mp3"
            source.write_bytes(b"not-an-mp3")
            encoded = EncodedAudioArtifact(
                path=source,
                format="ogg",
                audio_encoding="OGG_OPUS",
                voice_name="ko-KR-Standard-A",
                language_code="ko-KR",
                sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                size_bytes=source.stat().st_size,
            )
            with self.assertRaisesRegex(ValueError, "AUDIO_ENCODING_UNSUPPORTED"):
                materialize_encoded_audio_artifact(encoded)


if __name__ == "__main__":
    unittest.main()
