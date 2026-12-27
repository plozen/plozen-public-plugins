import unittest
from pathlib import Path

from python.kpop_shortform.research import (
    EvidenceBlocked,
    evaluate_article_file,
    evaluate_article_html,
    evaluate_article_url,
)


FIXTURES = Path(__file__).parent / "fixtures"


class ArticleEvidenceTests(unittest.TestCase):
    def test_extracts_article_evidence_from_local_fixture(self):
        evidence = evaluate_article_file(
            FIXTURES / "article_valid.html",
            article_url="https://www.news.example/news/demox-rey",
            topic="DEMOX Rey",
            auto_topic=True,
        )

        self.assertEqual(evidence.status, "PASS")
        self.assertEqual(evidence.source_domain, "news.example")
        self.assertIn("DEMOX member Rey", evidence.body)
        self.assertGreaterEqual(len(evidence.body), 400)
        self.assertTrue(evidence.rumor_signals)
        self.assertTrue(evidence.official_response_signals)
        self.assertEqual(evidence.published_at, "2026-09-29T09:00:00Z")

    def test_deduplicates_repeated_source_title(self):
        title = "Demo Band Join Trio in Not Submitting to Demo Awards"
        body = "Demo Band confirmed this update. " * 20
        evidence = evaluate_article_html(
            f"<html><head><title>{title} {title}</title></head><body><p>{body}</p></body></html>",
            article_url="https://example.com/demo",
            topic="Demo Band",
        )
        self.assertEqual(evidence.title, title)

    def test_blocks_article_with_insufficient_body(self):
        with self.assertRaisesRegex(EvidenceBlocked, "ARTICLE_TOO_SHORT"):
            evaluate_article_file(
                FIXTURES / "article_short.html",
                article_url="https://example.com/short",
                topic="DEMOX Rey",
                auto_topic=False,
            )

    def test_blocks_topic_mismatch(self):
        with self.assertRaisesRegex(EvidenceBlocked, "TOPIC_MISMATCH"):
            evaluate_article_file(
                FIXTURES / "article_mismatch.html",
                article_url="https://example.com/mismatch",
                topic="DEMOX Rey",
                auto_topic=False,
            )

    def test_sensitive_terms_are_advisory_not_a_block(self):
        evidence = evaluate_article_file(
            FIXTURES / "article_sensitive.html",
            article_url="https://example.com/sensitive",
            topic="DEMOX Rey",
            auto_topic=True,
        )
        self.assertEqual(evidence.status, "PASS")
        self.assertTrue(evidence.sensitive_terms)

    def test_auto_topic_requires_rumor_or_response_signal(self):
        with self.assertRaisesRegex(EvidenceBlocked, "RUMOR_SIGNAL_MISSING"):
            evaluate_article_file(
                FIXTURES / "article_no_rumor_signal.html",
                article_url="https://example.com/no-rumor",
                topic="DEMOX Rey",
                auto_topic=True,
            )

    def test_generic_agency_mention_is_not_an_official_response(self):
        article = (
            "<html><head><title>Demo Band schedule update</title></head><body><p>"
            + ("Demo Band has fans worldwide. The agency coordinates schedules and music promotions. " * 7)
            + "</p></body></html>"
        )
        with self.assertRaisesRegex(EvidenceBlocked, "RUMOR_SIGNAL_MISSING"):
            evaluate_article_html(
                article,
                article_url="https://example.com/demo-band-schedule",
                topic="Demo Band",
                auto_topic=True,
            )

    def test_auto_topic_accepts_controversy_without_labeling_it_as_rumor(self):
        repeated_context = (
            "Demo Band did not submit music for the 2027 Demo Awards. "
            "The new Asian pop category has prompted public controversy, while the group's reason remains unstated. "
        )
        html = (
            "<html><head><title>Demo Band Demo category controversy</title></head>"
            f"<body><p>{repeated_context * 5}</p></body></html>"
        )
        evidence = evaluate_article_html(
            html,
            article_url="https://example.com/demo-band-demo",
            topic="Demo Band",
            auto_topic=True,
        )

        self.assertEqual(evidence.status, "PASS")
        self.assertTrue(evidence.controversy_signals)
        self.assertFalse(evidence.rumor_signals)

    def test_fetch_adapter_is_separate_and_uses_injected_fetcher(self):
        html = (FIXTURES / "article_valid.html").read_bytes()
        calls = []

        def fake_fetcher(url):
            calls.append(url)
            return html

        evidence = evaluate_article_url(
            "https://www.news.example/news/demox-rey",
            topic="DEMOX Rey",
            auto_topic=True,
            fetcher=fake_fetcher,
        )

        self.assertEqual(calls, ["https://www.news.example/news/demox-rey"])
        self.assertEqual(evidence.status, "PASS")
        self.assertEqual(evidence.source_domain, "news.example")


if __name__ == "__main__":
    unittest.main()
