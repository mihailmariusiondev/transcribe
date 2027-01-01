"""XDG-based locations for transcribe (resolved once at import, like the original)."""

from __future__ import annotations

import os
from pathlib import Path

USER_HOME = Path.home()


def _xdg(variable: str, fallback: Path) -> Path:
    """Return the XDG base directory; per the spec, only an absolute value counts."""
    raw = os.environ.get(variable, "")
    return Path(raw) if raw and Path(raw).is_absolute() else fallback


DATA_DIR = _xdg("XDG_DATA_HOME", USER_HOME / ".local" / "share") / "transcribe"
CACHE_DIR = _xdg("XDG_CACHE_HOME", USER_HOME / ".cache") / "transcribe"
STATE_DIR = _xdg("XDG_STATE_HOME", USER_HOME / ".local" / "state") / "transcribe"  # spend ledger: must outlive a cache wipe
CONFIG_FILE = _xdg("XDG_CONFIG_HOME", USER_HOME / ".config") / "transcribe" / "config"


def _read_config() -> dict[str, str]:
    """Optional KEY=VALUE file with non-secret settings; the environment always wins over it."""
    values: dict[str, str] = {}
    try:
        lines = CONFIG_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            values[key.strip()] = value.strip().strip("\"'")
    return values


CONFIG = _read_config()


def setting(name: str) -> str | None:
    return os.environ.get(name, "").strip() or CONFIG.get(name) or None


# Optional dotenv file for GROQ_API_KEY; unset = environment only.
SECRETS_FILE = Path(setting("TRANSCRIBE_ENV_FILE")).expanduser() if setting("TRANSCRIBE_ENV_FILE") else None  # ty: ignore[invalid-argument-type]
