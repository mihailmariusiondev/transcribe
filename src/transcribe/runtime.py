"""Typed process configuration for transcribe: registered env names, secrets file, child env."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING

from transcribe.paths import setting

if TYPE_CHECKING:
    from collections.abc import Mapping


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
_ASSIGNMENT = "="
_ESCAPE = "\\"
_INTERPOLATION = "$"


def _failure(code: str, message: str, recovery: str) -> RuntimeError:
    return RuntimeError(f"{code}: {message}; recovery: {recovery}")


def _value(name: str) -> str | None:
    if name not in _REGISTERED_NAMES:
        msg = "ENVIRONMENT_NAME_UNKNOWN"
        raise _failure(
            msg,
            f"Unregistered environment variable: {name}",
            "Register the variable with its consumer and parser",
        )
    if name in SECRET_NAMES:  # a secret: environment or TRANSCRIBE_ENV_FILE only, never the config file
        value = os.environ.get(name)
        return value if value is not None and value.strip() else None
    return setting(name)


def groq_key_names() -> tuple[str, ...]:
    """Env-var NAMES of the Groq keys to rotate through, in order; default is the single GROQ_API_KEY."""
    raw = optional_text("TRANSCRIBE_GROQ_KEYS") or "GROQ_API_KEY"
    return tuple(dict.fromkeys(n.strip() for n in raw.split(",") if n.strip()))


def gemini_key_names() -> tuple[str, ...]:
    """Env-var NAMES of the Gemini keys to rotate through, in order; default is the single GEMINI_API_KEY."""
    raw = optional_text("TRANSCRIBE_GEMINI_KEYS") or "GEMINI_API_KEY"
    return tuple(dict.fromkeys(n.strip() for n in raw.split(",") if n.strip()))


_GEMINI_DEFAULT_RPM = 5  # the free tier's per-model limit of the big models; the lite ones allow 15
_GEMINI_DEFAULT_MODELS = "gemini-4-hydrogen,gemini-3.8-flash,gemini-3.6-flash"  # one model per audio, in this order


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


def optional_text(name: str) -> str | None:
    return _value(name)


def optional_decimal(
    name: str, default: Decimal, minimum: Decimal | None = None, maximum: Decimal | None = None
) -> Decimal:
    raw = _value(name)
    try:
        value = default if raw is None else Decimal(raw)
    except InvalidOperation as exc:
        msg = "ENVIRONMENT_DECIMAL_INVALID"
        raise _failure(
            msg, f"Environment variable is not a decimal: {name}", f"Set {name} to a finite decimal"
        ) from exc
    if (
        not value.is_finite()
        or (minimum is not None and value < minimum)
        or (maximum is not None and value > maximum)
    ):
        msg = "ENVIRONMENT_RANGE_INVALID"
        raise _failure(
            msg,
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
    key = stripped.split(_ASSIGNMENT, 1)[0].strip() if _ASSIGNMENT in stripped else "<unknown>"
    if stripped.startswith("export "):
        reason = "export is not supported"
    elif _ASSIGNMENT not in stripped:
        reason = "assignment separator is missing"
    elif not _KEY_PATTERN.fullmatch(key):
        reason = "invalid key"
    elif key in seen:
        reason = "duplicate key"
    else:
        reason = None
    value = stripped.split(_ASSIGNMENT, 1)[1].strip() if _ASSIGNMENT in stripped else ""
    if reason is None and (_ESCAPE in value or _INTERPOLATION in value):
        reason = "escapes and interpolation are not supported"
    if reason is None:
        value, reason = _unquote_secret(value)
    if reason is not None:
        code = "SECRETS_FILE_INVALID"
        raise _failure(
            code,
            f"Invalid secrets file assignment at line {lineno}: {reason}",
            "Fix the physical assignment",
        )
    return key, value


def load_secrets_file(path: Path, *, names: tuple[str, ...], override: bool = False) -> None:
    if not names or len(set(names)) != len(names):
        msg = "ENVIRONMENT_NAMES_INVALID"
        raise _failure(
            msg,
            "Secret names must be a non-empty unique tuple",
            "Pass each registered secret name once",
        )
    unknown = [name for name in names if name not in _REGISTERED_NAMES and name not in (*groq_key_names(), *gemini_key_names())]
    if unknown:
        msg = "ENVIRONMENT_NAME_UNKNOWN"
        raise _failure(
            msg,
            f"Unregistered environment variable: {unknown[0]}",
            "Register the variable before loading it",
        )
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
        if value and (override or not os.environ.get(name, "").strip()):
            os.environ[name] = value


def child_environment(
    overrides: Mapping[str, str],
    *,
    allow_names: tuple[str, ...] = (),
    drop_names: tuple[str, ...] = (),
    drop_prefixes: tuple[str, ...] = (),
) -> dict[str, str]:
    for name in (*overrides, *allow_names, *drop_names):
        # Child base names (HOME, LANG, ...) may be dropped even when unregistered;
        # otherwise drop_names cannot alter half the environment this builder emits.
        if name not in _REGISTERED_NAMES and name not in _CHILD_BASE_NAMES:
            msg = "ENVIRONMENT_NAME_UNKNOWN"
            raise _failure(
                msg,
                f"Unregistered child environment name: {name}",
                "Register the child boundary before using it",
            )
    environment = {name: os.environ[name] for name in _CHILD_BASE_NAMES if name in os.environ}
    for name in allow_names:
        if name in os.environ:
            environment[name] = os.environ[name]
    for name in tuple(environment):
        if name in drop_names or any(name.startswith(prefix) for prefix in drop_prefixes):
            environment.pop(name)
    environment.update(overrides)
    return environment
