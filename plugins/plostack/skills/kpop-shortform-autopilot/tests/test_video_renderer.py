import binascii
import hashlib
from dataclasses import replace
from array import array
import math
import struct
import shutil
import subprocess
import tempfile
import unittest
import wave
import zlib
from pathlib import Path

from python.kpop_shortform.tts import FakeTTSAdapter
from python.kpop_shortform.bgm import select_bgm
from python.kpop_shortform.visual_assets import build_asset_manifest
from python.kpop_shortform.video_renderer import generate_ass_subtitles, render_video, validate_video_artifact


def solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    row = bytes([0]) + bytes(rgb) * width
    raw = row * height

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
        + chunk(b"IDAT", zlib.compress(raw, level=1))
        + chunk(b"IEND", b"")
    )


def make_manifest(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    candidates = []
    for slot in range(8):
        path = directory / f"render-{slot}.png"
        path.write_bytes(solid_png(1600, 1000, (slot * 20, 50, 120)))
        candidates.append(
            {
                "slot": slot,
                "path": str(path),
                "sourceUrl": f"https://official.example/render/{slot}",
                "subject": "DEMOX Rey",
                "rightsStatus": "approved",
                "mediaType": "image",
            }
        )
    return build_asset_manifest(candidates, requested_subject="DEMOX Rey")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg unavailable")
class VideoRendererTests(unittest.TestCase):
    def test_renders_vertical_h264_aac_artifact_and_reads_it_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = make_manifest(root / "images")
            audio = FakeTTSAdapter().synthesize(
                "짧은 테스트 오디오입니다.",
                output_dir=root / "audio",
                request_id="render-test-001",
            )
            music = root / "music.wav"
            sample_rate = 22050
            with wave.open(str(music), "wb") as stream:
                stream.setnchannels(1)
                stream.setsampwidth(2)
                stream.setframerate(sample_rate)
                stream.writeframes(b"".join(
                    struct.pack("<h", round(12000 * math.sin(2 * math.pi * 997 * index / sample_rate)))
                    for index in range(sample_rate // 2)
                ))
            artifact = render_video(
                manifest,
                audio,
                output_path=root / "output" / "short.mp4",
                title_text="English K-pop news",
                subtitle_text="This is an English subtitle. The second sentence is here.",
                bgm=select_bgm(file_path=music),
            )

            self.assertTrue(artifact.path.is_file())
            self.assertEqual(artifact.width, 1080)
            self.assertEqual(artifact.height, 1920)
            self.assertEqual(artifact.video_codec, "h264")
            self.assertEqual(artifact.audio_codec, "aac")
            self.assertGreater(artifact.duration_seconds, 0)
            self.assertTrue(artifact.sha256)
            self.assertTrue(artifact.subtitle_path)
            self.assertTrue(artifact.subtitle_path.is_file())
            self.assertTrue(artifact.thumbnail_path.is_file())
            self.assertIn("English subtitle", artifact.subtitle_path.read_text(encoding="utf-8"))
            self.assertTrue(validate_video_artifact(artifact))
            self.assertAlmostEqual(artifact.duration_seconds, audio.duration_seconds, delta=0.1)
            # Silent narration plus a half-second music file must still have quiet
            # music after looping, including after the subtitle burn-in pass.
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(artifact.path),
                 "-ss", "0.55", "-t", "0.1", "-f", "f32le", "-ac", "1", "-ar", "22050", "-"],
                check=True, capture_output=True,
            )
            samples = array("f", decoded.stdout)
            rms = math.sqrt(sum(value * value for value in samples) / len(samples))
            self.assertGreater(rms, 0.01)
            self.assertLess(rms, 0.03)

    def test_cover_does_not_delay_actual_narration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio = FakeTTSAdapter().synthesize(
                "첫 문장부터 음성이 시작되는 렌더 검증임.",
                output_dir=root / "audio", request_id="onset-test",
            )
            with wave.open(str(audio.path), "rb") as stream:
                params = stream.getparams()
                frames = stream.getnframes()
            with wave.open(str(audio.path), "wb") as stream:
                stream.setparams(params)
                stream.writeframes(b"".join(
                    struct.pack("<h", round(10000 * math.sin(2 * math.pi * 440 * index / audio.sample_rate)))
                    for index in range(frames)
                ))
            audio = replace(audio, sha256=hashlib.sha256(audio.path.read_bytes()).hexdigest())
            video = render_video(
                make_manifest(root / "images"), audio,
                output_path=root / "onset.mp4", title_text="제목 강조 검증",
                subtitle_text="첫 문장부터 음성이 시작되는 렌더 검증임.",
            )
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(video.path), "-ss", "0.1", "-t", "0.2",
                 "-f", "f32le", "-ac", "1", "-ar", "22050", "-"],
                check=True, capture_output=True,
            )
            samples = array("f", decoded.stdout)
            rms = math.sqrt(sum(value * value for value in samples) / len(samples))
            self.assertGreater(rms, 0.1)
            self.assertAlmostEqual(video.duration_seconds, audio.duration_seconds, delta=0.1)
            self.assertTrue(video.thumbnail_path.is_file())


class CoverTitleTests(unittest.TestCase):
    def test_full_user_title_survives_wrapping_and_starts_with_narration(self):
        title = "감각이 여전한 작사팀 작곡팀과 신인 두 팀의 동시 데뷔를 다루는 검증 전용 제목이며 마지막 단어는 보존끝"
        ass = generate_ass_subtitles(
            title_text=title, subtitle_text="첫 문장부터 나오는 거임.",
            total_duration=3, speech_duration=3,
        )
        title_event = next(line for line in ass.splitlines() if "Thumbnail,," in line)
        rendered_text = title_event.split(",", 9)[-1]
        rendered_text = rendered_text[rendered_text.index("}") + 1:]
        self.assertEqual("".join(rendered_text.replace("\\N", "").split()), "".join(title.split()))
        self.assertIn("Dialogue: 0,0:00:00.00,", ass)


if __name__ == "__main__":
    unittest.main()
