"""Private runtime configuration for the Python K-pop shortform pipeline.

Provider keys deliberately live outside the skill source tree.  This module
accepts a small, literal ``KEY=VALUE`` file at
``~/.config/plostack/shortform/runtime.env`` and environment-variable
overrides.  It never logs, serializes, or returns the raw configuration file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import tempfile
from typing import Iterable, Mapping


from .settings import CONFIG_DIR, local_path

DEFAULT_RUNTIME_CONFIG = local_path("runtime_file", CONFIG_DIR / "shortform" / "runtime.env")
_ENV_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")


class RuntimeConfigError(ValueError):
    """Raised for actionable configuration issues without exposing a secret."""


@dataclass(frozen=True)
class RuntimeCredentials:
    """Internal provider secrets.  Values are intentionally excluded from repr."""

    gemini_api_key: str | None = field(default=None, repr=False)
    google_tts_api_key: str | None = field(default=None, repr=False)
    openai_api_key: str | None = field(default=None, repr=False)
    brave_api_key: str | None = field(default=None, repr=False)
    google_cse_api_key: str | None = field(default=None, repr=False)
    google_cse_cx: str | None = field(default=None, repr=False)

    def configured(self) -> dict[str, bool]:
        """Return presence only; this payload is safe for logs and receipts."""

        return {
            "gemini": bool(self.gemini_api_key),
            "googleTts": bool(self.google_tts_api_key),
            "openai": bool(self.openai_api_key),
            "brave": bool(self.brave_api_key),
            "googleCse": bool(self.google_cse_api_key and self.google_cse_cx),
        }


_PROVIDER_KEYS = {
    "gemini": "KPOP_GEMINI_API_KEY",
    "google-tts": "KPOP_GOOGLE_TTS_API_KEY",
    "openai": "KPOP_OPENAI_API_KEY",
    "brave": "KPOP_BRAVE_API_KEY",
    "google-cse-key": "KPOP_GOOGLE_CSE_API_KEY",
    "google-cse-cx": "KPOP_GOOGLE_CSE_CX",
}


def provider_environment_key(provider: str) -> str:
    try:
        return _PROVIDER_KEYS[provider]
    except KeyError as error:
        choices = ", ".join(sorted(_PROVIDER_KEYS))
        raise RuntimeConfigError(f"unknown provider credential; choose one of: {choices}") from error


def _private_path(path: Path, *, label: str) -> None:
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as error:
        raise RuntimeConfigError(f"cannot inspect {label}") from error
    if mode & 0o077:
        raise RuntimeConfigError(f"{label} must not be accessible by group or others")


def _parse_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    _private_path(path, label="runtime credential file")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise RuntimeConfigError("cannot read runtime credential file") from error
    values: dict[str, str] = {}
    for index, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise RuntimeConfigError(f"runtime credential file has invalid line {index}")
        key, value = line.split("=", 1)
        if not _ENV_KEY.fullmatch(key):
            raise RuntimeConfigError(f"runtime credential file has invalid key on line {index}")
        values[key] = value
    return values


def _value(name: str, file_values: Mapping[str, str], environment: Mapping[str, str]) -> str | None:
    value = environment.get(name, file_values.get(name, "")).strip()
    return value or None


def load_runtime_credentials(
    *,
    path: Path = DEFAULT_RUNTIME_CONFIG,
    environment: Mapping[str, str] | None = None,
    required: Iterable[str] = (),
) -> RuntimeCredentials:
    """Load provider secrets without exposing their values in errors or reprs."""

    file_values = _parse_env(path.expanduser())
    effective_environment = os.environ if environment is None else environment
    credentials = RuntimeCredentials(
        gemini_api_key=_value("KPOP_GEMINI_API_KEY", file_values, effective_environment),
        google_tts_api_key=_value("KPOP_GOOGLE_TTS_API_KEY", file_values, effective_environment),
        openai_api_key=_value("KPOP_OPENAI_API_KEY", file_values, effective_environment),
        brave_api_key=_value("KPOP_BRAVE_API_KEY", file_values, effective_environment),
        google_cse_api_key=_value("KPOP_GOOGLE_CSE_API_KEY", file_values, effective_environment),
        google_cse_cx=_value("KPOP_GOOGLE_CSE_CX", file_values, effective_environment),
    )
    configured = credentials.configured()
    missing = sorted({provider for provider in required if not configured.get(provider, False)})
    unknown = sorted({provider for provider in required if provider not in configured})
    if unknown:
        raise RuntimeConfigError(f"unknown required provider(s): {', '.join(unknown)}")
    if missing:
        raise RuntimeConfigError(f"missing required provider credential(s): {', '.join(missing)}")
    return credentials


def _write_private_env(path: Path, values: Mapping[str, str]) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("# Plostack K-pop shortform runtime credentials. Keep this file private.\n")
            for key in sorted(values):
                handle.write(f"{key}={values[key]}\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def initialize_runtime_config(*, path: Path = DEFAULT_RUNTIME_CONFIG) -> Path:
    """Create an empty private configuration file, never replacing an existing one."""

    path = path.expanduser()
    if path.exists():
        _private_path(path, label="runtime credential file")
        return path
    _write_private_env(path, {})
    return path


def set_runtime_credential(*, provider: str, value: str, path: Path = DEFAULT_RUNTIME_CONFIG) -> Path:
    """Store one secret atomically in the private runtime file."""

    normalized = value.strip()
    if not normalized:
        raise RuntimeConfigError("credential value cannot be empty")
    target = path.expanduser()
    current = _parse_env(target)
    current[provider_environment_key(provider)] = normalized
    _write_private_env(target, current)
    return target
