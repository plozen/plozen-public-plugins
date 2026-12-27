from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from python.kpop_shortform.publishers.tiktok import (
    FakeTikTokPublisher,
    PlaywrightTikTokPublisher,
    TikTokPolicyBlocked,
    TikTokPublishReceipt,
    TikTokUploadRequest,
)


class TikTokPublisherContractTests(unittest.TestCase):
    def test_upload_request_requires_explicit_supported_visibility(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"mp4")
            request = TikTokUploadRequest(
                request_id="tiktok-contract-001",
                video_path=video,
                caption="Confirmed fact; motive not disclosed.",
                hashtags=("#DemoBand", "#Demos"),
                privacy_status="private",
                idempotency_key="tiktok-contract-001",
            )
            self.assertEqual(
                request.caption_with_hashtags,
                "Confirmed fact; motive not disclosed.\n\n#DemoBand #Demos",
            )
            with self.assertRaisesRegex(TikTokPolicyBlocked, "TIKTOK_PRIVACY_POLICY"):
                TikTokUploadRequest(
                    request_id="tiktok-contract-002",
                    video_path=video,
                    caption="caption",
                    hashtags=(),
                    privacy_status="public",
                    idempotency_key="tiktok-contract-002",
                ).validate()

    def test_full_publish_requires_an_explicit_privacy_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"mp4")
            request = TikTokUploadRequest(
                request_id="tiktok-contract-005",
                video_path=video,
                caption="caption",
                hashtags=(),
                privacy_status="",
                idempotency_key="tiktok-contract-005",
            )
            with self.assertRaisesRegex(TikTokPolicyBlocked, "TIKTOK_PRIVACY_POLICY"):
                request.validate()

    def test_fake_publisher_returns_verified_receipt_and_prevents_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"mp4")
            request = TikTokUploadRequest(
                request_id="tiktok-contract-003",
                video_path=video,
                caption="caption",
                hashtags=(),
                privacy_status="private",
                idempotency_key="tiktok-contract-003",
            )
            publisher = FakeTikTokPublisher(account_handle="@test-account")
            first = publisher.publish(request)
            second = publisher.publish(request)
            self.assertIsInstance(first, TikTokPublishReceipt)
            self.assertEqual(first.status, "VERIFIED")
            self.assertTrue(first.privacy_match)
            self.assertTrue(first.metadata_match)
            self.assertFalse(first.duplicate_prevented)
            self.assertTrue(second.duplicate_prevented)
            self.assertEqual(first.video_id, second.video_id)

    def test_playwright_publisher_persists_worker_readback_without_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "short.mp4"
            video.write_bytes(b"mp4")
            worker = root / "fake_worker.py"
            worker.write_text(
                "import json, sys\n"
                "payload = json.load(sys.stdin)\n"
                "assert payload['privacyStatus'] == 'private'\n"
                "print(json.dumps({\n"
                "  'status': 'VERIFIED', 'requestId': payload['requestId'],\n"
                "  'videoId': '1234567890',\n"
                "  'videoUrl': 'https://www.tiktok.com/@test/video/1234567890',\n"
                "  'accountHandle': '@test', 'requestedPrivacy': 'private',\n"
                "  'readbackPrivacy': 'private', 'metadataMatch': True,\n"
                "  'privacyMatch': True, 'playerVerified': True\n"
                "}))\n",
                encoding="utf-8",
            )
            request = TikTokUploadRequest(
                request_id="tiktok-contract-004",
                video_path=video,
                caption="caption",
                hashtags=(),
                privacy_status="private",
                idempotency_key="tiktok-contract-004",
            )
            publisher = PlaywrightTikTokPublisher(
                node_script=worker,
                node_bin=sys.executable,
                state_directory=root / "state",
            )
            receipt = publisher.publish(request)
            self.assertEqual(receipt.status, "VERIFIED")
            saved = json.loads((root / "state" / "tiktok-contract-004.tiktok.json").read_text())
            self.assertEqual(saved["videoId"], "1234567890")
            self.assertNotIn("token", json.dumps(saved).lower())


if __name__ == "__main__":
    unittest.main()
