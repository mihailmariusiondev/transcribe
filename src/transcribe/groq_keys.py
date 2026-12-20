"""Multi-key fallback (Groq, Gemini): which configured keys are usable, and a per-key cool-down kept between runs.

``STATE_DIR/<tool>-keys.json`` (``groq-keys.json``, ``gemini-keys.json``) maps a key's env-var NAME (never its value) to
``{"until": epoch, "reason": ...}``, so separate invocations do not hammer a key that is rate-limited or was refused.
Every function takes ``tool`` (default ``"groq"``). Gemini limits are per key AND model, so its entries are ``NAME:MODEL`` (``model=``).
"""

from __future__ import annotations

import json
import math
import os
import time

from transcribe import paths
from transcribe.durable import atomic_text_write, exclusive_file_lock
from transcribe.runtime import gemini_key_names, groq_key_names


_NAMES = {"groq": groq_key_names, "gemini": gemini_key_names}


def _file(tool: str):
    return paths.STATE_DIR / f"{tool}-keys.json"


def _read(tool: str) -> dict:
    try:
        data = json.loads(_file(tool).read_text())
    except (OSError, ValueError):  # a missing or corrupt file means nothing is cooling
        return {}
    return data if isinstance(data, dict) else {}


def _left(state: dict, name: str) -> int:
    try:
        return max(0, math.ceil(state[name]["until"] - time.time()))
    except (KeyError, TypeError):
        return 0


def _entry(name: str, model: str | None) -> str:
    return f"{name}:{model}" if model else name


def cool(name: str, seconds: int, reason: str, tool: str = "groq", model: str | None = None) -> int:
    """Cool ``name`` (for ``model``) for ``seconds``, never shortening a longer wait; returns the wait now in force."""
    name = _entry(name, model)
    with exclusive_file_lock(_file(tool).with_suffix(".lock"), blocking=True):
        state = _read(tool)
        left = _left(state, name)
        wait = max(left, seconds)
        state[name] = {"until": time.time() + wait, "reason": state[name]["reason"] if left and left >= seconds else reason}  # a longer wait keeps its own reason
        atomic_text_write(_file(tool), json.dumps(state, sort_keys=True))
    return wait


def status(tool: str = "groq", model: str | None = None) -> list[dict]:
    """One row per configured key, in configured order (its state for ``model`` when given); the key value is never read into the row."""
    state = _read(tool)
    rows = []
    for name in _NAMES[tool]():
        wait = _left(state, _entry(name, model))
        rows.append({
            "name": name,
            "present": bool(os.environ.get(name, "").strip()),
            "cooling": wait > 0,
            "reason": state.get(_entry(name, model), {}).get("reason") if wait else None,
            "seconds_left": wait,
        })
    return rows


def usable(tool: str = "groq") -> list[str]:
    return [row["name"] for row in status(tool) if row["present"] and not row["cooling"]]


def wait_left(tool: str = "groq") -> int:
    """0 while any present key is usable, else the seconds until the first one is (0 when no key is set)."""
    rows = [row for row in status(tool) if row["present"]]
    return 0 if any(not row["cooling"] for row in rows) else min((row["seconds_left"] for row in rows), default=0)
