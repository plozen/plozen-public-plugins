import tempfile
import unittest
from pathlib import Path

from python.kpop_shortform.research import evaluate_article_file
from python.kpop_shortform.script_generation import (
    ScriptValidationError,
    build_script_draft,
    script_draft_from_payload,
    strip_narration_metadata,
    validate_script_language,
    validate_script,
)
from python.kpop_shortform.tts import FakeTTSAdapter, validate_audio_artifact


FIXTURE = Path(__file__).parent / "fixtures" / "article_valid.html"


def valid_evidence():
    return evaluate_article_file(
        FIXTURE,
        article_url="https://www.news.example/news/demox-rey",
        topic="DEMOX Rey",
        auto_topic=True,
    )


class ScriptContractTests(unittest.TestCase):
    def test_builds_validated_script_with_source_citation(self):
        evidence = valid_evidence()
        draft = build_script_draft(evidence, language="en")

        self.assertTrue(draft.hook)
        self.assertTrue(draft.narration)
        self.assertGreaterEqual(len(draft.on_screen_copy), 2)
        self.assertEqual(draft.citations, (evidence.article_url,))
        self.assertNotIn("Source:", draft.narration)
        self.assertIn("unconfirmed", " ".join(draft.uncertainty_labels))
        self.assertTrue(validate_script(draft, evidence))

    def test_removes_source_and_promotion_from_spoken_narration(self):
        narration = (
            "The agency clarified the collaboration. Source: Soompi. "
            "Try ExampleBrand and follow for more K-ent updates."
        )

        self.assertEqual(
            strip_narration_metadata(narration),
            "The agency clarified the collaboration.",
        )

    def test_external_script_keeps_citation_but_removes_source_sentence(self):
        evidence = valid_evidence()
        payload = build_script_draft(evidence, language="en").to_dict()
        payload["narration"] += " Source: news.example."

        parsed = script_draft_from_payload(payload, evidence)

        self.assertNotIn("Source:", parsed.narration)
        self.assertEqual(parsed.citations, (evidence.article_url,))

    def test_rejects_script_with_wrong_source(self):
        evidence = valid_evidence()
        draft = build_script_draft(evidence, language="en")
        invalid = draft.__class__(
            hook=draft.hook,
            narration=draft.narration,
            on_screen_copy=draft.on_screen_copy,
            citations=("https://wrong.example/article",),
            uncertainty_labels=draft.uncertainty_labels,
            estimated_seconds=draft.estimated_seconds,
        )

        with self.assertRaisesRegex(ScriptValidationError, "SCRIPT_SOURCE_MISMATCH"):
            validate_script(invalid, evidence)

    def test_parses_external_script_schema_before_validation(self):
        evidence = valid_evidence()
        draft = build_script_draft(evidence, language="en")

        parsed = script_draft_from_payload(draft.to_dict(), evidence)

        self.assertEqual(parsed, draft)
        with self.assertRaisesRegex(ScriptValidationError, "SCRIPT_SCHEMA_INVALID"):
            script_draft_from_payload({**draft.to_dict(), "extra": "ignored?"}, evidence)

    def test_english_script_gate_rejects_korean_narration(self):
        evidence = valid_evidence()
        draft = build_script_draft(evidence, language="en")
        korean = draft.__class__(
            hook="주인공 관련 뉴스",
            narration="한국어로 작성된 내레이션입니다. 확인된 내용만 전합니다.",
            on_screen_copy=("한국어 자막", "공식 해명"),
            citations=draft.citations,
            uncertainty_labels=draft.uncertainty_labels,
            estimated_seconds=draft.estimated_seconds,
        )

        with self.assertRaisesRegex(ScriptValidationError, "SCRIPT_LANGUAGE_MISMATCH"):
            validate_script_language(korean, "en")


class TTSAdapterTests(unittest.TestCase):
    def test_fake_tts_creates_valid_audio_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact = FakeTTSAdapter().synthesize(
                "DEMOX Rey 관련 확인된 뉴스와 미확인 내용을 구분합니다.",
                output_dir=Path(directory),
                request_id="tts-test-001",
            )

            self.assertTrue(artifact.path.is_file())
            self.assertEqual(artifact.format, "wav")
            self.assertGreater(artifact.duration_seconds, 0)
            self.assertEqual(artifact.channels, 1)
            self.assertEqual(artifact.sample_rate, 22050)
            self.assertTrue(artifact.sha256)
            self.assertTrue(validate_audio_artifact(artifact))

    def test_fake_tts_rejects_empty_text(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                FakeTTSAdapter().synthesize(
                    "",
                    output_dir=Path(directory),
                    request_id="tts-test-002",
                )


if __name__ == "__main__":
    unittest.main()
