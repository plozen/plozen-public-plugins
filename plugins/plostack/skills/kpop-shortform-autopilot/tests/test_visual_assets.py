import struct
import tempfile
import unittest
from pathlib import Path

from python.kpop_shortform.visual_assets import (
    AssetGateBlocked,
    build_asset_manifest,
)


def fake_png(width: int, height: int) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00"
    )


def make_candidates(directory: Path, count: int = 8) -> list[dict[str, object]]:
    result = []
    for slot in range(count):
        path = directory / f"asset-{slot}.png"
        path.write_bytes(fake_png(1800, 1000) + bytes([slot]))
        result.append(
            {
                "slot": slot,
                "path": str(path),
                "sourceUrl": f"https://official.example/demox-rey/{slot}",
                "subject": "DEMOX Rey",
                "rightsStatus": "approved",
                "mediaType": "image",
            }
        )
    return result


class VisualAssetGateTests(unittest.TestCase):
    def test_builds_exactly_eight_ordered_assets_from_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            candidates = make_candidates(Path(directory))
            manifest = build_asset_manifest(
                list(reversed(candidates)), requested_subject="DEMOX Rey"
            )

            self.assertEqual(len(manifest.assets), 8)
            self.assertEqual([asset.slot for asset in manifest.assets], list(range(8)))
            self.assertEqual(manifest.subject, "DEMOX Rey")
            self.assertTrue(all(asset.width == 1800 for asset in manifest.assets))
            self.assertTrue(all(asset.height == 1000 for asset in manifest.assets))
            self.assertTrue(all(asset.sha256 for asset in manifest.assets))

    def test_blocks_identical_files_at_distinct_urls(self):
        with tempfile.TemporaryDirectory() as directory:
            candidates = make_candidates(Path(directory))
            Path(candidates[1]["path"]).write_bytes(Path(candidates[0]["path"]).read_bytes())
            with self.assertRaisesRegex(AssetGateBlocked, "IMAGE_DUPLICATE_GATE"):
                build_asset_manifest(candidates, requested_subject="DEMOX Rey")

    def test_blocks_shortage(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(AssetGateBlocked, "IMAGE_COUNT_GATE"):
                build_asset_manifest(
                    make_candidates(Path(directory), count=7),
                    requested_subject="DEMOX Rey",
                )

    def test_blocks_low_resolution_from_actual_file_header(self):
        with tempfile.TemporaryDirectory() as directory:
            candidates = make_candidates(Path(directory))
            low_path = Path(candidates[3]["path"])
            low_path.write_bytes(fake_png(1600, 900))

            with self.assertRaisesRegex(AssetGateBlocked, "IMAGE_QUALITY_GATE"):
                build_asset_manifest(candidates, requested_subject="DEMOX Rey")

    def test_blocks_wrong_subject_and_placeholder(self):
        with tempfile.TemporaryDirectory() as directory:
            candidates = make_candidates(Path(directory))
            candidates[2]["subject"] = "DEMOX Other"
            candidates[4]["isPlaceholder"] = True

            with self.assertRaisesRegex(AssetGateBlocked, "IMAGE_SUBJECT_GATE"):
                build_asset_manifest(candidates, requested_subject="DEMOX Rey")

    def test_blocks_duplicate_source_and_unapproved_rights(self):
        with tempfile.TemporaryDirectory() as directory:
            candidates = make_candidates(Path(directory))
            candidates[1]["sourceUrl"] = candidates[0]["sourceUrl"]
            with self.assertRaisesRegex(AssetGateBlocked, "IMAGE_DUPLICATE_GATE"):
                build_asset_manifest(candidates, requested_subject="DEMOX Rey")

            candidates = make_candidates(Path(directory))
            candidates[0]["rightsStatus"] = "unknown"
            with self.assertRaisesRegex(AssetGateBlocked, "IMAGE_RIGHTS_GATE"):
                build_asset_manifest(candidates, requested_subject="DEMOX Rey")


if __name__ == "__main__":
    unittest.main()
