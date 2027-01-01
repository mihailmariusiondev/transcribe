"""Typed process configuration for transcribe: registered env names, secrets file, child env."""

from __future__ import annotations

import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from transcribe.paths import setting

SECRET_NAMES = ("GROQ_API_KEY", "CLOUDFLARE_WORKERS_AI_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "GEMINI_API_KEY")
_REGISTERED_NAMES = frozenset(
    {
        *SECRET_NAMES,
        "GROQ_MAX_FILE_MB",
        "TRANSCRIBE_PROVIDERS",
        "TRANSCRIBE_GROQ_KEYS",
        "TRANSCRIBE_GEMINI_KEYS",
        "TRANSCRIBE_GEMINI_MODELS",
        "TRANSCRIBE_LANG",
        "TRANSCRIBE_TEXT_DIRS",
        "TRANSCRIBE_LOCAL_CMD",
        "TRANSCRIBE_CF_MAX_FILE_MB",
        "TRANSCRIBE_CF_MONTHLY_CAP_USD",
        "TRANSCRIBE_CF_FREE_NEURONS",
    }
)

_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CHILD_BASE_NAMES = ("HOME", "LANG", "LC_ALL", "PATH", "SHELL", "TERM", "TMPDIR", "TZ")


def _failure(code: str, message: str, recovery: str) -> RuntimeError:
    return RuntimeError(f"{code}: {message}; recovery: {recovery}")


def optional_text(name: str) -> str | None:
    if name not in _REGISTERED_NAMES:
        raise _failure(
            "ENVIRONMENT_NAME_UNKNOWN",
            f"Unregistered environment variable: {name}",
            "Register the variable with its consumer and parser",
        )
    if name in SECRET_NAMES:  # a secret: environment or TRANSCRIBE_ENV_FILE only, never the config file
        value = os.environ.get(name)
        return value if value is not None and value.strip() else None
    return setting(name)


def groq_key_names() -> tuple[str, ...]:
    """Env-var NAMES of the Groq keys to use, in order; default is the single GROQ_API_KEY."""
    raw = optional_text("TRANSCRIBE_GROQ_KEYS") or "GROQ_API_KEY"
    return tuple(dict.fromkeys(n.strip() for n in raw.split(",") if n.strip()))


def gemini_key_names() -> tuple[str, ...]:
    """Env-var NAMES of the Gemini keys to use, in order; default is the single GEMINI_API_KEY."""
    raw = optional_text("TRANSCRIBE_GEMINI_KEYS") or "GEMINI_API_KEY"
    return tuple(dict.fromkeys(n.strip() for n in raw.split(",") if n.strip()))


_GEMINI_DEFAULT_RPM = 5  # the default per-model limit of the big models; the lite ones allow 15
_GEMINI_DEFAULT_MODELS = "gemini-4-hydrogen"  # never another model on its own: TRANSCRIBE_GEMINI_MODELS lists the ones allowed, best first


def gemini_models(only: str | None = None) -> dict[str, int]:
    """Gemini model chain, best first, as {model: requests per minute one key may send it}; TRANSCRIBE_GEMINI_MODELS is ``model[:rpm],...``.

    ``only`` (--model) replaces the chain by that one model, with its configured rpm.
    """
    chain: dict[str, int] = {}
    for item in (optional_text("TRANSCRIBE_GEMINI_MODELS") or _GEMINI_DEFAULT_MODELS).split(","):
        model, _, rpm = item.strip().partition(":")
        if model:
            chain.setdefault(model, int(rpm) if rpm.strip().isdigit() and int(rpm) > 0 else _GEMINI_DEFAULT_RPM)
    if not chain and not only:
        message = "TRANSCRIBE_GEMINI_MODELS names no model"
        raise ValueError(message)
    return {only: chain.get(only, _GEMINI_DEFAULT_RPM)} if only else chain


def optional_decimal(name: str, default: Decimal, minimum: Decimal | None = None) -> Decimal:
    raw = optional_text(name)
    try:
        value = default if raw is None else Decimal(raw)
    except InvalidOperation as exc:
        raise _failure(
            "ENVIRONMENT_DECIMAL_INVALID", f"Environment variable is not a decimal: {name}", f"Set {name} to a finite decimal"
        ) from exc
    if not value.is_finite() or (minimum is not None and value < minimum):
        raise _failure(
            "ENVIRONMENT_RANGE_INVALID",
            f"Environment variable is outside its allowed range: {name}",
            f"Set {name} within the registered range",
        )
    return value


def _unquote_secret(value: str) -> tuple[str, str | None]:
    if value[:1] in {"'", '"'}:
        if len(value) < 2 or value[-1] != value[0]:
            return value, "unmatched or mixed quotes"
        return value[1:-1], None
    if value[-1:] in {"'", '"'}:
        return value, "unmatched or mixed quotes"
    return value, None


def _parse_secret_assignment(stripped: str, *, lineno: int, seen: set[str]) -> tuple[str, str]:
    key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
    if stripped.startswith("export "):
        reason = "export is not supported"
    elif "=" not in stripped:
        reason = "assignment separator is missing"
    elif not _KEY_PATTERN.fullmatch(key):
        reason = "invalid key"
    elif key in seen:
        reason = "duplicate key"
    else:
        reason = None
    value = stripped.split("=", 1)[1].strip() if "=" in stripped else ""
    if reason is None and ("\\" in value or "$" in value):
        reason = "escapes and interpolation are not supported"
    if reason is None:
        value, reason = _unquote_secret(value)
    if reason is not None:
        raise _failure(
            "SECRETS_FILE_INVALID",
            f"Invalid secrets file assignment at line {lineno}: {reason}",
            "Fix the physical assignment",
        )
    return key, value


def load_secrets_file(path: Path, *, names: tuple[str, ...]) -> None:
    if not path.exists():
        return
    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, value = _parse_secret_assignment(stripped, lineno=lineno, seen=set(parsed))
        parsed[key] = value
    for name in names:
        value = parsed.get(name, "")
        if value and not os.environ.get(name, "").strip():
            os.environ[name] = value


def child_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in _CHILD_BASE_NAMES if name in os.environ}
