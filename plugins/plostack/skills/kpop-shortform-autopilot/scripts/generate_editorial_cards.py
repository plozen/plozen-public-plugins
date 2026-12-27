#!/usr/bin/env python3
"""Render source-backed, original information cards without generative imagery."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


WIDTH = 1080
HEIGHT = 1920
MINIMUM_COUNT = 8
LAYOUTS = {"timeline", "split", "number", "tracks", "statement", "list"}
ACCENTS = {"cyan": "#66E7F2", "lime": "#C9F15B", "pink": "#FF74B7", "orange": "#FFB26B"}


def _https_url(value: object) -> str:
    url = str(value or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("every source URL must be an HTTPS page URL without credentials")
    return url


def _lines(value: object, *, label: str, minimum: int, maximum: int) -> list[str]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"{label} must contain {minimum} to {maximum} text lines")
    result = [str(line).strip() for line in value]
    if any(not line or len(line) > 46 for line in result):
        raise ValueError(f"{label} lines must contain 1 to 46 characters")
    return result


def _text(x: int, y: int, value: str, *, size: int, color: str, weight: int = 500, spacing: int = 0, anchor: str = "start") -> str:
    return (
        f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" '
        f'font-weight="{weight}" letter-spacing="{spacing}" text-anchor="{anchor}">{escape(value)}</text>'
    )


def _multiline(x: int, y: int, values: list[str], *, size: int, color: str, leading: int, weight: int = 700) -> str:
    spans = "".join(
        f'<tspan x="{x}" dy="{0 if index == 0 else leading}">{escape(line)}</tspan>'
        for index, line in enumerate(values)
    )
    return f'<text y="{y}" fill="{color}" font-size="{size}" font-weight="{weight}">{spans}</text>'


def _card_svg(card: dict[str, Any], slot: int) -> str:
    layout = str(card.get("layout", "statement"))
    if layout not in LAYOUTS:
        raise ValueError(f"unsupported layout on card {slot}: {layout}")
    accent_name = str(card.get("accent", "cyan"))
    if accent_name not in ACCENTS:
        raise ValueError(f"unsupported accent on card {slot}: {accent_name}")
    accent = ACCENTS[accent_name]
    eyebrow = str(card.get("eyebrow", "K-POP BRIEF"))[:34]
    headline = _lines(card.get("headline", ["A2O SOUL · A2O LITE"]), label=f"card {slot} headline", minimum=1, maximum=4)
    body = _lines(card.get("body", ["확인된 사실을 바탕으로 정리했습니다"]), label=f"card {slot} body", minimum=1, maximum=3)
    facts = _lines(card.get("factClaims", []), label=f"card {slot} factClaims", minimum=1, maximum=4)
    footer = str(card.get("sourceLabel", "출처는 게시물 설명에 표기")[:44])

    artwork: list[str] = []
    artwork.append(f'<rect x="76" y="268" width="928" height="2" fill="{accent}" opacity=".58"/>')
    if layout == "timeline":
        artwork.extend([
            f'<path d="M155 624 V1140" stroke="{accent}" stroke-width="5" opacity=".75"/>',
            f'<circle cx="155" cy="690" r="17" fill="{accent}"/>',
            f'<circle cx="155" cy="1040" r="17" fill="{accent}"/>',
            '<rect x="205" y="590" width="730" height="220" rx="28" fill="#182536" stroke="#34465C"/>',
            '<rect x="205" y="940" width="730" height="220" rx="28" fill="#182536" stroke="#34465C"/>',
            _text(250, 670, str(card.get("leftLabel", "10월 12일")), size=43, color=accent, weight=700),
            _multiline(250, 730, _lines(card.get("leftText", headline), label="leftText", minimum=1, maximum=2), size=47, color="#F5F7FB", leading=62),
            _text(250, 1020, str(card.get("rightLabel", "10월 13일")), size=43, color=accent, weight=700),
            _multiline(250, 1080, _lines(card.get("rightText", body), label="rightText", minimum=1, maximum=2), size=47, color="#F5F7FB", leading=62),
        ])
    elif layout == "split":
        panels = card.get("panels")
        if not isinstance(panels, list) or len(panels) != 2:
            raise ValueError(f"card {slot} split layout requires exactly two panels")
        for index, panel in enumerate(panels):
            if not isinstance(panel, dict):
                raise ValueError(f"card {slot} panel must be an object")
            x = 76 + index * 476
            label = str(panel.get("label", ""))[:24]
            value = str(panel.get("value", ""))[:22]
            detail = _lines(panel.get("detail", []), label="panel detail", minimum=1, maximum=2)
            artwork.extend([
                f'<rect x="{x}" y="650" width="440" height="470" rx="32" fill="#182536" stroke="#34465C"/>',
                _text(x + 38, 735, label, size=38, color=accent, weight=700),
                _text(x + 38, 880, value, size=58, color="#F5F7FB", weight=800),
                _multiline(x + 38, 980, detail, size=36, color="#BFCADB", leading=50, weight=500),
            ])
    elif layout == "number":
        number = str(card.get("number", ""))[:14]
        unit = str(card.get("unit", ""))[:18]
        artwork.extend([
            f'<circle cx="540" cy="1005" r="335" fill="#182536" stroke="{accent}" stroke-width="4"/>',
            _text(540, 1005, number, size=205, color="#F5F7FB", weight=800, anchor="middle"),
            _text(540, 1090, unit, size=45, color=accent, weight=700, anchor="middle"),
        ])
    elif layout == "tracks":
        tracks = card.get("tracks")
        if not isinstance(tracks, list) or len(tracks) != 2:
            raise ValueError(f"card {slot} tracks layout requires exactly two tracks")
        for index, track in enumerate(tracks):
            if not isinstance(track, dict):
                raise ValueError(f"card {slot} track must be an object")
            y = 650 + index * 285
            artwork.extend([
                f'<rect x="76" y="{y}" width="928" height="235" rx="30" fill="#182536" stroke="#34465C"/>',
                _text(120, y + 75, str(track.get("group", ""))[:22], size=38, color=accent, weight=700),
                _text(120, y + 157, str(track.get("title", ""))[:26], size=58, color="#F5F7FB", weight=800),
                _text(120, y + 205, str(track.get("note", ""))[:34], size=27, color="#BFCADB", weight=500),
            ])
    elif layout == "list":
        items = _lines(card.get("items", headline + body), label=f"card {slot} items", minimum=2, maximum=4)
        for index, item in enumerate(items):
            y = 700 + index * 125
            artwork.extend([
                f'<circle cx="132" cy="{y - 13}" r="11" fill="{accent}"/>',
                _text(170, y, item, size=40, color="#F5F7FB", weight=600),
                f'<path d="M170 {y + 35} H930" stroke="#34465C" stroke-width="2"/>',
            ])
    else:
        artwork.extend([
            f'<rect x="76" y="650" width="928" height="485" rx="36" fill="#182536" stroke="#34465C"/>',
            f'<rect x="76" y="650" width="10" height="485" rx="5" fill="{accent}"/>',
            _multiline(130, 770, headline, size=67, color="#F5F7FB", leading=84, weight=800),
            _multiline(130, 980, body, size=38, color="#BFCADB", leading=58, weight=500),
        ])

    artwork.extend([
        f'<rect x="76" y="1400" width="928" height="2" fill="#34465C"/>',
        _text(80, 1490, "FACT CHECKED", size=23, color=accent, weight=700, spacing=3),
        _text(80, 1550, footer, size=31, color="#BFCADB", weight=500),
        _text(80, 1790, f"A2O FIELD NOTE  /  {slot + 1:02d}    •    2026.10", size=23, color="#8392A7", weight=500, spacing=1),
        f'<rect x="76" y="1840" width="{928 * (slot + 1) / MINIMUM_COUNT:.0f}" height="8" rx="4" fill="{accent}"/>',
    ])
    content = "\n".join(artwork)
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">
<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#0B111B"/><stop offset="1" stop-color="#111D2B"/></linearGradient><radialGradient id="glow"><stop stop-color="{accent}" stop-opacity=".20"/><stop offset="1" stop-color="{accent}" stop-opacity="0"/></radialGradient></defs>
<rect width="{WIDTH}" height="{HEIGHT}" fill="url(#bg)"/><circle cx="940" cy="250" r="400" fill="url(#glow)"/><g opacity=".18" stroke="#6E8095" stroke-width="1"><path d="M0 320 H1080 M0 1360 H1080"/><path d="M76 0 V1920 M1004 0 V1920"/></g>
<g font-family="Noto Sans CJK KR, Noto Sans, sans-serif">{_text(80, 150, "A2O  /  DEBUT REPORT", size=28, color=accent, weight=700, spacing=3)}{_text(80, 222, eyebrow, size=26, color="#BFCADB", weight=500)}{content}</g>
</svg>'''


def generate(spec_path: Path, output_dir: Path) -> dict[str, Any]:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        raise ValueError("input JSON must be an object")
    subject = str(spec.get("subject", "")).strip()
    cards = spec.get("cards")
    if not subject or not isinstance(cards, list) or len(cards) != MINIMUM_COUNT:
        raise ValueError(f"subject and exactly {MINIMUM_COUNT} cards are required")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to rasterize cards")
    output_dir.mkdir(parents=True, exist_ok=True)
    candidates: list[dict[str, Any]] = []
    for slot, card in enumerate(cards):
        if not isinstance(card, dict):
            raise ValueError(f"card {slot} must be an object")
        source_urls = [_https_url(url) for url in card.get("sourceUrls", [])]
        if not source_urls:
            raise ValueError(f"card {slot} needs at least one evidence source URL")
        fact_claims = _lines(card.get("factClaims"), label=f"card {slot} factClaims", minimum=1, maximum=4)
        svg_path = output_dir / f"card-{slot + 1:02d}.svg"
        png_path = output_dir / f"card-{slot + 1:02d}.png"
        svg_path.write_text(_card_svg(card, slot), encoding="utf-8")
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(svg_path), "-frames:v", "1", str(png_path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        digest = hashlib.sha256(png_path.read_bytes()).hexdigest()
        candidates.append({
            "slot": slot,
            "path": str(png_path.resolve()),
            "sourceUrl": source_urls[0],
            "sourceUrls": source_urls,
            "subject": subject,
            "rightsStatus": "self_created",
            "mediaType": "image",
            "assetKind": "programmatic_info_card",
            "generatedByCode": True,
            "aiGenerated": False,
            "isPlaceholder": False,
            "attribution": "Original code-rendered editorial information card; evidence pages are listed in sourceUrls.",
            "factClaims": fact_claims,
            "width": WIDTH,
            "height": HEIGHT,
            "sha256": digest,
            "generator": "scripts/generate_editorial_cards.py",
        })
    manifest = {"subject": subject, "count": len(candidates), "assets": candidates}
    manifest_path = output_dir.parent / "asset-manifest.generated.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "GENERATED", "assetCount": len(candidates), "manifestPath": str(manifest_path), "assets": candidates}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="JSON card specification")
    parser.add_argument("--output-dir", type=Path, required=True, help="External directory for SVG and PNG outputs")
    args = parser.parse_args(argv)
    try:
        result = generate(args.input, args.output_dir)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        print(json.dumps({"status": "FAILED", "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
