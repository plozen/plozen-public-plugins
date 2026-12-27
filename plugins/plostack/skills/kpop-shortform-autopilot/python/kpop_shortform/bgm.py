"""Choose local Gemini background music and retain the choice for a run."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import random

from .receipts import default_output_root


DEFAULT_BGM_VOLUME_DB = -24.0
_AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}


@dataclass(frozen=True)
class BgmTrack:
    path: Path
    sha256: str
    volume_db: float = DEFAULT_BGM_VOLUME_DB

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "sha256": self.sha256,
            "volumeDb": self.volume_db,
            "source": "gemini-generated",
        }


def default_bgm_directory() -> Path:
    return default_output_root() / "assets" / "bgm" / "gemini"


def select_bgm(
    *,
    directory: str | Path | None = None,
    file_path: str | Path | None = None,
    selection_path: str | Path | None = None,
    volume_db: float = DEFAULT_BGM_VOLUME_DB,
) -> BgmTrack:
    """Randomly select a real audio file; reuse an unchanged recorded selection."""

    if not math.isfinite(volume_db) or not -60 <= volume_db <= 0:
        raise ValueError("BGM_VOLUME_INVALID: volume must be between -60 and 0 dB")
    pool = Path(directory or default_bgm_directory()).expanduser().resolve()
    if file_path is not None:
        candidates = [Path(file_path).expanduser().resolve()]
        if not candidates[0].is_file() or candidates[0].suffix.lower() not in _AUDIO_SUFFIXES:
            raise ValueError("BGM_FILE_INVALID: select an existing audio file")
    else:
        candidates = sorted(
            path.resolve() for path in pool.iterdir()
            if path.is_file() and path.suffix.lower() in _AUDIO_SUFFIXES
        ) if pool.is_dir() else []
        if not candidates:
            raise ValueError(f"BGM_POOL_EMPTY: add audio files to {pool} or use --no-bgm")

    record = Path(selection_path) if selection_path is not None else None
    selected: Path | None = None
    if record is not None and record.is_file():
        saved = json.loads(record.read_text(encoding="utf-8"))
        previous = Path(str(saved.get("path", "")))
        if previous in candidates and saved.get("sha256") == hashlib.sha256(previous.read_bytes()).hexdigest():
            selected = previous
    selected = selected or random.SystemRandom().choice(candidates)
    track = BgmTrack(selected, hashlib.sha256(selected.read_bytes()).hexdigest(), volume_db)
    if record is not None:
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(track.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return track
