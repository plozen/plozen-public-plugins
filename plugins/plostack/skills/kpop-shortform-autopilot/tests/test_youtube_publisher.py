import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from python.kpop_shortform.publishers.youtube import (
    FakeYouTubePublisher,
    UrllibYouTubeTransport,
    YouTubeDataApiClient,
    YouTubeDataApiPublisher,
    YouTubeIdempotencyStore,
    YouTubePolicyBlocked,
    YouTubeUploadRequest,
)


class RecordingYouTubeTransport:
    """Deterministic transport double for the Data API adapter contract."""

    def __init__(self, channel_id: str = "UC-test") -> None:
        self.channel_id = channel_id
        self.upload_calls: list[dict[str, object]] = []
        self.json_calls: list[dict[str, object]] = []
        self.video_id = "video-123"
        self.thread_id = "thread-123"
        self.comment_id = "comment-123"
        self.comment_text = ""
        self.metadata: dict[str, object] = {}
        self.reorder_tags_on_readback = False
        self.omit_synthetic_media_on_readback = False
        self.fail_synthetic_media_update = False
        self.fail_first_video_readback = False
        self.video_readback_calls = 0

    def upload_multipart(self, *, url, headers, metadata, media_path):
        self.upload_calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "metadata": metadata,
                "media_path": Path(media_path),
            }
        )
        self.metadata = dict(metadata)
        return {"id": self.video_id}

    def request_json(self, *, method, url, headers, body=None):
        self.json_calls.append(
            {"method": method, "url": url, "headers": dict(headers), "body": body}
        )
        path = urlsplit(url).path
        if method == "POST" and path.endswith("/commentThreads"):
            self.comment_text = body["snippet"]["topLevelComment"]["snippet"]["textOriginal"]
            return {
                "id": self.thread_id,
                "snippet": {"topLevelComment": {"id": self.comment_id}},
            }
        if method == "GET" and path.endswith("/channels"):
            return {"items": [{"id": self.channel_id}]}
        if method == "GET" and path.endswith("/videos"):
            self.video_readback_calls += 1
            snippet = self.metadata["snippet"]
            status = self.metadata["status"]
            readback_tags = list(snippet["tags"])
            if self.fail_first_video_readback and self.video_readback_calls == 1:
                readback_tags = ["provider-temporary-mismatch"]
            elif self.reorder_tags_on_readback:
                readback_tags = list(reversed(readback_tags))
            status_readback = {
                "privacyStatus": status["privacyStatus"],
                "containsSyntheticMedia": status.get("containsSyntheticMedia", False),
            }
            if self.omit_synthetic_media_on_readback:
                status_readback.pop("containsSyntheticMedia")
            return {
                "items": [
                    {
                        "id": self.video_id,
                        "snippet": {
                            "channelId": self.channel_id,
                            "title": snippet["title"],
                            "description": snippet["description"],
                            "tags": readback_tags,
                        },
                        "status": status_readback,
                    }
                ]
            }
        if method == "PUT" and path.endswith("/videos"):
            status = dict(body["status"])
            if self.fail_synthetic_media_update:
                status["containsSyntheticMedia"] = False
            self.metadata["status"].update(status)
            return {"id": body["id"], "status": status}
        if method == "GET" and path.endswith("/commentThreads"):
            query = parse_qs(urlsplit(url).query)
            return {
                "items": [
                    {
                        "id": self.thread_id,
                        "snippet": {
                            "videoId": query["videoId"][0],
                            "topLevelComment": {
                                "id": self.comment_id,
                                "snippet": {"textOriginal": self.comment_text},
                            },
                        },
                    }
                ]
            }
        raise AssertionError(f"unexpected fake request: {method} {url}")


class YouTubePublisherTests(unittest.TestCase):
    def _request(
        self,
        path: Path,
        privacy: str = "unlisted",
        *,
        first_comment: str | None = "ExampleBrand 홍보문구",
        request_id: str = "youtube-test-001",
        title: str = "DEMOX Rey news update",
        contains_synthetic_media: bool = False,
    ) -> YouTubeUploadRequest:
        return YouTubeUploadRequest(
            request_id=request_id,
            video_path=path,
            title=title,
            description="확인된 본문\n\nSource: news.example\n\n#DEMOX #Rey",
            tags=("DEMOX", "Rey"),
            privacy_status=privacy,
            first_comment=first_comment,
            contains_synthetic_media=contains_synthetic_media,
        )

    def test_fake_publisher_verifies_upload_comment_and_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            publisher = FakeYouTubePublisher(channel_id="fake-channel-001")

            receipt = publisher.publish(self._request(video))
            readback = publisher.readback(receipt.video_id)

            self.assertEqual(receipt.status, "VERIFIED")
            self.assertTrue(receipt.metadata_match)
            self.assertTrue(receipt.comment_match)
            self.assertEqual(receipt.channel_id, "fake-channel-001")
            self.assertEqual(readback["privacyStatus"], "unlisted")
            self.assertEqual(readback["firstComment"], "ExampleBrand 홍보문구")

    def test_blocks_private_video_even_without_first_comment(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")

            with self.assertRaisesRegex(YouTubePolicyBlocked, "YOUTUBE_PRIVACY_POLICY"):
                FakeYouTubePublisher().publish(
                    self._request(video, privacy="private", first_comment=None)
                )

    def test_blocks_private_video_with_first_comment(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")

            with self.assertRaisesRegex(YouTubePolicyBlocked, "YOUTUBE_PRIVACY_POLICY"):
                FakeYouTubePublisher().publish(self._request(video, privacy="private"))

    def test_blocks_missing_video_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.mp4"
            with self.assertRaisesRegex(YouTubePolicyBlocked, "VIDEO_ARTIFACT_MISSING"):
                FakeYouTubePublisher().publish(self._request(missing))

    def test_data_api_publisher_verifies_upload_comment_and_all_readbacks(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport()
            client = YouTubeDataApiClient(
                access_token="runtime-only-token",
                transport=transport,
            )
            publisher = YouTubeDataApiPublisher(
                client,
                expected_channel_id="UC-test",
            )

            receipt = publisher.publish(self._request(video))

            self.assertEqual(receipt.status, "VERIFIED")
            self.assertEqual(receipt.video_id, "video-123")
            self.assertEqual(receipt.channel_id, "UC-test")
            self.assertEqual(receipt.readback_privacy, "unlisted")
            self.assertTrue(receipt.metadata_match)
            self.assertTrue(receipt.comment_match)
            self.assertEqual(receipt.comment_id, "comment-123")
            self.assertNotIn("runtime-only-token", repr(receipt.to_dict()))

            self.assertEqual(len(transport.upload_calls), 1)
            upload = transport.upload_calls[0]
            query = parse_qs(urlsplit(upload["url"]).query)
            self.assertEqual(query["part"], ["snippet,status"])
            self.assertEqual(query["uploadType"], ["multipart"])
            self.assertEqual(upload["metadata"]["snippet"]["title"], "DEMOX Rey news update")
            self.assertEqual(upload["metadata"]["status"]["privacyStatus"], "unlisted")
            self.assertFalse(upload["metadata"]["status"]["containsSyntheticMedia"])
            self.assertEqual(
                [call["method"] for call in transport.json_calls],
                ["POST", "GET", "GET"],
            )

    def test_data_api_publisher_discloses_synthetic_media_and_verifies_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport()
            transport.omit_synthetic_media_on_readback = True
            publisher = YouTubeDataApiPublisher(
                YouTubeDataApiClient("runtime-only-token", transport),
                expected_channel_id="UC-test",
            )

            receipt = publisher.publish(
                self._request(video, contains_synthetic_media=True)
            )

            self.assertEqual(receipt.status, "VERIFIED")
            self.assertTrue(receipt.contains_synthetic_media)
            self.assertTrue(receipt.to_dict()["containsSyntheticMedia"])
            self.assertTrue(
                transport.upload_calls[0]["metadata"]["status"][
                    "containsSyntheticMedia"
                ]
            )
            update_call = next(
                call for call in transport.json_calls if call["method"] == "PUT"
            )
            self.assertTrue(update_call["body"]["status"]["containsSyntheticMedia"])

    def test_data_api_publisher_rejects_unconfirmed_synthetic_media_update(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport()
            transport.fail_synthetic_media_update = True
            publisher = YouTubeDataApiPublisher(
                YouTubeDataApiClient("runtime-only-token", transport),
                expected_channel_id="UC-test",
            )

            with self.assertRaisesRegex(
                YouTubePolicyBlocked, "YOUTUBE_SYNTHETIC_MEDIA_UPDATE_MISMATCH"
            ):
                publisher.publish(
                    self._request(video, contains_synthetic_media=True)
                )

    def test_data_api_publisher_accepts_provider_tag_reordering(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport()
            transport.reorder_tags_on_readback = True
            publisher = YouTubeDataApiPublisher(
                YouTubeDataApiClient("runtime-only-token", transport),
                expected_channel_id="UC-test",
            )

            receipt = publisher.publish(self._request(video))

            self.assertEqual(receipt.status, "VERIFIED")
            self.assertTrue(receipt.metadata_match)

    def test_data_api_publisher_recovers_pending_upload_without_reuploading(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport()
            transport.fail_first_video_readback = True
            publisher = YouTubeDataApiPublisher(
                YouTubeDataApiClient("runtime-only-token", transport),
                expected_channel_id="UC-test",
                idempotency_store=YouTubeIdempotencyStore(root / "ledger"),
            )

            with self.assertRaisesRegex(
                YouTubePolicyBlocked, "YOUTUBE_METADATA_READBACK_MISMATCH"
            ):
                publisher.publish(self._request(video))

            transport.fail_first_video_readback = False
            recovered = publisher.publish(self._request(video))

            self.assertEqual(recovered.status, "VERIFIED")
            self.assertTrue(recovered.duplicate_prevented)
            self.assertEqual(len(transport.upload_calls), 1)

    def test_data_api_client_reads_authenticated_channel(self):
        transport = RecordingYouTubeTransport(channel_id="UC-owner")
        client = YouTubeDataApiClient("runtime-only-token", transport)

        payload = client.read_authenticated_channel()

        self.assertEqual(payload["items"][0]["id"], "UC-owner")
        self.assertEqual(transport.json_calls[0]["method"], "GET")
        self.assertIn("mine=true", transport.json_calls[0]["url"])

    def test_data_api_publisher_prevents_duplicate_idempotency_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport()
            publisher = YouTubeDataApiPublisher(
                YouTubeDataApiClient("runtime-only-token", transport),
                expected_channel_id="UC-test",
                idempotency_store=YouTubeIdempotencyStore(root / "ledger"),
            )

            first = publisher.publish(self._request(video))
            second = publisher.publish(self._request(video))

            self.assertEqual(first.video_id, second.video_id)
            self.assertTrue(second.duplicate_prevented)
            self.assertEqual(len(transport.upload_calls), 1)
            self.assertEqual(len(transport.json_calls), 3)

    def test_data_api_publisher_rejects_idempotency_key_reuse_with_changed_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport()
            publisher = YouTubeDataApiPublisher(
                YouTubeDataApiClient("runtime-only-token", transport),
                expected_channel_id="UC-test",
                idempotency_store=YouTubeIdempotencyStore(root / "ledger"),
            )
            publisher.publish(self._request(video))

            with self.assertRaisesRegex(
                YouTubePolicyBlocked, "YOUTUBE_IDEMPOTENCY_CONFLICT"
            ):
                publisher.publish(self._request(video, title="different title"))

            self.assertEqual(len(transport.upload_calls), 1)

    def test_data_api_publisher_rejects_channel_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "short.mp4"
            video.write_bytes(b"fake-video-artifact")
            transport = RecordingYouTubeTransport(channel_id="UC-wrong")
            publisher = YouTubeDataApiPublisher(
                YouTubeDataApiClient("runtime-only-token", transport),
                expected_channel_id="UC-test",
            )

            with self.assertRaisesRegex(YouTubePolicyBlocked, "YOUTUBE_CHANNEL_MISMATCH"):
                publisher.publish(self._request(video))

    def test_live_transport_is_disabled_by_default(self):
        with self.assertRaisesRegex(YouTubePolicyBlocked, "LIVE_NETWORK_DISABLED"):
            UrllibYouTubeTransport().request_json(
                method="GET",
                url="https://www.googleapis.com/youtube/v3/videos?id=video-123",
                headers={},
            )


if __name__ == "__main__":
    unittest.main()
