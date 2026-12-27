"""Local, non-secret publishing preferences. Never read settings from a request."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

CONFIG_DIR = Path.home() / ".config" / "plostack"
_KEYS = {
    "profile", "channel_id", "cta_ko", "cta_en", "comment_ko", "comment_en",
    "output_dir", "runtime_file", "oauth_dir", "legacy_client_file",
}


def load_settings(path: Path = CONFIG_DIR / "shortform.json") -> dict[str, str]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise ValueError("Use a private, user-owned shortform.json (0600)")
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        raise ValueError("Cannot read shortform.json") from None
    if not isinstance(values, dict) or any(
        key not in _KEYS or not isinstance(value, str) for key, value in values.items()
    ):
        raise ValueError("Invalid shortform.json fields")
    return values


SETTINGS = load_settings()


def local_path(key: str, default: Path) -> Path:
    value = SETTINGS.get(key)
    path = Path(value).expanduser() if value else default
    if not path.is_absolute() or path.resolve().is_relative_to(Path(__file__).resolve().parents[4]):
        raise ValueError(f"{key} must point outside the plugin at an absolute path")
    return path
