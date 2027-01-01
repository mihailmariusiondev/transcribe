"""Transcribe local media through a provider chain and extract digital PDFs locally."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import email.utils
import glob
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import defaultdict, deque
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from zoneinfo import ZoneInfo

import pymupdf
import typer
from rich.console import Console

from transcribe import budget, groq_keys, paths
from transcribe.durable import (
    _clean_current_source_markdown,
    atomic_text_write,
    exclusive_file_lock,
)
from transcribe.paths import CACHE_DIR, CONFIG_FILE, DATA_DIR, SECRETS_FILE
from transcribe.response import violations
from transcribe.runtime import (
    SECRET_NAMES,
    child_environment,
    gemini_key_names,
    gemini_models,
    groq_key_names,
    load_secrets_file,
    optional_decimal,
    optional_text,
)

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        Awaitable,
        Callable,
        Generator,
    )

    from openai import AsyncOpenAI

log = logging.getLogger("transcribe")
log.setLevel(logging.INFO)
log.propagate = False
if not log.handlers:  # the tests reload this module
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s[%(process)d] - %(message)s"))
    log.addHandler(_handler)
out = Console()
err = Console(stderr=True)

PROVIDER_GROQ = "groq"
PROVIDER_CF = "cloudflare"
PROVIDER_LOCAL = "local"
PROVIDER_GEMINI = "gemini"
PROVIDER_PDF = "pymupdf"
GROQ_DEFAULT_MODEL = "whisper-large-v3-turbo"
CF_DEFAULT_MODEL = "@cf/openai/whisper-large-v3-turbo"
DEFAULT_PROVIDERS = PROVIDER_GEMINI
_PROVIDER_SECRETS = {PROVIDER_CF: ("CLOUDFLARE_WORKERS_AI_TOKEN", "CLOUDFLARE_ACCOUNT_ID")}  # Groq: groq_key_names(), Gemini: gemini_key_names()
_KEY_BLOCKS = ("rate_limited", "auth", "challenge")  # a Groq answer about this key only: use the next configured key
_CF_API_ROOT = "https://api.cloudflare.com/client/v4"
_CF_FREE_ALLOWANCE_EXHAUSTED = 3036  # Cloudflare error code: the daily free neurons are used up
# Gemini: audio input https://ai.google.dev/gemini-api/docs/audio.md.txt (inline up to 20 MB per request), daily limits reset at
# midnight Pacific https://ai.google.dev/gemini-api/docs/rate-limits.md.txt, retry on 408/429/5xx https://ai.google.dev/gemini-api/docs/troubleshooting.md.txt
_GEMINI_ROOT = "https://generativelanguage.googleapis.com"
_GEMINI_INLINE_MAX = 14 * 1024 * 1024  # base64 adds a third and the whole request may not pass 20 MB
_GEMINI_WHOLE_SECONDS = 3600  # up to this the whole audio goes in one request: a 32 min call gave the same text whole and in pieces (07/12/2026)
_GEMINI_PIECE_SECONDS = 1800  # longer audio goes in consecutive pieces of this length on one model, each told how the one before ended
_GEMINI_MIN_PIECE_SECONDS = 30  # a shorter last piece joins the one before
_GEMINI_ATTEMPTS = 6  # requests one piece may use on one model (next configured key, waits on a 5xx or a lost answer) before that model has failed
_GEMINI_CONTEXT_LINES = 8  # lines of the piece before given to the next one
_GEMINI_TAIL_SECONDS = 120  # sound this long after the last stamp of an answer means the model stopped early: it cannot finish
_retry_clock = time.monotonic  # the retry budget of one piece; tests replace it
_GEMINI_BACKOFF = 10  # first wait after a 5xx or a lost answer, doubling up to 120 s
_GEMINI_MAX_COOL_WAIT = 180  # a longer cool-down of every key makes this model fail: the whole audio restarts on the next one
_SPEAKER = re.compile(r"^([^\W\d_][\w .'-]{0,30}):", re.MULTILINE)  # "Ana:" or "Speaker 1:" at the start of a line
_GEMINI_AUDIO = {  # ffprobe codec name -> (suffix of the stream-copied piece, MIME); any other codec would need a re-encode
    # AAC goes in M4A, never raw (.aac, ADTS): that says no length, and a length guessed from the bit rate loses the end of the audio
    "aac": (".m4a", "audio/mp4"), "mp3": (".mp3", "audio/mpeg"), "opus": (".ogg", "audio/ogg"), "vorbis": (".ogg", "audio/ogg"),
    "flac": (".flac", "audio/flac"), "pcm_s16le": (".wav", "audio/wav"), "pcm_s24le": (".wav", "audio/wav"),
}
_gemini_next: dict[tuple[str, str], float] = {}  # (key name, model) -> monotonic time of its next free request slot
_STAMP = re.compile(r"\[\s*(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)\s*\]")  # [mm:ss] or [h:mm:ss], also spaced; seconds 00-59 so a garbled [19:17:76] is not one
_NON_SPEECH = re.compile(  # the tags the model writes for what is not speech: [MUSIC], [Beep], <noise>, (pitido), (risas)...; a bracket holding other words is speech
    r"\[[A-Z][A-Z _-]*\]|(?i:[\[<(]\s*(?:music|musica|música|noise|silence|laughter|laughs|applause|inaudible|crosstalk|beep|bleep|bip|pitido|tone|tono|cough|tos|sigh|suspiro|ruido|risas|silencio|ininteligible|zgomot|sunet|muzică|muzica|râsete)(?:s|ing)?\s*[\]>)])"
)
_SILENT_PEAK_DB = -50  # a piece whose loudest sample is below this has no speech (digital silence measures -91): it is never sent. Peak, not RMS: a long piece with a few quiet words has a tiny RMS
_PEAK = re.compile(r"max_volume:\s*(-inf|-?[\d.]+) dB")
_GEMINI_PROMPT = (
    "Transcribe this entire recording verbatim, from the first second to the last, in the original language(s) as spoken. "
    "Start a new line at least every 30 seconds with a timestamp [mm:ss]. Do not skip, summarize or translate anything; continue until the audio ends. "
    "When more than one person speaks, start each turn with the speaker's name if it is said, else with a label (Speaker 1, Speaker 2), and keep one label per voice from start to end. "
    "If there is no intelligible speech, output only [00:00]: never invent text for silence, music or noise."
)
_GEMINI_LANGUAGES = " The audio may be Spanish, Romanian or English, or a mix of them, often within the same sentence."  # no detection step


def _gemini_language_hint(language: str | None) -> str:
    """Always the Spanish/Romanian/English sentence; one given language is its main one, a comma list names the speakers' mix (which stopped the model inventing a third language on a real es/ro call)."""
    names = [n.strip() for n in (language or "").split(",") if n.strip()]
    if len(names) < 2:  # noqa: PLR2004
        return _GEMINI_LANGUAGES + (f" The main language is {names[0]}." if names else "")
    return f" Speakers use {', '.join(names[:-1])} and {names[-1]} (ISO codes or names), often mixed in the same sentence."


def _one_language(language: str | None) -> str | None:
    """The single code Groq, Cloudflare and the local engine take; a comma list (mixed speech) is left to their auto-detect."""
    return None if language and "," in language else language
_STT_WINDOW_SECONDS = 180  # bound Worker request latency and local PCM/model memory
AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".m4a", ".wav", ".ogg", ".opus", ".oga", ".flac", ".aac", ".wma", ".amr", ".mpga"}
)
VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".m4v", ".mpeg", ".mpg", ".3gp"}
)
MEDIA_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS
PDF_EXTENSIONS = frozenset({".pdf"})
_PDF_MAGIC = b"%PDF-"
_PDF_MAX_JUNK_RATIO = 0.15
_PDF_REPLACEMENT_CHAR = "�"
_PDF_ALLOWED_CONTROLS = "\n\r\t"
TRANSCRIBABLE_EXTENSIONS = MEDIA_EXTENSIONS | PDF_EXTENSIONS

_SILENCE_END = re.compile(r"silence_end:\s*([0-9.]+)")
_SILENCE_DUR = re.compile(r"silence_duration:\s*([0-9.]+)")
_GROQ_API_ROOT = "https://api.groq.com/openai/v1"
_groq_clients: dict[str, AsyncOpenAI] = {}  # by key env-var name
EXIT_CODES = {
    "0": "ok (or dry run / doctor clean)",
    "1": "local failure: a file failed locally, a dry-run file could not be planned, or doctor found a problem",
    "2": "usage: bad arguments, missing input path, nothing transcribable",
    "3": "auth: the provider answered 401, or no usable key is set; nothing was billed",
    "4": "upstream: drift, the provider rejected the request, or unavailable (connect failed, nothing sent, retryable)",
    "5": "blocked: every key cooling or exhausted Cloudflare budget, nothing sent; retryable false",
    "6": "unconfirmed: an upload was sent and nothing proves that it was refused (a timeout, a lost answer, a 403, 408, 429 or 5xx, Ctrl+C, a local error after it); it may have been billed. Not run again by itself; within the run Gemini may already have asked again, and the next key or provider tried",
}

_MIME_BY_EXTENSION = {
    ".pdf": "application/pdf",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".oga": "audio/ogg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".wma": "audio/x-ms-wma",
    ".amr": "audio/amr",
    ".mpga": "audio/mpeg",
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".webm": "video/webm",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".m4v": "video/mp4",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".3gp": "video/3gpp",
}

_TRANSCRIBE_ERRORS: tuple[type[BaseException], ...] = (
    RuntimeError,
    TimeoutError,
    ValueError,
    OSError,
)

_OK = "ok"
_SKIPPED = "skipped"
_ERROR = "error"

app = typer.Typer(
    name="transcribe",
    help="Audio/video/PDF → text (Google Gemini by default; Cloudflare, Groq or a local engine on request; local PDF extraction).",
    context_settings={"help_option_names": ["-h", "--help"]},
    add_completion=False,
    rich_markup_mode="rich",
)


def _load_secrets() -> None:
    if SECRETS_FILE:
        load_secrets_file(SECRETS_FILE, names=tuple(dict.fromkeys((*SECRET_NAMES, *groq_key_names(), *gemini_key_names()))))


_open_uploads = 0  # uploads of this process that left and nothing proves refused: whatever stops the run now is exit 6 (_failed, _stopped)
_finished_uploads = 0  # those of finished files: an interrupt no longer leaves them in doubt


@contextlib.contextmanager
def _upload() -> Generator[None]:
    """Around one paid request. It stays open unless the ProviderError raised inside says ``billed=False``: nothing left, or a plain refusal."""
    global _open_uploads  # noqa: PLW0603
    run = _RUN.get()
    opened = {} if run is None else run
    _open_uploads += 1
    opened["open"] = opened.get("open", 0) + 1
    try:
        yield
    except ProviderError as exc:
        if exc.billed is False:
            _open_uploads -= 1
            opened["open"] -= 1
        raise


def _get_groq_client(name: str) -> AsyncOpenAI:
    from openai import AsyncOpenAI  # noqa: PLC0415 - construct only when Groq is used

    if name not in _groq_clients:
        _groq_clients[name] = AsyncOpenAI(
            base_url=_GROQ_API_ROOT,
            api_key=os.environ[name].strip(),
            timeout=120.0,
            max_retries=0,  # a replay would upload (and bill) the same audio again
        )
    return _groq_clients[name]


async def _prepare_groq_audio(file_path: str | Path) -> tuple[str, bytes, str]:
    file_path = Path(file_path)
    metadata = await asyncio.to_thread(file_path.stat)
    log.info("Transcribing audio: %s (%.1f KB)", file_path.name, metadata.st_size / 1024)
    return file_path.name, file_path.read_bytes(), "audio/flac"


async def _groq_transcribe_audio(
    file_path: str | Path,
    language: str | None = None,
    model: str = GROQ_DEFAULT_MODEL,
    *,
    prompt: str | None = None,
    timestamps: bool = False,
) -> str:
    from openai import APIError  # noqa: PLC0415 - import only when Groq is selected

    file_arg = await _prepare_groq_audio(file_path)
    fields = _groq_fields(model, language, prompt, timestamps=timestamps)
    # Chosen after preparing the chunk, so a block another chunk hit meanwhile is seen before any upload.
    names = groq_keys.usable()
    if not names:
        row = min((r for r in groq_keys.status() if r["present"]), key=lambda r: r["seconds_left"], default=None)
        if row is None:
            message = f"no Groq key is set: put the names of the keys in TRANSCRIBE_GROQ_KEYS ({', '.join(groq_key_names())})"
            raise ProviderError(message, 3, "auth", billed=False)
        refused = row["reason"] == "refused"
        message = f"every Groq key is cooling ({row['reason']}), next in {row['seconds_left']} s; nothing sent"
        raise ProviderError(message, 3 if refused else 5, "auth" if refused else "rate_limited", billed=False)
    for name in names:
        client = _get_groq_client(name)
        try:
            with _upload():
                try:
                    transcription = await client.audio.transcriptions.create(file=file_arg, **fields)
                    break
                except APIError as exc:
                    raise _provider_error(exc, name) from exc
        except ProviderError as exc:
            if exc.kind not in _KEY_BLOCKS:
                raise
            log.warning("Groq key %s: %s; trying the next key", name, exc.kind)
            error = exc
    else:
        raise error  # every key answered 401/403/429/challenge: the last one's error
    if timestamps:
        return _segments_tsv(transcription)
    if isinstance(transcription, str):
        transcription = {"text": transcription}
    text = _checked_response("transcribe", transcription, billed=True)["text"]
    log.info("Transcription complete: %s chars", len(text))
    return text


def _groq_fields(model: str, language: str | None, prompt: str | None, *, timestamps: bool) -> dict[str, Any]:
    fields = {"model": model, "response_format": "verbose_json" if timestamps else "text"}
    if language:
        fields["language"] = language
    if prompt:
        fields["prompt"] = prompt
    return fields


_RUN: ContextVar[dict[str, Any] | None] = ContextVar("transcribe_run", default=None)  # the debug record being built for the file this task transcribes; None outside a CLI run


def _tried(family: str, model: str) -> None:
    if (run := _RUN.get()) is not None:
        run["models_tried"].append(model)
        run.update(family=family, model=model)


def _note(**fields: Any) -> None:
    if (run := _RUN.get()) is not None:
        run.update(fields)


def _attempt_result(error: BaseException) -> str:
    kind, http = getattr(error, "kind", "error"), getattr(error, "http", None)
    if kind == "rate_limited":
        return "http_429"
    if kind == "write_unverified":  # a 5xx, or no status at all: no answer in time, or the answer was lost
        return f"http_{http}" if http == 503 else "http_5xx" if http else "timeout" if "did not answer" in str(error) else "lost"  # noqa: PLR2004
    return kind


def _attempt(model: str, key: str | None, piece: int | None, started: float, error: BaseException | None = None, usage: Any = None) -> None:
    """One request or provider try into the debug record: its duration, outcome and the token counts Gemini reports (key is the env-var name, never the secret)."""
    if (run := _RUN.get()) is None:
        return
    usage = usage if isinstance(usage, dict) else {}
    run["attempts"].append({
        "model": model, "key": key, "piece": piece, "ms": round((time.monotonic() - started) * 1000),
        "result": "ok" if error is None else _attempt_result(error), "http": 200 if error is None else getattr(error, "http", None),
        "tokens_in": usage.get("promptTokenCount"), "tokens_out": usage.get("candidatesTokenCount"), "tokens_thinking": usage.get("thoughtsTokenCount"),
    })


def _gemini_http(method: str, url: str, headers: dict[str, str], data: bytes | None = None, timeout: float = 300) -> tuple[int, dict[str, str], dict[str, Any]]:
    """One Gemini request; returns status, lower-cased headers and the JSON body ({} when there is none)."""
    request = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310 -- fixed https root
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:  # noqa: S310 -- fixed https root  # nosemgrep: dynamic-urllib-use-detected
            status, got, raw = reply.status, reply.headers, reply.read()
    except urllib.error.HTTPError as exc:
        status, got, raw = exc.code, exc.headers, exc.read()
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    return status, {k.lower(): v for k, v in got.items()}, body if isinstance(body, dict) else {}


def _until_pacific_midnight() -> int:
    """Seconds until midnight Pacific (+5 min), when the daily limits reset: https://ai.google.dev/gemini-api/docs/rate-limits.md.txt"""
    now = datetime.now(ZoneInfo("America/Los_Angeles"))  # shortcut: needs the host's tz database (Linux has it), loaded here so a host without it only loses this branch
    return math.ceil((now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() - now.timestamp()) + 300


def _gemini_cool_seconds(body: dict[str, Any], headers: dict[str, str]) -> int:
    """How long a 429 keeps its key out: until midnight Pacific (+5 min) for a daily limit, else the retryDelay, else Retry-After, else 60 s."""
    if "PerDay" in json.dumps(body):
        return _until_pacific_midnight()
    error = body.get("error")
    failure = error if isinstance(error, dict) else {}
    for detail in failure.get("details") or []:
        with contextlib.suppress(AttributeError, ValueError):
            return math.ceil(float(detail["retryDelay"].removesuffix("s"))) + 1
    return _retry_after(headers, 60) + 1


def _gemini_error(status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> ProviderError:
    error = body.get("error")
    failure = error if isinstance(error, dict) else {}
    detail = _redact(str(failure.get("message") or "no detail"))
    if status in (401, 403) or "API_KEY_INVALID" in json.dumps(failure):  # an invalid key answers 400
        return ProviderError(f"Gemini refused the key (HTTP {status}): {detail}", 3, "auth", billed=None if status == 403 else False, http=status)  # noqa: PLR2004
    if status == 429 or failure.get("status") == "RESOURCE_EXHAUSTED":  # noqa: PLR2004
        return ProviderError(f"Gemini rate limit reached (HTTP {status}): {detail}", 5, "rate_limited", billed=None, wait=_gemini_cool_seconds(body, headers or {}), http=status)
    if not 400 <= status < 500 or status == 408:  # noqa: PLR2004 -- only another 4xx proves that the request was refused
        return ProviderError(f"Gemini answered HTTP {status}: {detail}", 6, "write_unverified", billed=None, http=status)
    if status == 404:  # noqa: PLR2004 -- this model does not exist for this key: skip the pair until the next provider day, the rest of the chain still works
        return ProviderError(f"Gemini model not available for this key (HTTP 404): {detail}", 4, "rejected", billed=False, wait=_until_pacific_midnight(), http=status)
    return ProviderError(f"Gemini rejected the request (HTTP {status}): {detail}", 4, "rejected", billed=False, http=status)


async def _gemini_call(key: str, url: str, data: bytes, timeout: float) -> dict[str, Any]:
    try:
        status, headers, body = await asyncio.to_thread(_gemini_http, "POST", url, {"x-goog-api-key": key, "Content-Type": "application/json"}, data, timeout)
    except (OSError, HTTPException) as exc:  # an answer cut half-way is an HTTPException
        if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
            raise ProviderError(f"Gemini did not answer in {timeout:.0f} s", 6, "write_unverified", billed=None) from exc
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError)):
            raise ProviderError(f"Gemini unreachable, nothing sent ({_redact(str(exc))})", 4, "unavailable", billed=False) from exc
        raise ProviderError(f"request sent, answer lost ({_redact(str(exc))})", 6, "write_unverified", billed=None) from exc
    if status != 200:  # noqa: PLR2004
        raise _gemini_error(status, body, headers)
    return body


def _stamp_seconds(match: re.Match[str]) -> int:
    return int(match[1] or 0) * 3600 + int(match[2]) * 60 + int(match[3])


def _gemini_problem(text: str, finish: str | None, seconds: float) -> str | None:
    """Why ``text`` cannot be trusted as the transcript of ``seconds`` of audio, None when it can (rules of the Grabador app, measured 02/12/2026)."""
    if finish != "STOP":
        return f"finishReason {finish}"
    if not text.strip():
        return "empty"
    stamps = [_stamp_seconds(m) for m in _STAMP.finditer(text)]
    # an early last stamp is accepted: calls often end in a long quiet tail, and the next provider (Whisper) hallucinates on exactly that audio
    if seconds > 90 and not stamps:  # noqa: PLR2004
        return f"no stamps in {seconds:.0f} s"
    if stamps and max(stamps) > seconds + 60:
        return f"stamp {max(stamps)} s past the end of {seconds:.0f} s"
    lines = [t for line in text.splitlines() if (t := "".join(c for c in _STAMP.sub("", line).lower() if c.isalnum() or c == " ").strip())]
    long = [line for line in lines if len(line.split()) > 4]  # noqa: PLR2004
    # three times is a hold message or a menu said by a real call; four in a row, or four times and over 30 % of all lines, is a loop
    for i in range(len(long) - 3):
        if long[i] == long[i + 1] == long[i + 2] == long[i + 3]:
            return f"line repeated: {long[i][:40]}"
    for line in set(long):
        if long.count(line) >= 4 and long.count(line) * 10 > len(lines) * 3:  # noqa: PLR2004
            return f"line repeated: {line[:40]}"
    return None


def _gemini_text(body: dict[str, Any], seconds: float) -> str:
    """The transcript of a generateContent reply (stamps and tags still in), or a ProviderError when the model blocked it or it fails _gemini_problem."""
    candidates = body.get("candidates")
    candidate = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else None
    if candidate is None:
        block = (body.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise ProviderError(f"Gemini blocked the audio ({block})", 4, "incomplete", billed=True)
        raise ProviderError("transcribe: changed provider response field $.candidates", 4, "drift", billed=True)
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")).strip()
    if problem := _gemini_problem(text, candidate.get("finishReason"), seconds):
        raise ProviderError(f"Gemini answer discarded: {problem}", 4, "incomplete", billed=True)
    return text


def _gemini_output(text: str, seconds: float, *, timestamps: bool) -> str:
    """Plain lines without stamps or non-speech tags, or (timestamps) ``start<TAB>end<TAB>text`` rows in seconds from the piece start; words are never touched."""
    rows, now = [], 0
    for line in _NON_SPEECH.sub("", text).splitlines():
        found = _STAMP.search(line)
        now = _stamp_seconds(found) if found else now
        if words := " ".join(_STAMP.sub("", line).split()):
            rows.append((now, words))
    if not timestamps:
        return "\n".join(words for _, words in rows)
    ends = [start for start, _ in rows[1:]] + [seconds]
    return "\n".join(f"{start:.3f}\t{max(end, start):.3f}\t{words}" for (start, words), end in zip(rows, ends, strict=True))


def gemini_windows(duration: float) -> list[tuple[float, float]]:
    """One window up to an hour, else consecutive pieces of 30 min; a last piece under 30 s joins the one before."""
    if duration <= _GEMINI_WHOLE_SECONDS:
        return [(0, duration)]
    count = math.ceil(duration / _GEMINI_PIECE_SECONDS)
    windows: list[tuple[float, float]] = [(i * _GEMINI_PIECE_SECONDS, min((i + 1) * _GEMINI_PIECE_SECONDS, duration)) for i in range(count)]
    if windows[-1][1] - windows[-1][0] < _GEMINI_MIN_PIECE_SECONDS:
        windows[-2:] = [(windows[-2][0], duration)]
    return windows


async def _gemini_codec(source: Path) -> tuple[str, str]:
    """File suffix and MIME of the first audio stream cut as it is; a codec Gemini does not take is refused (the audio is never re-encoded)."""
    command = ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1", str(source)]
    codec = (await _run_ffmpeg(command, 30, "ffprobe"))[0].decode().strip()
    if codec not in _GEMINI_AUDIO:
        raise ProviderError(f"audio codec {codec!r} cannot be sent to Gemini without re-encoding; nothing sent", 4, "rejected", billed=False)
    return _GEMINI_AUDIO[codec]


async def _ffmpeg_file(arguments: list[str], suffix: str, prefix: str, time_limit: float, label: str) -> Path:
    """What ffmpeg makes of ``arguments``, in a temporary file that is gone when it fails."""
    descriptor, temporary = tempfile.mkstemp(suffix=suffix, prefix=prefix)
    os.close(descriptor)
    output = Path(temporary)
    try:
        await _run_ffmpeg(["ffmpeg", "-y", *arguments, str(output)], time_limit=time_limit, label=label)
    except BaseException:
        await asyncio.to_thread(output.unlink, missing_ok=True)
        raise
    return output


async def _cut_copy(source: Path, start: float, end: float, suffix: str) -> Path:
    """One piece of the first audio stream, stream-copied (no gain, filter, resample or re-encode)."""
    arguments = ["-ss", f"{start:.3f}", "-i", str(source), "-t", f"{end - start:.3f}", "-map", "0:a:0", "-vn", "-c:a", "copy"]
    return await _ffmpeg_file(arguments, suffix, "piece_", 300, "piece cut")


async def _gemini_slot(models: dict[str, int]) -> tuple[str, str]:
    """(key name, model) of the best model with a usable key, on the key whose next slot for it comes first, the slot reserved; a short cool-down of every pair is waited out."""
    while True:
        live = {m: [r for r in groq_keys.status("gemini", m) if r["present"] and r["reason"] != "refused"] for m in models}
        if not any(live.values()):
            raise ProviderError(f"no usable Gemini key: none set or all refused ({', '.join(gemini_key_names())}); nothing sent", 3, "auth", billed=False)
        for model, rpm in models.items():
            ready = [r["name"] for r in live[model] if not r["cooling"]]
            if ready:
                name = min(ready, key=lambda n: _gemini_next.get((n, model), 0.0))
                now = time.monotonic()
                at = max(now, _gemini_next.get((name, model), 0.0))
                _gemini_next[name, model] = at + 60 / rpm  # shortcut: spacing is per process, a 429 moves to the next key when two runs overlap
                await asyncio.sleep(at - now)
                return name, model
        soon = min(r["seconds_left"] for rows in live.values() for r in rows)
        if soon > _GEMINI_MAX_COOL_WAIT:
            raise ProviderError(f"every Gemini key is cooling on {', '.join(models)}, next in {soon} s; nothing sent", 5, "rate_limited", billed=False)
        await asyncio.sleep(soon)


async def _is_silent(path: Path) -> bool:
    """True when the loudest sample of the decoded audio is below ``_SILENT_PEAK_DB``; an unreadable measurement counts as sound (the piece is sent)."""
    _, stderr = await _run_ffmpeg(["ffmpeg", "-nostdin", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"], time_limit=300, label="volumedetect")
    found = _PEAK.search(stderr.decode(errors="replace"))
    return bool(found) and float(found[1]) < _SILENT_PEAK_DB


async def _gemini_ask(model: str, rpm: int, url: str, payload: bytes, seconds: float, give_up: float, piece: int = 0) -> str:
    """One piece of ``seconds`` through ``model`` and no other: the transcript with stamps and tags still in. A 429 cools that key for that model and the next key serves, a refused key is retired for that model,
    a 404 cools the pair until midnight Pacific; a 5xx, a lost answer or no answer in time waits (10 s, doubling) and asks again. Raises when this model cannot finish: every key cooling, an answer that cannot be trusted, a rejected request, too many tries."""
    timeout = min(1800, max(60, 2 * seconds))  # shortcut: a guess from the measurements (100-230 s for 600 s on a saturated big model, 23 s for 32 min on a small one); a short note fails fast so its caller's own limit (900 s for the Telegram bot) holds
    tries = 0
    while True:
        if _retry_clock() >= give_up:
            raise ProviderError("Gemini time budget used up; nothing more sent", 4, "unavailable", billed=False)
        name, _ = await _gemini_slot({model: rpm})
        started, usage = time.monotonic(), None
        try:
            with _upload():
                body = await _gemini_call(os.environ[name].strip(), url, payload, timeout)
            usage = body.get("usageMetadata")
            text = _gemini_text(body, seconds)
            _attempt(model, name, piece, started, usage=usage)
            return text
        except ProviderError as exc:
            _attempt(model, name, piece, started, exc, usage)
            tries += 1
            if exc.kind == "rate_limited":
                log.warning("Gemini key %s, %s: rate-limited, cooled %d s; trying the next key", name, model, groq_keys.cool(name, exc.wait or 60, "rate_limited", "gemini", model))
            elif exc.kind == "auth":
                log.warning("Gemini key %s refused on %s: retired for a day", name, model)
                groq_keys.cool(name, 86400, "refused", "gemini", model)
            elif exc.kind == "rejected" and exc.wait:
                log.warning("Gemini key %s, %s: not available, cooled until midnight Pacific; trying the next key", name, model)
                groq_keys.cool(name, exc.wait, "missing", "gemini", model)
            elif exc.kind in ("write_unverified", "unavailable"):
                log.warning("Gemini %s: %s; asking again", model, exc)
                await asyncio.sleep(min(120, _GEMINI_BACKOFF * 2 ** (tries - 1)))
            else:
                raise
            if tries >= _GEMINI_ATTEMPTS or _retry_clock() >= give_up:
                raise


def _gemini_prompt(options: TranscribeOptions, before: str, speakers: list[str]) -> str:
    """The prompt of one request; ``before`` is the end of the piece before (empty for the first)."""
    prompt = _GEMINI_PROMPT + _gemini_language_hint(options.language) + (f" Names and terms that may appear: {options.prompt}." if options.prompt else "")
    if not before:
        return prompt
    return f"{prompt} This is the next part of the same recording, starting at 00:00. Speakers so far: {', '.join(speakers) or 'none named'}; keep their names. The part before it ended with these lines, which you must not repeat:\n{before}"


async def _gemini_model_run(source: Path, model: str, rpm: int, codec: tuple[str, str], windows: list[tuple[float, float]], options: TranscribeOptions, give_up: float) -> str:
    """The whole recording on ``model`` alone: one request when there is one window, else the windows in order, each told the last lines and speaker names of the one before. A piece too big for an inline request is halved."""
    pending, parts, before, speakers = list(windows), [], "", []
    url = f"{_GEMINI_ROOT}/v1beta/models/{model}:generateContent"
    while pending:
        start, end = pending.pop(0)
        piece = await _cut_copy(source, start, end, codec[0])
        try:
            if await _is_silent(piece):
                log.info("Gemini piece %.0f-%.0f s is silent: nothing sent", start, end)
                continue  # no text: the Whisper engines and Gemini all invent sentences for silence
            audio = await asyncio.to_thread(piece.read_bytes)
        finally:
            await asyncio.to_thread(piece.unlink, missing_ok=True)
        if len(audio) > _GEMINI_INLINE_MAX:  # shortcut: no Files API, a piece this big (a video's audio, lossless) is halved
            if end - start < 2 * _GEMINI_MIN_PIECE_SECONDS:
                raise ProviderError(f"piece {start:.0f}-{end:.0f} s is {len(audio) // 2**20} MB, too large for an inline request; nothing sent", 4, "rejected", billed=False)
            pending[:0] = [(start, (start + end) / 2), ((start + end) / 2, end)]
            continue
        payload = json.dumps({
            "contents": [{"parts": [{"inline_data": {"mime_type": codec[1], "data": base64.b64encode(audio).decode()}}, {"text": _gemini_prompt(options, before, speakers)}]}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 65536},
        }).encode()
        text = await _gemini_ask(model, rpm, url, payload, end - start, give_up, len(parts))
        await _gemini_covers(source, codec[0], start, end, text)
        plain = _gemini_output(text, end - start, timestamps=False)
        before, speakers = "\n".join(plain.splitlines()[-_GEMINI_CONTEXT_LINES:]), list(dict.fromkeys([*speakers, *_SPEAKER.findall(plain)]))[:8]
        out = _gemini_output(text, end - start, timestamps=options.timestamps)
        parts.append(_shift_tsv(out, start) if options.timestamps else out)
    return "\n".join(part.strip() for part in parts if part.strip())


async def _gemini_covers(source: Path, suffix: str, start: float, end: float, text: str) -> None:
    """The answer must reach the end of the piece: sound more than 2 min after its last stamp means the model stopped early (a silent tail is a quiet end of a call)."""
    last = max((_stamp_seconds(m) for m in _STAMP.finditer(text)), default=0)
    if end - start - last <= _GEMINI_TAIL_SECONDS:
        return
    tail = await _cut_copy(source, start + last, end, suffix)
    try:
        silent = await _is_silent(tail)
    finally:
        await asyncio.to_thread(tail.unlink, missing_ok=True)
    if not silent:
        if (run := _RUN.get()) is not None and run["attempts"]:
            run["attempts"][-1]["result"] = "incomplete"  # the request itself was answered; the answer was not enough
        raise ProviderError(f"Gemini answer discarded: stops at {last} s of {end - start:.0f} s with sound after it", 4, "incomplete", billed=True)


async def _gemini_run(source: Path, get_flac: Callable[[], Awaitable[Path]], options: TranscribeOptions) -> tuple[str, str, str]:
    """Text, provider and model: the whole recording on the best Gemini model; a model that cannot finish is dropped and the WHOLE recording restarts on the next, so one output never mixes models."""
    if not any(row["present"] for row in groq_keys.status("gemini")):
        raise ProviderError(f"no Gemini key is set: put the names of the keys in TRANSCRIBE_GEMINI_KEYS ({', '.join(gemini_key_names())}); nothing sent", 3, "auth", billed=False)
    try:
        codec = await _gemini_codec(source)
    except ProviderError:  # a codec Gemini does not take: the lossless FLAC the other engines use
        source, codec = await get_flac(), (".flac", "audio/flac")
    if codec[0] != ".m4a":
        return await _gemini_whole(source, codec, options)
    # the whole audio in M4A first: a raw .aac source has no length either, and the pieces would be cut at a guessed one
    try:
        whole = await _ffmpeg_file(["-i", str(source), "-map", "0:a:0", "-vn", "-c:a", "copy"], codec[0], "whole_", 300, "AAC into M4A")
    except (RuntimeError, TimeoutError):  # damaged frames cannot be copied: they can still be decoded
        return await _gemini_whole(await get_flac(), (".flac", "audio/flac"), options)
    try:
        return await _gemini_whole(whole, codec, options)
    finally:
        await asyncio.to_thread(whole.unlink, missing_ok=True)


async def _gemini_whole(source: Path, codec: tuple[str, str], options: TranscribeOptions) -> tuple[str, str, str]:
    """:func:`_gemini_run` once ``source`` is something whose length can be read."""
    seconds = await get_duration(source)
    _note(audio_s=round(seconds, 2))
    windows = gemini_windows(seconds)
    give_up = _retry_clock() + 240 + 2 * windows[-1][1]  # one budget for the whole recording, all models together: a short note must end inside its caller's limit
    failures: list[str] = []
    for model, rpm in gemini_models(options.model).items():
        if failures and _retry_clock() >= give_up:
            break  # no time left to restart the whole audio on another model
        _tried(PROVIDER_GEMINI, model)
        try:
            return await _gemini_model_run(source, model, rpm, codec, windows, options, give_up), PROVIDER_GEMINI, model
        except ProviderError as exc:
            failures.append(f"{model}: {exc}")
            log.warning("Gemini %s cannot finish this recording: %s", model, exc)
            last = exc
    last.args = (" | ".join(failures),)  # one message names every model that failed
    raise last


def _repeat(words: list[str]) -> tuple[int, int] | None:
    """First and last word to drop where five words (or one, over and over) come four times in a row, so that one copy stays."""
    for size in range(5, 41):
        run = 0
        for i in range(size, len(words)):
            run = run + 1 if words[i] == words[i - size] else 0
            if run >= 3 * size:
                start, end = i - run - size + 1, i
                while end + 1 < len(words) and words[end + 1] == words[end + 1 - size]:
                    end += 1
                period = next(p for p in range(1, size + 1) if all(words[k] == words[k - p] for k in range(start + p, end + 1)))
                return start + period, start + (end - start + 1) // period * period - 1
    return None


def _unloop(text: str) -> str:
    """``text`` with every such repeat cut to one copy: an engine repeating itself, not something somebody says."""
    while True:
        spans = list(re.finditer(r"\w+", re.sub(r"(?m)^[\d.]+\t[\d.]+\t", lambda stamp: " " * len(stamp[0]), text)))
        if not (found := _repeat([span[0].lower() for span in spans])):
            return text
        text = text[: spans[found[0] - 1].end()] + text[spans[found[1]].end() :]


_local_gate = asyncio.Semaphore(1)  # one local engine at a time per run: each instance holds a model of about 1.4 GB


def _cf_credentials() -> tuple[str, str] | None:
    token, account = optional_text("CLOUDFLARE_WORKERS_AI_TOKEN"), optional_text("CLOUDFLARE_ACCOUNT_ID")
    return (token, account) if token and account else None


def _cf_budget() -> tuple[float, float]:
    cap = optional_decimal("TRANSCRIBE_CF_MONTHLY_CAP_USD", Decimal(1), minimum=Decimal(0))
    free = optional_decimal("TRANSCRIBE_CF_FREE_NEURONS", Decimal(10000), minimum=Decimal(0))
    return float(cap), float(free)


def _cf_post(model: str, payload: dict[str, Any], credentials: tuple[str, str]) -> tuple[int, dict[str, Any]]:
    token, account = credentials
    request = urllib.request.Request(  # noqa: S310 -- fixed https root
        f"{_CF_API_ROOT}/accounts/{account}/ai/run/{model}",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=600) as reply:  # noqa: S310 -- fixed https root  # nosemgrep: dynamic-urllib-use-detected
            body = json.load(reply)
            return reply.status, body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as exc:
        try:
            body = json.load(exc)
            return exc.code, body if isinstance(body, dict) else {}
        except ValueError:
            return exc.code, {}


def _cf_error(status: int, reply: dict[str, Any], day: str, estimate: float) -> ProviderError:
    errors = [e for e in reply.get("errors") or [] if isinstance(e, dict)]
    detail = _redact("; ".join(str(e.get("message")) for e in errors) or "no detail")
    blocked = any(e.get("code") == _CF_FREE_ALLOWANCE_EXHAUSTED for e in errors)
    if blocked or 400 <= status < 500 and status not in (403, 408, 429):  # what may have been billed stays in the ledger, or the cap can be passed
        budget.adjust(day, -estimate, blocked=blocked)
    if blocked:
        return ProviderError(f"Cloudflare free allowance used up: {detail}", 5, "rate_limited", billed=False)
    if status in (401, 403):
        return ProviderError(f"Cloudflare refused the token (HTTP {status}): {detail}", 3, "auth", billed=None if status == 403 else False)  # noqa: PLR2004
    if status == 429:  # noqa: PLR2004
        return ProviderError(f"Cloudflare rate limit (HTTP 429): {detail}", 5, "rate_limited", billed=None)
    if not 400 <= status < 500 or status == 408:  # noqa: PLR2004 -- only another 4xx proves that the request was refused, an error inside a 200 does not
        return ProviderError(f"upload sent, answer lost ({detail}); it may have been billed, not retried", 6, "write_unverified", billed=None)
    return ProviderError(f"Cloudflare rejected the request (HTTP {status}): {detail}", 4, "rejected", billed=False)


async def _cf_transcribe_audio(
    flac: Path, language: str | None, model: str, *, prompt: str | None, timestamps: bool, vad: bool
) -> str:
    credentials = _cf_credentials()
    if credentials is None:
        message = "Cloudflare credentials missing (CLOUDFLARE_WORKERS_AI_TOKEN, CLOUDFLARE_ACCOUNT_ID); nothing sent"
        raise ProviderError(message, 3, "auth", billed=False)
    seconds = await get_duration(flac)
    cap, free = _cf_budget()
    payload: dict[str, Any] = {"audio": base64.b64encode(await asyncio.to_thread(flac.read_bytes)).decode()}
    if language:
        payload["language"] = language
    if prompt:
        payload["initial_prompt"] = prompt
    if vad:
        payload["vad_filter"] = True
    estimate = budget.estimate_neurons(seconds)
    day = await asyncio.to_thread(budget.reserve, estimate, cap_usd=cap, free=free)
    if day is None:
        raise _cf_budget_error(seconds, cap)
    with _upload():
        try:
            status, reply = await asyncio.to_thread(_cf_post, model, payload, credentials)
        except (OSError, HTTPException) as exc:  # an answer cut half-way is an HTTPException
            if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError)):
                budget.adjust(day, -estimate)
                raise ProviderError(f"Cloudflare unreachable, nothing sent ({_redact(str(exc))})", 4, "unavailable", billed=False) from exc
            raise ProviderError(f"upload sent, answer lost ({_redact(str(exc))}); it may have been billed, not retried", 6, "write_unverified", billed=None) from exc
        if status != 200 or reply.get("success") is not True:  # noqa: PLR2004
            raise _cf_error(status, reply, day, estimate)
    result = reply.get("result")
    usage = result.get("usage") if isinstance(result, dict) else None
    neurons = usage.get("neurons") if isinstance(usage, dict) else None
    if type(neurons) in (int, float) and math.isfinite(neurons) and neurons >= 0:  # ty: ignore[invalid-argument-type, unsupported-operator] -- type() already says int or float
        budget.adjust(day, neurons - estimate)  # ty: ignore[unsupported-operator]
    if timestamps:
        return _segments_tsv(result)
    return _checked_response("transcribe", result, billed=True)["text"].strip()


def _cf_budget_error(seconds: float, cap: float) -> ProviderError:
    message = f"Cloudflare budget: {seconds:.0f} s would pass the free allowance or the {cap} USD monthly cap"
    return ProviderError(message, 5, "budget", billed=False)


async def _local_transcribe_audio(flac: Path, language: str | None, *, timestamps: bool) -> str:
    template = optional_text("TRANSCRIBE_LOCAL_CMD")
    if not template:
        message = "TRANSCRIBE_LOCAL_CMD is not set: no local engine to run"
        raise RuntimeError(message)
    if timestamps:
        message = "the local provider returns plain text only; --timestamps needs cloudflare or groq"
        raise RuntimeError(message)
    seconds = await get_duration(flac)
    with tempfile.TemporaryDirectory(prefix="transcribe_local_") as directory:
        result = Path(directory) / "out.txt"
        values = {"{input}": str(flac), "{output}": str(result), "{language}": language or ""}

        def fill(token: str) -> str:
            for name, value in values.items():
                token = token.replace(name, value)
            return token

        # no shell: the template is split like a shell line, placeholders are filled per word, empty words dropped
        argv = [word for word in map(fill, shlex.split(template)) if word]
        async with _local_gate:
            process = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=child_environment()
            )
            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=2 * seconds + 120)
            except TimeoutError:
                process.kill()
                await process.wait()
                message = f"local engine timed out after {2 * seconds + 120:.0f} s"
                raise TimeoutError(message) from None
        if process.returncode != 0:
            message = f"local engine failed (exit {process.returncode}): {stderr.decode(errors='replace')[-300:].strip()}"
            raise RuntimeError(message)
        # a long audio comes as very long lines: a break after the first sentence end past 400 characters, no word touched
        text = re.sub(r"([^\n]{400,}?[.?!…]) +", r"\1\n\n", result.read_text(encoding="utf-8").strip())  # a missing file is an OSError, reported as a local failure
        for missing in re.findall(r"(?m)^warning: (.*few or no words.*)$", stderr.decode(errors="replace")):  # the engine heard speech it could not write
            log.warning("local engine: %s", missing)
            text = f"{text}\n[falta texto: {missing.strip()}]".strip()
        return text


# shortcut: timed text travels through the chunk pipeline as "start<TAB>end<TAB>text" lines (seconds), so the str-based
# chunking and joining stay untouched; upgrade to a segment type if more timed formats appear.
def _segments_tsv(transcription: Any) -> str:
    segments = _checked_response("transcribe --timestamps", transcription, billed=True)["segments"]
    return "\n".join(
        f"{seg['start']:.3f}\t{seg['end']:.3f}\t{' '.join(seg['text'].split())}"
        for seg in segments
        if seg["text"].strip()
    )


def _shift_tsv(text: str, offset: float) -> str:
    rows = (line.split("\t", 2) for line in text.splitlines() if line.strip())
    return "\n".join(f"{float(a) + offset:.3f}\t{float(b) + offset:.3f}\t{t}" for a, b, t in rows)


def _clock(seconds: float, sep: str = ".") -> str:
    ms = round(seconds * 1000)
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d}{sep}{ms % 1000:03d}"


def timed_markdown(tsv: str) -> str:
    rows = [line.split("\t", 2) for line in tsv.splitlines() if line.strip()]
    return "\n".join(f"[{_clock(float(a))[:8]}] {t}" for a, _, t in rows)


def srt(tsv: str) -> str:
    rows = [line.split("\t", 2) for line in tsv.splitlines() if line.strip()]
    return "\n".join(
        f"{n}\n{_clock(float(a), ',')} --> {_clock(float(b), ',')}\n{t}\n" for n, (a, b, t) in enumerate(rows, 1)
    )


class ProviderError(RuntimeError):
    """A provider's answer mapped onto the exit table; billed=None means the upload may have been charged."""

    def __init__(self, message: str, exit_code: int, kind: str, billed: bool | None, wait: int = 0, http: int | None = None) -> None:
        super().__init__(message)
        self.exit_code, self.kind, self.billed, self.wait, self.http = exit_code, kind, billed, wait, http  # wait: cool-down of a 429's key, seconds; http: the status that caused it


def _checked_response(command: str, value: Any, *, billed: bool) -> dict[str, Any]:
    if callable(getattr(value, "model_dump", None)):
        value = value.model_dump(exclude_unset=True, warnings=False)
    for field, required in violations(command, value):
        message = f"{command}: changed provider response field {field}"
        if required:
            raise ProviderError(message, 4, "drift", billed)
        log.warning("%s (optional field ignored)", message)
    return value


def _retry_after(headers: Any, default: int) -> int:
    value = (headers.get("retry-after") or "").strip() if headers is not None else ""
    with contextlib.suppress(ValueError, OverflowError):
        return max(0, math.ceil(float(value)))  # shortcut: the x-ratelimit-reset-* duration headers are not read, retry-after is
    try:
        return max(0, int(email.utils.parsedate_to_datetime(value).timestamp() - time.time()))
    except (TypeError, ValueError, IndexError):
        return default


_SECRET_RX = re.compile(
    r"(?i)\b(?:gsk|sk|xai)[-_][A-Za-z0-9_-]{8,}|\bAIza[A-Za-z0-9_-]{20,}|bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|((?:api[_-]?key|token|authorization|secret|password)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)[^\s\"',}]+"
)


def _redact(text: str) -> str:
    """Provider text can echo the key or a token: drop the configured key and anything token-shaped."""
    for name in (*groq_key_names(), *gemini_key_names(), "CLOUDFLARE_WORKERS_AI_TOKEN"):
        key = os.environ.get(name, "").strip()
        if key:
            text = text.replace(key, "[redacted]")
    return _SECRET_RX.sub(lambda m: (m.group(1) or "") + "[redacted]", text)


def _provider_error(exc: Exception, key: str) -> ProviderError:
    """Map a Groq failure of the key named ``key`` onto the exit table; a 401/403/429/challenge cools that key."""
    import httpx2  # noqa: PLC0415
    from openai import APIConnectionError, APIStatusError  # noqa: PLC0415

    status = exc.status_code if isinstance(exc, APIStatusError) else None
    detail = _redact(str(exc))
    response = exc.response if isinstance(exc, APIStatusError) else None
    headers = response.headers if response is not None else {}
    challenge = headers.get("cf-mitigated", "").lower() == "challenge"
    restricted = status == 400 and "organization_restricted" in detail  # noqa: PLR2004 -- Groq answers 400 for an organization it cut off
    if challenge or restricted or status in (401, 403, 429):
        # a 401 or a 403 refusal (not a challenge) does not heal by itself, so it waits an hour, a restricted organization a day; the rest wait the provider's Retry-After, else a minute
        refused = status == 401 or (status == 403 and not challenge)  # noqa: PLR2004
        wait = groq_keys.cool(key, 86400 if restricted else _retry_after(headers, 3600 if refused else 60), "rate_limited" if status == 429 else "refused")  # noqa: PLR2004
    if challenge:
        error = ProviderError("Groq returned an HTTP challenge; request halted", 5, "challenge", billed=None)
    elif restricted or status in (401, 403):
        error = ProviderError(f"Groq refused the key (HTTP {status}): {detail}", 3, "auth", billed=None if status == 403 else False)  # noqa: PLR2004
    elif status == 429:  # noqa: PLR2004
        error = ProviderError(f"Groq rate limit (HTTP 429), cool-down {wait} s: {detail}", 5, "rate_limited", billed=None)
    elif isinstance(exc, APIConnectionError) and isinstance(exc.__cause__, (httpx2.ConnectError, httpx2.ConnectTimeout)):
        # DNS/TCP/TLS connect failed: no request byte left this machine, so nothing can be billed
        return ProviderError(f"Groq unreachable, nothing sent ({detail})", 4, "unavailable", billed=False)
    elif not 400 <= (status or 0) < 500 or status == 408:  # noqa: PLR2004 -- no answer, or one that is no plain refusal
        return ProviderError(f"upload sent, answer lost ({detail}); it may have been billed, not retried", 6, "write_unverified", billed=None)
    else:
        return ProviderError(f"Groq rejected the request (HTTP {status}): {detail}", 4, "rejected", billed=False)
    return error


def output_id(path: str | Path, digest: str) -> str:
    return f"{Path(path).stem}__{digest[:12]}"


@dataclass(frozen=True)
class TranscribeOptions:
    language: str | None = None
    prompt: str | None = None
    model: str | None = None  # explicit --model (needs a single provider); None = each provider's default
    timestamps: bool = False  # provider segments -> timed .md lines plus a sibling .srt
    output_name: str | None = None  # `-o FILE.md` with one source: this name instead of <stem>__<sha256-12>.md
    providers: tuple[str, ...] = (PROVIDER_GEMINI,)  # the chain, tried in order; each member restarts the whole recording
    provider: str = PROVIDER_CF  # the chain member being tried (set per attempt)
    vad: bool = False
    allow_empty: bool = False  # --allow-empty: a recording without speech is a result (nothing written), not an error


def _chain(raw: str | None) -> tuple[str, ...]:
    """The ordered providers: ``raw`` (--provider) or TRANSCRIBE_PROVIDERS as the operator wrote it, else Gemini alone: no other engine steps in on its own."""
    default = DEFAULT_PROVIDERS
    names = tuple(n.strip() for n in (raw or optional_text("TRANSCRIBE_PROVIDERS") or default).split(",") if n.strip())
    unknown = [n for n in names if n not in (PROVIDER_CF, PROVIDER_LOCAL, PROVIDER_GROQ, PROVIDER_GEMINI)]
    if unknown or not names or len(set(names)) != len(names):
        message = f"provider list {raw or default!r} must name each of cloudflare, local, groq, gemini at most once"
        raise ValueError(message)
    return names


def _model_of(options: TranscribeOptions) -> str:
    return options.model or {PROVIDER_GROQ: GROQ_DEFAULT_MODEL, PROVIDER_CF: CF_DEFAULT_MODEL, PROVIDER_GEMINI: ",".join(gemini_models())}.get(options.provider, "local-command")


def _max_bytes(provider: str = PROVIDER_GROQ) -> int:
    if provider == PROVIDER_LOCAL:
        return 2**62  # local windows are duration-limited
    name, default = ("TRANSCRIBE_CF_MAX_FILE_MB", 20) if provider == PROVIDER_CF else ("GROQ_MAX_FILE_MB", 24)
    return int(optional_decimal(name, Decimal(default), minimum=Decimal(1)) * 1024 * 1024)


async def _run_ffmpeg(command: list[str], time_limit: float, label: str) -> tuple[bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_environment(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=time_limit)
    except TimeoutError:
        process.kill()
        await process.wait()
        message = f"{label} timed out after {time_limit}s"
        raise TimeoutError(message) from None
    if process.returncode != 0:
        message = f"{label} failed: {stderr.decode() if stderr else 'unknown error'}"
        raise RuntimeError(message)
    return stdout or b"", stderr or b""


async def get_duration(file_path: str | Path, request_timeout: int = 30) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(file_path),
    ]
    stdout, _ = await _run_ffmpeg(command, request_timeout, "ffprobe")
    return float(stdout.decode().strip())


async def _to_flac(source: Path) -> Path:
    output = await _ffmpeg_file(["-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "flac"], ".flac", "transcribe_", 600, "FLAC transcode")
    metadata = await asyncio.to_thread(output.stat)
    log.info("[CORE] %s → FLAC 16k mono (%.1f MB)", source.name, metadata.st_size / 1024 / 1024)
    return output


async def _detect_silences(path: Path) -> list[float]:
    command = [
        "ffmpeg",
        "-i",
        str(path),
        "-af",
        "silencedetect=noise=-30dB:d=0.5",
        "-f",
        "null",
        "-",
    ]
    _, stderr = await _run_ffmpeg(command, time_limit=300, label="silencedetect")
    midpoints: list[float] = []
    for line in stderr.decode().splitlines():
        end = _SILENCE_END.search(line)
        duration = _SILENCE_DUR.search(line)
        if end and duration:
            midpoints.append(float(end.group(1)) - float(duration.group(1)) / 2)
    return midpoints


def chunk_windows(
    duration: float, silences: list[float], target_sec: float
) -> list[tuple[float, float]]:
    if duration <= target_sec:
        return [(0.0, duration)]
    ordered = sorted(silence for silence in silences if 0 < silence < duration)
    windows: list[tuple[float, float]] = []
    start = 0.0
    while duration - start > target_sec:
        ideal = start + target_sec
        fits = [silence for silence in ordered if start + target_sec / 2 < silence <= ideal]
        cut = fits[-1] if fits else ideal
        windows.append((start, cut))
        start = cut
    windows.append((start, duration))
    return windows


async def _cut(source: Path, start: float, end: float) -> Path:
    return await _ffmpeg_file(["-ss", f"{start:.3f}", "-i", str(source), "-t", f"{end - start:.3f}", "-c:a", "flac"], ".flac", "chunk_", 300, "chunk cut")


async def _transcribe_flac(flac: Path, options: TranscribeOptions) -> str:
    language = _one_language(options.language)
    if options.provider == PROVIDER_CF:
        return await _cf_transcribe_audio(
            flac, language, _model_of(options), prompt=options.prompt, timestamps=options.timestamps, vad=options.vad
        )
    if options.provider == PROVIDER_LOCAL:
        return await _local_transcribe_audio(flac, language, timestamps=options.timestamps)
    return await _groq_transcribe_audio(
        flac,
        language=language,
        model=_model_of(options),
        prompt=options.prompt,
        timestamps=options.timestamps,
    )


async def _transcribe_window(
    source: Path, start: float, end: float, options: TranscribeOptions
) -> str:
    chunk = await _cut(source, start, end)
    try:
        size = (await asyncio.to_thread(chunk.stat)).st_size
        if size <= _max_bytes(options.provider):
            text = await _transcribe_flac(chunk, options)
            return _shift_tsv(text, start) if options.timestamps else text
        if end - start <= 1:
            message = "A one-second audio chunk exceeds the provider upload limit"
            raise RuntimeError(message)
        middle = (start + end) / 2
        first = await _transcribe_window(source, start, middle, options)
        last = await _transcribe_window(source, middle, end, options)
        return f"{first.strip()}\n{last.strip()}"
    finally:
        await asyncio.to_thread(chunk.unlink, missing_ok=True)


async def _plan_windows(flac: Path, provider: str, duration: float) -> list[tuple[float, float]]:
    if provider == PROVIDER_GEMINI:
        return gemini_windows(duration)
    limit = _max_bytes(provider)
    size = flac.stat().st_size
    target = duration * limit / size * 0.9 if size > limit else duration
    if provider != PROVIDER_GROQ:
        target = min(target, _STT_WINDOW_SECONDS)
    return chunk_windows(duration, await _detect_silences(flac), target) if duration > target else [(0.0, duration)]


async def _transcribe_with(flac: Path, name: str, options: TranscribeOptions) -> str:
    """The whole file through one provider, chunked to that provider's upload limit."""
    seconds = await get_duration(flac)
    _note(audio_s=round(seconds, 2))
    windows = await _plan_windows(flac, options.provider, seconds)
    if options.provider == PROVIDER_CF:
        cap, free = _cf_budget()
        if not budget.allows(_cloudflare_neurons(windows), cap_usd=cap, free=free):
            raise _cf_budget_error(seconds, cap)
    if len(windows) == 1:
        return await _transcribe_flac(flac, options)
    log.info("[CORE] chunking %s into %d windows", name, len(windows))
    parts: list[str] = []
    for start, end in windows:
        parts.append(await _transcribe_window(flac, start, end, options))
    return "\n".join(part.strip() for part in parts if part.strip())


async def _run_chain(
    source: Path, get_flac: Callable[[], Awaitable[Path]], providers: tuple[str, ...], options: TranscribeOptions
) -> tuple[str, str, str]:
    """Text, provider and model of the first of ``providers`` that succeeds; the last failure is raised. Gemini works on ``source`` (the whole recording on one model), the rest on the FLAC."""
    failures: list[str] = []
    for name in providers:
        step = replace(options, provider=name)
        started = time.monotonic()
        try:
            if name == PROVIDER_GEMINI:
                return await _gemini_run(source, get_flac, step)
            _tried(name, _model_of(step))
            text = await _transcribe_with(await get_flac(), source.name, step)
            if (cut := _unloop(text)) != text:
                if name != providers[-1]:
                    raise ProviderError("answer discarded: the same words four times in a row (a loop)", 4, "incomplete", billed=name != PROVIDER_LOCAL)
                log.warning("%s: a repeat was cut to one copy", name)  # no other engine left: the rest of the text is worth keeping
                text = f"{cut}{' ' if step.timestamps else chr(10)}[repetición quitada]"  # a timed text is one row per line
            _attempt(_model_of(step), None, None, started)
            return text, name, _model_of(step)
        except _TRANSCRIBE_ERRORS as exc:
            if name != PROVIDER_GEMINI:
                _attempt(_model_of(step), None, None, started, exc)  # Gemini records each of its requests itself
            failures.append(f"{name}: {exc}")
            if name == providers[-1]:
                exc.args = (" | ".join(failures),)  # one message names every provider that failed
                raise
            log.warning("%s failed, falling back: %s", name, exc)
    raise AssertionError("empty provider chain")  # _chain never returns one


async def transcribe_path(path: str | Path, options: TranscribeOptions) -> tuple[str, str, str]:
    """Text, provider and model of the first chain member that succeeds; the last failure is raised."""
    made: list[Path] = []

    async def get_flac() -> Path:  # the 16 kHz mono FLAC the Whisper providers take, made once and only when one of them runs
        if not made:
            made.append(await _to_flac(Path(path)))
        return made[0]

    try:
        return await _run_chain(Path(path), get_flac, options.providers, options)
    finally:
        for flac in made:
            with contextlib.suppress(OSError):
                flac.unlink(missing_ok=True)


def media_mime(path: str | Path) -> str:
    return _MIME_BY_EXTENSION.get(Path(path).suffix.lower(), "application/octet-stream")


@dataclass(frozen=True, slots=True)
class LedgerMeta:
    src: Path
    digest: str
    output: str
    provider: str
    model: str
    mime: str
    language: str | None = None
    context: str | None = None
    complete: bool = True
    timestamps: bool = False
    vad: bool = False
    duration_s: float | None = None  # debug lines of the header, absent from texts written before them and from external ones
    attempts: int | None = None


def render_ledger_md(meta: LedgerMeta, text: str) -> str:
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        f"# {meta.src.name}",
        "",
        "<!-- transcription: "
        + json.dumps(
            {
                "source": str(meta.src.absolute()),
                "digest": meta.digest,
                "model": meta.model,
                "language": meta.language,
                "context": meta.context,
                "complete": meta.complete,
                **({"timestamps": True} if meta.timestamps else {}),
                **({"vad": True} if meta.vad else {}),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        + " -->",
        "",
        f"- **Source**: `{meta.src}`",
        f"- **SHA-256**: `{meta.digest}`",
        f"- **Output**: `{meta.output}`",
        f"- **MIME**: {meta.mime}",
        f"- **Provider**: {meta.provider}",
        f"- **Model**: {'local text extraction' if meta.provider == PROVIDER_PDF else meta.model}",
        f"- **Status**: {'complete' if meta.complete else 'incomplete; retry required'}",
    ]
    if meta.duration_s is not None:
        lines.append(f"- **Duration**: {meta.duration_s:.1f} s")
    if meta.attempts is not None:
        lines.append(f"- **Attempts**: {meta.attempts}")
    if meta.language is not None:
        lines.append(f"- **Language**: {meta.language}")
    if meta.context is not None:
        lines.append(f"- **Context**: {meta.context}")
    lines.extend(("- **Fecha**: " + stamp, "", "---", ""))
    return "\n".join(lines) + text.strip() + "\n"


def backup_existing(destination: Path) -> Path:
    for number in range(1, 1_000_000):
        backup = destination.with_name(f"{destination.stem}.prev{number}{destination.suffix}")
        if not backup.exists():
            # Retain a verified historical copy before replacing the current
            # output. A failed replacement must leave the current name intact.
            content = destination.read_text(encoding="utf-8")
            atomic_text_write(
                backup,
                f"<!-- transcription-history: superseded by {destination.name} -->\n{content}",
            )
            return backup
    message = f"no free .prevN slot for {destination}"
    raise RuntimeError(message)


def write_ledger_md_verified(destination: Path, meta: LedgerMeta, text: str) -> None:
    content = _clean_current_source_markdown(destination, render_ledger_md(meta, text))  # what atomic_text_write puts on disk
    expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
    atomic_text_write(destination, content)
    actual = hashlib.sha256(destination.read_bytes()).hexdigest()
    if actual != expected:
        message = f"read-back mismatch after write: {destination}"
        raise RuntimeError(message)


@dataclass
class _Result:
    path: Path
    status: str  # "ok" | "skipped" | "error"
    detail: str = ""
    code: int = 1  # exit code of an error: 1 local, else the ProviderError's
    kind: str = "local"
    billed: bool | None = False


def _collect(paths: list[Path], *, recursive: bool) -> tuple[list[Path], list[Path]]:
    """Split inputs into transcribable files (media + PDF) and ignored files."""
    targets: list[Path] = []
    ignored: list[Path] = []
    for raw in paths:
        if raw.is_dir():
            for f in sorted(raw.rglob("*") if recursive else raw.glob("*")):
                if f.is_file():
                    bucket = targets if f.suffix.lower() in TRANSCRIBABLE_EXTENSIONS else ignored
                    bucket.append(f)
        elif raw.is_file():
            bucket = targets if raw.suffix.lower() in TRANSCRIBABLE_EXTENSIONS else ignored
            bucket.append(raw)
    return targets, ignored


@dataclass(frozen=True, slots=True)
class PdfExtraction:
    pages: tuple[str, ...] = ()
    page_count: int = 0
    incomplete_pages: tuple[int, ...] = ()
    error: str | None = None

    @property
    def complete(self) -> bool:
        return bool(
            self.page_count
            and len(self.pages) == self.page_count
            and not self.incomplete_pages
            and self.error is None
        )

    @property
    def text(self) -> str:
        return "\n\n".join(self.pages).strip()


def _extract_pdf_pages(source: Path) -> PdfExtraction:
    try:
        with source.open("rb") as stream:
            if stream.read(len(_PDF_MAGIC)) != _PDF_MAGIC:
                return PdfExtraction(error="unreadable")
        document = pymupdf.open(str(source))  # type: ignore[no-untyped-call]
    except Exception:
        log.warning("Failed to open PDF: %s", source.name, exc_info=True)
        return PdfExtraction(error="unreadable")
    try:
        if document.needs_pass:  # gitleaks:allow (PyMuPDF API attribute, not a credential)
            return PdfExtraction(error="protected")
        pages: list[str] = []
        incomplete: list[int] = []
        for index in range(document.page_count):
            text = ""
            try:
                page = document.load_page(index)  # type: ignore[no-untyped-call]
                text = page.get_text("text") or ""
                if text.strip():
                    if not _digital_pdf_text(text):
                        incomplete.append(index + 1)
                else:
                    # PyMuPDF 1.28.2: bboxlog reports rendered images and vector
                    # paths, unlike get_images(), which can include unused resources.
                    bounds = page.rect * page.derotation_matrix
                    if any(
                        kind != "ignore-text" and not (bounds & box).is_empty  # noqa: PLR2004 -- PyMuPDF display-list opcode
                        for kind, box in page.get_bboxlog()
                    ):
                        incomplete.append(index + 1)
            except Exception:
                log.warning("Failed to extract PDF page %d: %s", index, source.name, exc_info=True)
                incomplete.append(index + 1)
            pages.append(text)
        return PdfExtraction(tuple(pages), document.page_count, tuple(incomplete))
    finally:
        document.close()  # type: ignore[no-untyped-call]


def _digital_pdf_text(text: str) -> bool:
    junk = sum(
        1
        for char in text
        if char == _PDF_REPLACEMENT_CHAR
        or (not char.isprintable() and char not in _PDF_ALLOWED_CONTROLS)
    )
    return junk / len(text) <= _PDF_MAX_JUNK_RATIO


def _extract_pdf_text(src: Path, source_name: str) -> tuple[str, bool]:
    """Preserve partial text, distinguishing blank pages from unextracted graphics."""
    result = _extract_pdf_pages(src)
    if result.error:
        if result.error == "protected":  # noqa: PLR2004 -- extraction outcome
            return (
                f"# {Path(source_name).stem}\n\n"
                "> Protected/encrypted PDF: extraction requires a password.\n>\n"
                "> Visible marker: the file is NOT lost. Manual review pending.\n"
            ), False
        return f"> PDF unreadable with PyMuPDF: {source_name}\n", False
    if not result.complete:
        return (
            f"# {Path(source_name).stem}\n\n"
            f"> Incomplete extraction of {result.page_count}-page PDF; review required.\n"
            f"> Unextracted or failed pages: {', '.join(map(str, result.incomplete_pages)) or 'unknown'}.\n>\n"
            "> No OCR here (it misreads digits). Turn the pages into images and read them: "
            "`pdftoppm -r 150 -png FILE.pdf page` (Poppler).\n>\n"
            "> Visible marker: the file is NOT lost. Manual review pending.\n\n" + result.text
        ), False
    return result.text or "> Blank PDF: no text or graphical content.", True


def _completed_output(path: Path, src: Path, digest: str, opts: TranscribeOptions) -> bool:
    """A finished text of these bytes in the form asked for; the path they came from, the language and the context do not matter."""
    if not path.is_file():
        return False
    content = path.read_text(encoding="utf-8")
    # an optional `<name>-` prefix reads ledgers written before 28/11/2026
    match = re.search(r"^<!-- (?:[a-z]+-)?transcription: (\{[^\n]+\}) -->$", content, re.MULTILINE)

    # An empty body is never a cache hit: retry it.
    if match is None or not content.partition("\n---\n")[2].strip():
        return False
    stored = json.loads(match.group(1))
    is_pdf = src.suffix.lower() in PDF_EXTENSIONS
    timed = opts.timestamps and not is_pdf  # a PDF has no timed form
    return bool(
        stored.get("complete")
        and stored.get("digest") == digest
        and (opts.model is None or is_pdf or stored.get("model") == opts.model)
        and bool(stored.get("timestamps")) == timed
        and (is_pdf or bool(stored.get("vad")) == opts.vad)
        and (not timed or path.with_suffix(".srt").is_file())
    )


def _cached_output(dest: Path, src: Path, digest: str, opts: TranscribeOptions, out_dir: Path) -> Path | None:
    """The finished text of these bytes: dest, else any `<name>__<hash12>.md` in the output or data directory."""
    names = {p.name: p for d in (out_dir, DATA_DIR) for p in d.glob(f"*__{digest[:12]}.md")}
    for path in (dest, *names.values()):
        with contextlib.suppress(OSError, ValueError):  # a damaged candidate is not a hit
            if _completed_output(path, src, digest, opts):
                return path
    return None


def _external_text(src: Path, digest: str, opts: TranscribeOptions) -> str | None:
    """Text of the same audio kept outside the cache by a recorder.

    TRANSCRIBE_TEXT_DIRS lists roots (`:` separated, `~` and `*` allowed); a root holds `audio/<name>.<ext>`
    and `texto/<name>.txt`. The pair counts when the audio has the same bytes as ``src``.
    """
    if opts.model or opts.timestamps or opts.vad or src.suffix.lower() in PDF_EXTENSIONS:
        return None  # an external text is plain, unmodelled speech
    size = src.stat().st_size
    for pattern in (optional_text("TRANSCRIBE_TEXT_DIRS") or "").split(os.pathsep):
        for root in glob.glob(os.path.expanduser(pattern.strip())) if pattern.strip() else ():
            for audio in sorted(Path(root, "audio").glob("*")):
                text = Path(root, "texto", f"{audio.stem}.txt")
                if audio.is_file() and text.is_file() and audio.stat().st_size == size and _sha256(audio) == digest:
                    body = text.read_text(encoding="utf-8").strip()
                    if body:
                        return body
    return None


def _write_output(dest: Path, meta: LedgerMeta, text: str, opts: TranscribeOptions, subtitles: str | None = None) -> None:
    """Write the ledger and its .srt, keeping any previous file as .prevN; a named output also gets its cache entry."""
    targets = [dest]
    if opts.output_name and (cached := DATA_DIR / f"{meta.output}.md").resolve() != dest.resolve():
        targets.append(cached)  # a file the user named is invisible to the hash lookup
    for path in targets:
        if subtitles is not None:
            if path.with_suffix(".srt").exists():
                backup_existing(path.with_suffix(".srt"))
            atomic_text_write(path.with_suffix(".srt"), subtitles)
        if path.exists():
            log.info("--force: previous output retained at %s", backup_existing(path))
        write_ledger_md_verified(path, meta, text)


async def _known_output(
    src: Path, digest: str, ident: str, dest: Path, opts: TranscribeOptions, out_dir: Path
) -> Path | None:
    """Where the text of these bytes already is (an external one is copied into the cache first), else None."""
    found = await asyncio.to_thread(_cached_output, dest, src, digest, opts, out_dir)
    if found is None and (text := await asyncio.to_thread(_external_text, src, digest, opts)):
        meta = LedgerMeta(src, digest, ident, "external", "external", media_mime(src), opts.language or "auto", opts.prompt)
        await asyncio.to_thread(_write_output, dest, meta, text, opts)
        found = dest
    return found


def _report_related_outputs(directory: Path, src: Path, digest: str, destination: Path) -> None:
    """Surface source revisions and identical bytes with different provenance.

    Retention and deduplication remain explicit product choices; never discard a
    prior transcription merely because a filename or content hash matches.
    """
    for path in directory.glob("*.md"):
        if path == destination or re.search(r"\.prev\d+$", path.stem):
            continue
        text = path.read_text(encoding="utf-8")
        same_source = f"- **Source**: `{src}`" in text
        same_digest = f"- **SHA-256**: `{digest}`" in text
        if same_source or same_digest:
            log.warning(
                "Related transcription retained: %s -> %s (same_source=%s, same_bytes=%s)",
                path,
                destination,
                same_source,
                same_digest,
            )


def _copy_snapshot(src: Path, descriptor: int) -> str:
    """Copy ``src`` to an already-created temporary file while hashing its bytes."""
    digest = hashlib.sha256()
    with os.fdopen(descriptor, "wb") as snapshot, src.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            snapshot.write(block)
            digest.update(block)
    return digest.hexdigest()


def _remove_snapshot(snapshot: Path) -> None:
    with contextlib.suppress(OSError):
        snapshot.unlink(missing_ok=True)


async def _snapshot_source(src: Path) -> tuple[Path, str]:
    """Return a temporary, suffix-preserving source copy and its SHA-256 digest."""
    descriptor, name = tempfile.mkstemp(prefix="transcribe_snapshot_", suffix=src.suffix)
    snapshot = Path(name)
    try:
        digest = await asyncio.to_thread(_copy_snapshot, src, descriptor)
    except BaseException:
        # The worker retains the descriptor if cancellation races its copy; unlinking
        # now leaves it nameless until that worker closes it.
        _remove_snapshot(snapshot)
        raise
    return snapshot, digest


_LOCK_WAIT_SECONDS = 1800  # a second run on the same audio waits this long for the first one's text
_LOCK_POLL_SECONDS = 1.0
_LOCK_MAX_AGE = 24 * 3600
_SAME_BYTES: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


@contextlib.asynccontextmanager
async def _lock_wait(path: Path, timeout: float) -> AsyncGenerator[bool]:
    """Hold the file lock, polling until ``timeout``; yields False if another process still holds it."""
    deadline = time.monotonic() + timeout
    while True:
        with exclusive_file_lock(path, blocking=False) as acquired:
            if acquired and not _still_linked(path):
                continue  # the holder before us deleted this file on release: lock the new one
            if acquired or time.monotonic() >= deadline:
                try:
                    yield acquired
                finally:
                    if acquired:
                        path.unlink(missing_ok=True)  # deleted while still held, so a waiter re-checks the inode and nothing piles up
                return
        await asyncio.sleep(_LOCK_POLL_SECONDS)


def _still_linked(path: Path) -> bool:
    """True when the locked descriptor is still the file at ``path`` (the previous holder unlinks it on release)."""
    from transcribe.durable import _HELD_LOCKS
    try:
        return os.fstat(_HELD_LOCKS[path.absolute()][2]).st_ino == os.stat(path).st_ino
    except (KeyError, FileNotFoundError):
        return False


def _prune_locks() -> None:
    """A run deletes its lock on release; this only drops files a killed run left behind (a held lock is skipped)."""
    for lock in (CACHE_DIR / "locks").glob("*.lock"):
        with contextlib.suppress(OSError, RuntimeError):
            if time.time() - lock.stat().st_mtime > _LOCK_MAX_AGE:
                with exclusive_file_lock(lock, blocking=False) as free:
                    if free:
                        lock.unlink()


def _cache_hit(run: dict[str, Any], src: Path, known: Path) -> _Result:
    """The debug facts of a finished text taken from the cache: where it came from, who wrote it, how long it is."""
    with contextlib.suppress(OSError, ValueError):
        text = known.read_text(encoding="utf-8")
        provider, header = re.search(r"^- \*\*Provider\*\*: (\S+)", text, re.MULTILINE), re.search(r"^<!-- (?:[a-z]+-)?transcription: (\{[^\n]+\}) -->$", text, re.MULTILINE)
        run.update(family=PROVIDER_LOCAL if provider and provider[1] == PROVIDER_PDF else provider and provider[1], model=header and json.loads(header[1]).get("model"),
                   chars=len(text.partition("\n---\n")[2].strip()))
    run.update(outcome="cached", cache_hit_from=str(known))
    return _Result(src, _SKIPPED, str(known))


def _record_run(src: Path, opts: TranscribeOptions, run: dict[str, Any], result: _Result, total_ms: int) -> None:
    """Append the debug record of this file to ``runs.jsonl`` in the state directory; never a secret, a transcript or audio. A write failure never fails the transcription."""
    from importlib.metadata import version  # noqa: PLC0415

    model, attempts = run.get("model"), run["attempts"]
    record = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "tool": "transcribe", "version": version("transcribe"), "audio": src.name,
        "sha256": run.get("sha256"), "audio_s": run.get("audio_s"), "bytes": run.get("bytes"), "lang_hint": opts.language,
        "family": run.get("family"), "model": model, "outcome": run.get("outcome") or {_OK: "ok", _SKIPPED: "cached"}.get(result.status, "error"),
        "error": {"code": result.kind, "message": _redact(result.detail)[:300]} if result.status == _ERROR else None,
        "total_ms": total_ms, "chars": run.get("chars"), "pieces": sum(a["result"] == "ok" and a["model"] == model for a in attempts), "attempts": attempts,
        "models_tried": run["models_tried"], "cache_hit_from": run.get("cache_hit_from"), "caller": os.environ.get("TRANSCRIBE_CALLER") or None,
    }
    with contextlib.suppress(OSError):
        paths.STATE_DIR.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(paths.STATE_DIR / "runs.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, (json.dumps(record) + "\n").encode())  # shortcut: one write(2) on an O_APPEND file stays whole between processes on a local filesystem; no lock
        finally:
            os.close(descriptor)


async def _transcribe_one(
    src: Path, opts: TranscribeOptions, out_dir: Path, sem: asyncio.Semaphore, *, force: bool
) -> _Result:
    global _finished_uploads  # noqa: PLW0603
    async with sem:
        run: dict[str, Any] = {"attempts": [], "models_tried": [], "t0": time.monotonic()}
        _RUN.set(run)  # each file runs in its own task, so its own copy of the context
        result = await _transcribe_file(src, opts, out_dir, run, force=force)
        if result.status == _OK:
            _finished_uploads += run.get("open", 0)
        await asyncio.to_thread(_record_run, src, opts, run, result, round((time.monotonic() - run["t0"]) * 1000))
        return result


def _failed(src: Path, run: dict[str, Any], detail: str, code: int = 1, kind: str = "local", billed: bool | None = False) -> _Result:
    """An error result: once an upload of this file left and was not plainly refused, any failure that does not know better is unconfirmed."""
    if run.get("open") and billed is not True:
        code, billed = 6, None
    return _Result(src, _ERROR, detail, code, kind, billed)


async def _transcribe_file(
    src: Path, opts: TranscribeOptions, out_dir: Path, run: dict[str, Any], *, force: bool
) -> _Result:
    snapshot: Path | None = None
    try:
        snapshot, digest = await _snapshot_source(src)
        run.update(sha256=digest, bytes=snapshot.stat().st_size)
        ident = output_id(src, digest)
        dest = out_dir / (opts.output_name or f"{ident}.md")
        # One run per byte content: the file lock is reentrant inside a process, so same bytes queue here first.
        async with _SAME_BYTES[digest]:
            known = None if force else await _known_output(src, digest, ident, dest, opts, out_dir)
            if known:
                return _cache_hit(run, src, known)
            async with _lock_wait(CACHE_DIR / "locks" / f"{digest}.lock", _LOCK_WAIT_SECONDS) as acquired:
                if not acquired:
                    return _Result(src, _ERROR, "running in another process: no output, rerun later")  # an empty result here would be stored as a finished transcript
                # Re-check under the lock: the process that held it may have written the text.
                known = None if force else await _known_output(src, digest, ident, dest, opts, out_dir)
                if known:
                    return _cache_hit(run, src, known)
                subtitles = None
                provider = model = PROVIDER_PDF
                pdf = snapshot.suffix.lower() in PDF_EXTENSIONS
                if pdf:
                    text, complete = await asyncio.to_thread(_extract_pdf_text, snapshot, src.name)
                    _note(family=PROVIDER_LOCAL, model=PROVIDER_PDF)
                else:
                    text, provider, model = await transcribe_path(snapshot, opts)
                    _note(family=provider, model=model)
                    complete = True
                    subtitles = srt(text) if opts.timestamps else None
                    if opts.timestamps:
                        text = timed_markdown(text)
                run["chars"] = len(text.strip())
                if not text.strip():
                    run["outcome"] = "empty"
                    return _Result(src, _OK, "") if opts.allow_empty else _Result(src, _ERROR, "empty transcription", billed=bool(run.get("open")))
                meta = LedgerMeta(
                    src=src,
                    digest=digest,
                    output=ident,
                    provider=provider,
                    model=model,
                    mime=media_mime(src),
                    language=opts.language or "auto",
                    context=opts.prompt,
                    complete=complete,
                    timestamps=opts.timestamps and not pdf,
                    vad=opts.vad and not pdf,
                    duration_s=round(time.monotonic() - run["t0"], 1),
                    attempts=len(run["attempts"]),
                )
                if not opts.output_name:  # a file the user named sits among files that are not ours
                    await asyncio.to_thread(_report_related_outputs, out_dir, src, digest, dest)
                await asyncio.to_thread(_write_output, dest, meta, text, opts, subtitles)
                return _Result(src, _OK if complete else _ERROR, str(dest))
    except ProviderError as exc:
        log.error("transcribe failed: %s: %s", src, exc)  # noqa: TRY400 -- the message is the whole story
        return _failed(src, run, str(exc), exc.exit_code, exc.kind, exc.billed)
    except Exception as exc:  # one file's failure, whatever it is, neither stops the others nor hides an upload
        log.exception("transcribe failed: %s", src)
        return _failed(src, run, str(exc) or type(exc).__name__)
    finally:
        if snapshot is not None:
            _remove_snapshot(snapshot)


async def _run(
    targets: list[Path], opts: TranscribeOptions, out_dir: Path, jobs: int, *, force: bool
) -> list[_Result]:
    global _local_gate  # noqa: PLW0603
    # Provider secrets come from the environment only; this CLI has no systemd unit, so it loads them itself.
    if any(m.suffix.lower() not in PDF_EXTENSIONS for m in targets):
        _load_secrets()
    _local_gate = asyncio.Semaphore(1)  # a semaphore belongs to the event loop of its run
    _SAME_BYTES.clear()
    _prune_locks()
    sem = asyncio.Semaphore(jobs)
    tasks = [_transcribe_one(m, opts, out_dir, sem, force=force) for m in targets]
    return await asyncio.gather(*tasks)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cloudflare_neurons(windows: list[tuple[float, float]]) -> int:
    return sum(budget.estimate_neurons(end - start) for start, end in windows)


async def _plan_provider(
    flac: Path, seconds: float, options: TranscribeOptions, ledger: dict, day: str,
) -> tuple[str, list[tuple[float, float]], int | None, float | None]:
    """Quote against the preview's running balance, without writing the real ledger."""
    for name in options.providers:
        if name == PROVIDER_CF:
            if not _cf_credentials():
                continue
            windows = await _plan_windows(flac, name, seconds)
            neurons = _cloudflare_neurons(windows)
            cap, free = _cf_budget()
            usd = budget.quote(ledger, day, neurons, cap_usd=cap, free=free)
            if usd is not None:
                ledger["days"][day] = ledger["days"].get(day, 0.0) + neurons
                return name, windows, neurons, usd
        elif name == PROVIDER_GROQ:
            if groq_keys.usable():
                return name, await _plan_windows(flac, name, seconds), None, None
        elif name == PROVIDER_GEMINI:
            if any(r["present"] and not r["cooling"] for m in gemini_models(options.model) for r in groq_keys.status("gemini", m)):
                return name, await _plan_windows(flac, name, seconds), None, None
        elif not options.timestamps and optional_text("TRANSCRIBE_LOCAL_CMD"):
            return name, await _plan_windows(flac, name, seconds), None, 0.0
    message = f"no provider in {','.join(options.providers)} is available for this file and options"
    raise RuntimeError(message)


async def _plan_one(
    src: Path, opts: TranscribeOptions, out_dir: Path, ledger: dict, day: str, *, force: bool
) -> dict[str, Any]:
    """What a real run would do for ``src``; local ffmpeg only, never the provider API."""
    entry: dict[str, Any] = {"path": str(src.absolute()), "bytes": src.stat().st_size}
    try:
        digest = await asyncio.to_thread(_sha256, src)
        dest = out_dir / (opts.output_name or f"{output_id(src, digest)}.md")
        entry["output"] = str(dest)
        if opts.timestamps and src.suffix.lower() not in PDF_EXTENSIONS:
            entry["srt"] = str(dest.with_suffix(".srt"))
        pdf = src.suffix.lower() in PDF_EXTENSIONS
        entry["kind"] = "pdf" if pdf else "video" if src.suffix.lower() in VIDEO_EXTENSIONS else "audio"
        known = None if force else await asyncio.to_thread(_cached_output, dest, src, digest, opts, out_dir)
        cached = bool(known or not force and await asyncio.to_thread(_external_text, src, digest, opts))
        if known:
            entry["output"] = str(known)
        entry["action"] = "skip" if cached else "extract" if pdf else "transcribe"
        entry.update(duration_seconds=None, chunks=0, estimated_audio_seconds=0.0)
        if pdf or cached:
            return entry
        flac = await _to_flac(src)
        try:
            seconds = await get_duration(flac)
            name, windows, neurons, usd = await _plan_provider(flac, seconds, opts, ledger, day)
            step = replace(opts, provider=name)
        finally:
            await asyncio.to_thread(flac.unlink, missing_ok=True)
        # The preview shows field names without audio bytes or prompt content.
        prompt = "[provided]" if opts.prompt else None
        if name == PROVIDER_GROQ:
            fields = _groq_fields(_model_of(step), _one_language(opts.language), prompt, timestamps=opts.timestamps)
            request: dict[str, Any] = {"file": "audio/flac", **fields}
        elif name == PROVIDER_CF:
            request = {"audio": "audio/flac, base64", "model": _model_of(step)}
            if _one_language(opts.language):
                request["language"] = opts.language
            if prompt:
                request["initial_prompt"] = prompt
            if opts.vad:
                request["vad_filter"] = True
        elif name == PROVIDER_GEMINI:
            request = {"model": _model_of(step), "audio": "original audio stream-copied, the whole recording in one request up to 1 h else in 30-min pieces, inline base64", "prompt": "[built in]"}
        else:
            request = {"command": "TRANSCRIBE_LOCAL_CMD"}
        entry["provider"], entry["model"], entry["provider_request"] = name, _model_of(step), request
        # Groq's and Gemini's price is not known here, so their cost stays null
        entry.update(estimated_neurons=neurons, estimated_cost_usd=round(usd, 6) if usd is not None else None)
        # shortcut: a chunk still over the upload limit is split again at run time, so chunks is a minimum.
        entry.update(
            duration_seconds=round(windows[-1][1], 2),
            chunks=len(windows),
            estimated_audio_seconds=round(sum(end - start for start, end in windows), 2),
        )
    except _TRANSCRIBE_ERRORS as exc:
        entry["error"] = str(exc)
    return entry


def _envelope(
    outcome: str,
    exit_code: int,
    data: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "ok": exit_code == 0,
        "outcome": outcome,
        "exit_code": exit_code,
        "data": data,
        "error": error,
    }


def _error(
    code: str, message: str, next_step: str, *, retryable: bool = False, written: bool | str = False
) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "retryable": retryable,
        "write_happened": written,
        "next_step": next_step,
    }


def _emit(envelope: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(envelope, ensure_ascii=False) + "\n")


def _doctor_live(name: str) -> tuple[dict[str, Any], ProviderError | None]:
    """One GET /models with the key in env var ``name`` (free, no audio); never retried."""
    from openai import APIError  # noqa: PLC0415

    try:
        async def first_page() -> Any:
            return await _get_groq_client(name).models.list()

        models = _checked_response("doctor --live", asyncio.run(first_page()), billed=False)
    except ProviderError as error:
        return {"ok": False, "kind": error.kind}, error
    except APIError as exc:
        error = _provider_error(exc, name)
        if error.kind == "write_unverified":  # a GET carries nothing billable
            error = ProviderError(f"Groq unreachable: {_redact(str(exc))}", 4, "unavailable", billed=False)
        return {"ok": False, "kind": error.kind}, error
    ids = [model["id"] for model in models["data"]]
    return {"ok": True, "models": len(ids), "default_model_listed": GROQ_DEFAULT_MODEL in ids}, None


def _doctor() -> dict[str, Any]:
    """Offline setup report: tool paths, secret NAMES, paths. Never a value, never the network."""
    from importlib.metadata import version  # noqa: PLC0415

    problems: list[str] = []
    try:
        chain = _chain(None)
    except ValueError as exc:
        chain = ()
        problems.append(str(exc))
    needed = [n for name in chain for n in (groq_key_names() if name == PROVIDER_GROQ else gemini_key_names() if name == PROVIDER_GEMINI else _PROVIDER_SECRETS.get(name, ()))]
    in_env = {n for n in needed if os.environ.get(n, "").strip()}
    try:
        _load_secrets()
    except RuntimeError as exc:
        problems.append(str(exc))
    present = [n for n in needed if os.environ.get(n, "").strip()]
    missing = [n for n in needed if n not in present]
    source = "none" if not present else "env" if set(present) <= in_env else "config"
    try:
        max_mb = {name: _max_bytes(name) // 1024 // 1024 for name in chain if name not in (PROVIDER_LOCAL, PROVIDER_GEMINI)}
        cap, free = _cf_budget()
    except RuntimeError as exc:
        max_mb, cap, free = None, 0.0, 0.0
        problems.append(str(exc))
    try:
        cloudflare_budget = budget.summary(cap_usd=cap, free=free)
    except (OSError, ValueError) as exc:
        cloudflare_budget = None
        problems.append(f"Could not read the Cloudflare ledger: {exc}")
    tools = {name: shutil.which(name) for name in ("ffmpeg", "ffprobe")}
    problems += [f"{name} is not on PATH" for name in ("ffmpeg", "ffprobe") if not tools[name]]
    problems += [f"{n} is neither in the environment nor in TRANSCRIBE_ENV_FILE ({SECRETS_FILE})" for n in missing]
    local_set = bool(optional_text("TRANSCRIBE_LOCAL_CMD"))
    if PROVIDER_LOCAL in chain and not local_set:
        problems.append("TRANSCRIBE_LOCAL_CMD is not set: the local fallback cannot run")
    try:
        models = list(gemini_models())
    except ValueError as exc:  # a misconfigured model list is a finding, not a crash
        models = []
        problems.append(str(exc))
    return {
        "version": version("transcribe"),
        "python": sys.version.split()[0],
        "providers": list(chain),
        "default_model": {PROVIDER_CF: CF_DEFAULT_MODEL, PROVIDER_GEMINI: ",".join(models)}.get(chain[0] if chain else "", GROQ_DEFAULT_MODEL),
        "local_command_set": local_set,
        "cloudflare_budget": cloudflare_budget,
        "max_upload_mb": max_mb,
        "tools": tools,
        "secrets": {
            "file": str(SECRETS_FILE) if SECRETS_FILE else None,
            "file_env": "TRANSCRIBE_ENV_FILE",
            "config_file": str(CONFIG_FILE),
            "config_exists": CONFIG_FILE.is_file(),
            "file_exists": bool(SECRETS_FILE and SECRETS_FILE.is_file()),
            "names_present": present,
            "names_missing": missing,
        },
        "auth_source": source,  # env | config (TRANSCRIBE_ENV_FILE) | none
        "paths": {"output": str(DATA_DIR), "locks": str(CACHE_DIR / "locks"), "cache": str(CACHE_DIR)},
        "groq_keys": groq_keys.status(),  # configured order; names only, never values
        "gemini_keys": [{**row, "model": model} for model in models for row in groq_keys.status("gemini", model)],  # one row per key and model
        "cooldown_seconds_left": groq_keys.wait_left(),
        "provider_retries": 0,
        "exit_codes": EXIT_CODES,
        "problems": problems,
    }


@app.command(
    epilog=(
        "[bold]Output:[/bold] [cyan]$XDG_DATA_HOME/transcribe/{stem}__{sha256-12}.md[/cyan] "
        "(deterministic per source)\n"
        "[bold]Engine:[/bold] Google Gemini only, one model from start to end of an audio (several keys supported, TRANSCRIBE_GEMINI_KEYS; one built in, TRANSCRIBE_GEMINI_MODELS allows more, best first; a model that cannot finish restarts the whole audio on the next); under 1 h in one request, longer in 30-min pieces on the same model; no language detection, the prompt says Spanish, Romanian, English or a mix. "
        "No other engine steps in on its own; --provider or TRANSCRIBE_PROVIDERS overrides the chain.\n"
        "[bold]--text:[/bold] print just the transcript on stdout.\n"
        "[bold]--model:[/bold] model id of the one provider named by --provider (for gemini it replaces the model chain; the .md header names the model that wrote it).\n"
        "[bold]--context:[/bold] names/jargon for spelling bias (≤224 tokens).\n"
        "[bold]--force:[/bold] re-processes existing outputs and keeps the previous one "
        "as [cyan]<output>.prevN[/cyan] — never deletes.\n"
        "[bold]Cost:[/bold] a plain run uploads the audio to Google Gemini; sources with a finished output are "
        "skipped; [cyan]--dry-run[/cyan] previews provider, seconds and cost without any API call.\n\n"
        "[bold]Health check:[/bold] [cyan]transcribe doctor [--live] [--json][/cyan] (offline: ffmpeg, "
        "secret names, paths, cool-down, Cloudflare budget; [cyan]--live[/cyan] adds one free Groq GET /models, no audio)\n\n"
        "[bold]Self-test:[/bold] [cyan]transcribe selftest [--live][/cyan] (safe local checks only)\n\n"
        "[bold]Run log:[/bold] [cyan]transcribe runs [--last N] [--json][/cyan] (one debug record per file in runs.jsonl of the state directory: model, timings, every attempt; never a secret or a transcript)\n\n"
        "[bold]Examples:[/bold]\n"
        '  [cyan]transcribe audio.ogg -l es -c "Workshop vocabulary"[/cyan]\n'
        '  [cyan]transcribe ./folder -r -l es -c "context"[/cyan]\n'
        "  [cyan]transcribe informe.pdf[/cyan]\n\n"
    ),
)
def transcribe(
    paths: Annotated[list[Path], typer.Argument(help="Audio/video/PDF files or folders")],
    lang: Annotated[
        str, typer.Option("--lang", "--language", "-l", help="Optional: the language of the audio; a comma list (es,ro) says the speakers mix them. Default: none (Gemini is told es/ro/en or a mix)")
    ] = "",
    context: Annotated[
        str, typer.Option("--context", "-c", help="Names/jargon to bias spelling (≤224 tok)")
    ] = "",
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Comma list overriding TRANSCRIBE_PROVIDERS (default gemini): gemini, cloudflare, groq, local",
        ),
    ] = None,
    model: Annotated[str | None, typer.Option("--model", help="Model id of the one provider named by --provider")] = None,
    out_dir: Annotated[
        Path, typer.Option("--out", "-o", show_default=False,
                           help="Output dir, or FILE.md for one source. Defaults to the XDG data directory.")
    ] = DATA_DIR,
    jobs: Annotated[int, typer.Option("--jobs", min=1, help="Concurrent files (>= 1)")] = 1,
    *,
    vad: Annotated[bool, typer.Option("--vad", help="Enable Cloudflare voice activity filtering")] = False,
    recursive: Annotated[
        bool, typer.Option("-r", "--recursive", help="Recurse into folders")
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "--no-cache",
            help="Re-process even if .md exists (previous kept as .prevN, never deleted)",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="List files, provider, durations, chunks, estimated audio seconds and cost; no API call, no output written",
        ),
    ] = False,
    json_out: Annotated[
        bool, typer.Option("--json", help="Print one JSON envelope on stdout (progress goes to stderr)")
    ] = False,
    text: Annotated[
        bool,
        typer.Option(
            "--text",
            help="One source: print only the transcript on stdout (progress and errors go to stderr); the .md is still written",
        ),
    ] = False,
    timestamps: Annotated[
        bool,
        typer.Option(
            "--timestamps",
            help="Audio/video: timestamps (hh:mm:ss per segment) in the .md plus a .srt subtitle file next to it",
        ),
    ] = False,
    allow_empty: Annotated[
        bool,
        typer.Option(
            "--allow-empty",
            help="A recording without speech is not an error: exit 0, nothing written, empty stdout under --text",
        ),
    ] = False,
) -> None:
    """Transcribe each audio/video to a markdown file (local PDFs extracted to text)."""
    say = err if json_out or text else out
    missing = [str(p) for p in paths if not p.exists()]
    targets, ignored = _collect(paths, recursive=recursive)
    output_name = None
    if out_dir.suffix.lower() == ".md":
        output_name, out_dir = out_dir.name, out_dir.parent
    try:
        providers = _chain(provider)
        if PROVIDER_GEMINI in providers:
            gemini_models(model)  # an empty TRANSCRIBE_GEMINI_MODELS is a usage error, not a crash in the run
        flag_error = (
            "--model needs --provider naming exactly one provider" if model and len(providers) != 1
            else f"Cloudflare spend estimates support only {CF_DEFAULT_MODEL}"
            if model and providers == (PROVIDER_CF,) and model != CF_DEFAULT_MODEL
            else "--text prints one transcript: it takes one source, no --json, no --dry-run, no --timestamps"
            if text and (len(paths) != 1 or len(targets) > 1 or json_out or dry_run or timestamps) else None
        )
    except ValueError as exc:
        providers, flag_error = (), str(exc)
    message = flag_error or (
        f"Missing input: {', '.join(missing)}" if missing
        else "No audio/video/PDF to process." if not targets
        else f"-o {output_name} names one output file, but {len(targets)} sources match; pass a folder"
        if output_name and len(targets) > 1 else None
    )
    if message:
        err.print(f"[red]{message}[/]")
        if ignored:
            err.print(f"Ignored (unsupported): {len(ignored)}")
        if json_out:
            _emit(_envelope("usage", 2, error=_error(
                "usage" if flag_error else "no_input", message,
                "Fix the options; see --help." if flag_error else "Pass existing audio, video or PDF paths; see --help."
            )))
        raise typer.Exit(2)

    opts = TranscribeOptions(
        language=",".join(p.strip() for p in (lang or optional_text("TRANSCRIBE_LANG") or "").split(",") if p.strip()) or None,  # "es, ro" -> "es,ro"
        prompt=context or None,
        model=model,
        timestamps=timestamps,
        output_name=output_name,
        providers=providers,
        provider=providers[0],
        vad=vad,
        allow_empty=allow_empty,
    )

    if dry_run:
        async def plan_all() -> list[dict[str, Any]]:
            try:
                ledger, day = budget.projection()
            except (OSError, ValueError) as exc:
                log.warning("Cloudflare ledger unreadable, excluding Cloudflare from preview: %s", exc)
                ledger, day = {"days": {}, "blocked_day": ""}, ""
            return [await _plan_one(t, opts, out_dir, ledger, day, force=force) for t in targets]

        if {PROVIDER_CF, PROVIDER_GROQ, PROVIDER_GEMINI} & set(providers):
            _load_secrets()
        files = asyncio.run(plan_all())
        todo = [f for f in files if f.get("action") != "skip" and "error" not in f]
        data = {
            "dry_run": True,
            "files": files,
            "ignored": len(ignored),
            "totals": {
                "files": len(files),
                "to_process": len(todo),
                "to_skip": sum(f.get("action") == "skip" for f in files),
                "failed_to_plan": sum("error" in f for f in files),
                "chunks": sum(f["chunks"] for f in todo),
                "estimated_audio_seconds": round(sum(f["estimated_audio_seconds"] for f in todo), 2),
                "estimated_neurons": round(sum(f.get("estimated_neurons") or 0 for f in todo), 1),
                "estimated_cost_usd": round(sum(f.get("estimated_cost_usd") or 0 for f in todo), 6),
            },
        }
        unplanned = data["totals"]["failed_to_plan"]
        if json_out:
            _emit(_envelope("error" if unplanned else "preview", int(bool(unplanned)), data, _error(
                "plan_failed", f"{unplanned} file(s) could not be planned: "
                + "; ".join(f"{f['path']}: {f['error']}" for f in files if "error" in f),
                "Check the file (ffprobe it); nothing was sent or written.",
            ) if unplanned else None))
        else:
            for f in files:
                out.print(
                    f"{f.get('action', 'error')}: {f['path']} [{f.get('provider', '-')}] "
                    f"({f.get('duration_seconds')} s, {f.get('chunks')} chunk(s)) {f.get('error', '')}",
                    soft_wrap=True,
                )
            totals = data["totals"]
            out.print(
                f"\nDry run: {totals['to_process']} to process, {totals['to_skip']} to skip, "
                f"{totals['chunks']} chunk(s), ~{totals['estimated_audio_seconds']} audio seconds, "
                f"~{totals['estimated_neurons']} neurons, ~{totals['estimated_cost_usd']} USD on Cloudflare"
            )
        if unplanned:
            raise typer.Exit(1)
        return

    # the Groq cool-down only stops a run that has no other provider to fall back to
    wait = groq_keys.wait_left() if providers == (PROVIDER_GROQ,) and any(t.suffix.lower() not in PDF_EXTENSIONS for t in targets) else 0
    if wait:
        message = f"every Groq key is cooling, next in {wait} s; nothing sent"
        err.print(f"[red]{message}[/]")
        if json_out:
            _emit(_envelope("rate_limited", 5, error=_error("rate_limited", message, f"Wait {wait} s, then rerun the same command.")))
        raise typer.Exit(5)
    out_dir.mkdir(parents=True, exist_ok=True)
    say.print(f"Procesando {len(targets)} fichero(s) → {out_dir} (jobs={jobs})")
    async def run_all() -> list[_Result]:
        try:
            return await _run(targets, opts, out_dir, jobs, force=force)
        except asyncio.CancelledError:  # Ctrl+C or SIGTERM: the files are cleaned up; the thread of a request in flight can still take half an hour, so do not wait for it
            code = _stopped("Interrupted.", _open_uploads - _finished_uploads, json_out=json_out)
            sys.stdout.flush()
            os._exit(code)

    results = asyncio.run(run_all())

    ok = [r for r in results if r.status == _OK]
    skipped = [r for r in results if r.status == _SKIPPED]
    errors = [r for r in results if r.status == _ERROR]

    for r in ok:
        say.print(f"[green]✓[/] {r.path.name} → {Path(r.detail)}" if r.detail else f"[green]✓[/] {r.path.name}: no speech, nothing written")
    for r in skipped:
        say.print(f"[dim]→ saltado (ya existe): {r.path.name}[/]")
    for r in errors:
        err.print(f"[red]✗ {r.path.name}: {r.detail}[/]")
    for r in ok + skipped:
        if text and r.detail:  # the ledger body is what _completed_output also reads
            sys.stdout.write(Path(r.detail).read_text(encoding="utf-8").partition("\n---\n")[2].strip() + "\n")
    if ignored:
        say.print(
            f"[yellow]{len(ignored)} ignored (unsupported): upload them to Drive if needed.[/]"
        )

    say.print(
        f"\nResumen: {len(ok)} ok · {len(skipped)} saltados · {len(errors)} errores"
    )
    # The worst error decides: unconfirmed upload (6) > blocked (5) > auth (3) > upstream (4) > local (1).
    code = next((c for c in (6, 5, 3, 4, 1) if any(r.code == c for r in errors)), 1) if errors else 0
    worst = next((r for r in errors if r.code == code and r.kind == "drift"), None)
    worst = worst or next((r for r in errors if r.code == code), None)
    drifted = any(r.kind == "drift" for r in errors)
    unsent = code == 4 and all(r.kind == "unavailable" for r in errors if r.code == 4)  # noqa: PLR2004
    if json_out:
        data = {
            # A detail ending in .md is the written output (incomplete PDF extraction is status error); else a message.
            "files": [
                {"path": str(r.path), "status": r.status, "output": r.detail if r.detail.endswith(".md") else None,
                 "message": "" if r.detail.endswith(".md") else r.detail,
                 **({"error_kind": r.kind, "billed": r.billed} if r.status == _ERROR else {})}
                for r in results
            ],
            "ignored": len(ignored),
            "counts": {"ok": len(ok), "skipped": len(skipped), "error": len(errors)},
        }
        failure = _error(
            "files_failed" if code == 1 else "upstream" if code == 6 else worst.kind,  # noqa: PLR2004  # ty: ignore[missing-union-attribute] -- codes 1 and 6 do not read it
            f"{len(errors)} of {len(results)} file(s) failed: "
            + "; ".join(f"{r.path.name}: {'incomplete output written, review required' if r.detail.endswith('.md') else r.detail}" for r in errors),
            {1: "Fix the cause and rerun the same command; finished outputs are skipped, never redone.",
             3: "Wait for any cool-down shown by `transcribe doctor --json`, then fix the refused key (`groq_keys` there) and check it with `transcribe doctor --live --json`.",
             4: "The provider was unreachable and nothing was sent: rerun the same command later." if unsent
             else "Report the changed field. The provider accepted the upload and may have billed it; do not replay automatically." if drifted
             else "The provider rejected the upload or its answer was discarded: the message says which and why. Correct that before retrying.",
             5: "The provider blocked the request: wait for the cool-down (`transcribe doctor --json`), then rerun the same command.",
             6: _MAYBE_BILLED + (_FIX_KEY if any(re.search("refused the (key|token)|all refused", r.detail) for r in errors) else "")}[code],
            retryable=code == 1 or unsent,
            written=bool(ok) or any(r.billed is True or r.detail.endswith(".md") for r in errors),
        ) if errors else None
        if failure and code == 6:  # noqa: PLR2004
            failure["write_happened"] = "unknown"  # a billed upload may have landed
        _emit(_envelope(("error" if code == 1 else "unconfirmed" if code == 6 else worst.kind) if errors else "ok", code, data, failure))  # noqa: PLR2004  # ty: ignore[missing-union-attribute]
    if errors:
        raise typer.Exit(code)


_FIX_KEY = " The provider refused a key: fix that key first (`transcribe doctor --json` lists the refused Groq and Gemini ones; Cloudflare's is CLOUDFLARE_WORKERS_AI_TOKEN)."
_MAYBE_BILLED = "Check data.files[].billed: null means the provider may have charged that upload. Rerun only if paying again is fine (after the cool-down, if `transcribe doctor --json` shows one)."


def _stopped(message: str, uploads: int, *, json_out: bool) -> int:
    """The envelope and exit code of a run that did not finish: 6 when ``uploads`` are in doubt, else 1."""
    code = 6 if uploads else 1
    err.print(f"[red]{message}[/]")
    if json_out:
        try:
            _emit(_envelope("unconfirmed", code, error=_error("upstream", message, "An upload had been sent: the provider may have charged it. Rerun only if paying again is fine.", written="unknown"))
                  if uploads else _envelope("error", code, error=_error("error", message, ("The finished files were answered; no other upload is in doubt." if _finished_uploads else "Nothing was sent.")
                                                                         + (" Run it again without --force: finished outputs are then skipped." if _finished_uploads else " Run the same command again."), written=bool(_finished_uploads))))
            sys.stdout.flush()
        except OSError:  # a full disk or a closed pipe behind stdout: the exit code still says it
            sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: PTH123, SIM115 -- so that the interpreter does not fail again on exit
    return code


def _terminated(*_args: object) -> None:
    """SIGTERM is Ctrl+C: asyncio's handler inside a run. A background job starts with SIGINT ignored, and must still stop."""
    handler = signal.getsignal(signal.SIGINT)
    (handler if callable(handler) else signal.default_int_handler)(signal.SIGINT, None)


def main() -> None:
    global _open_uploads, _finished_uploads  # noqa: PLW0603
    _open_uploads = _finished_uploads = 0
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _terminated)
    try:
        _main()
        sys.stdout.flush()
    except KeyboardInterrupt:
        sys.exit(_stopped("Interrupted.", _open_uploads - _finished_uploads, json_out="--json" in sys.argv))
    except Exception as exc:  # noqa: BLE001 -- the last catch: it prints the traceback and ends in the envelope
        if type(exc).__name__ == "Abort":  # click's name for Ctrl+C
            sys.exit(_stopped("Interrupted.", _open_uploads - _finished_uploads, json_out="--json" in sys.argv))
        traceback.print_exc()
        sys.exit(_stopped(f"Unexpected {type(exc).__name__}: {_redact(str(exc))}", _open_uploads, json_out="--json" in sys.argv))  # finished ones count: nobody read their result


def _main() -> None:
    # Prefix paths named like diagnostic commands with ./ to process them as inputs.
    args = [a for a in sys.argv[1:] if a != "--json"]
    if args[:1] == ["doctor"]:
        _doctor_main(args[1:], json_out="--json" in sys.argv)
    if args[:1] == ["selftest"]:
        _selftest_main(args[1:], json_out="--json" in sys.argv)
    if args[:1] == ["runs"]:
        _runs_main(args[1:], json_out="--json" in sys.argv)
    try:
        code = app(standalone_mode=False)
    except Exception as exc:
        # Typer vendors click privately: recognise its usage errors (exit_code 2) by shape, not by import.
        if getattr(exc, "exit_code", None) != 2 or not hasattr(exc, "format_message"):  # noqa: PLR2004
            raise
        if "--json" in sys.argv:
            message = exc.format_message()  # ty: ignore[not-callable]
            near = re.search(r"No such option: (\S+) \(Possible options: ([^,)]+)", message)  # click's own suggestion, as a full command
            step = "Did you mean `%s`?" % shlex.join(["transcribe", *(near[2] if a.split("=")[0] == near[1] else a for a in args)]) if near else "Fix the arguments; see --help."
            _emit(_envelope("usage", 2, error=_error("usage", message, step)))
        else:
            exc.show()  # ty: ignore[missing-attribute]
        sys.exit(2)
    sys.exit(code or 0)


def _doctor_main(rest: list[str], *, json_out: bool) -> None:
    if {"-h", "--help"} & set(rest):
        sys.stdout.write(
            "Usage: transcribe doctor [--live] [--json]\n\n"
            "Offline setup report: tools, secret NAMES, Groq key states, auth_source, paths, cool-down, exit codes.\n"
            "  --live  one GET /models call to Groq with the first usable key (no audio, not billed)\n"
            "  --json  one JSON envelope on stdout\n"
        )
        sys.exit(0)
    if set(rest) - {"--live"}:
        message = f"doctor takes only --live and --json, got {' '.join(rest)}"
        if json_out:
            _emit(_envelope("usage", 2, error=_error("usage", message, "Run `transcribe doctor --help`.")))
        else:
            err.print(f"[red]{message}[/]")
        sys.exit(2)
    report = _doctor()
    code, failure = (1, _error("doctor_problems", "; ".join(report["problems"]), "Fix the listed problems; see README (Install).")) if report["problems"] else (0, None)
    if "--live" in rest and report["cooldown_seconds_left"]:
        code, failure = 5, _error("rate_limited", "every Groq key is cooling; nothing sent.",
                                  "Wait for `transcribe doctor --json` to show zero, then retry.")
    elif "--live" in rest and PROVIDER_GROQ not in report["providers"]:
        report["live"] = {"ok": None, "reason": "only the groq provider has a live check"}
    elif "--live" in rest and (live_keys := groq_keys.usable()):  # the first usable key
        report["live"], problem = _doctor_live(live_keys[0])
        if problem:
            step = {
                "auth": f"Wait for any cool-down, then fix {live_keys[0]} and rerun the check.",
                "drift": "Report the changed field in the Groq model inventory.",
                "rejected": "Inspect the provider rejection before retrying.",
                "unavailable": "Retry the read later.",
            }.get(problem.kind, "Wait for `transcribe doctor --json` to show zero, then retry.")
            code, failure = problem.exit_code, _error(
                problem.kind, str(problem), step, retryable=problem.kind == "unavailable"
            )
    if json_out:
        _emit(_envelope("ok" if not code else "degraded" if code == 1 else failure["code"], code, report, failure))  # ty: ignore[not-subscriptable] -- a code other than 0 always has a failure
    else:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    sys.exit(code)


def _runs_main(rest: list[str], *, json_out: bool) -> None:
    if {"-h", "--help"} & set(rest):
        sys.stdout.write(
            "Usage: transcribe runs [--last N] [--json]\n\n"
            "The debug records of the last N transcriptions (default 10), oldest first: model, duration, every attempt.\n"
            "  --last N  how many records (--limit is the same)\n"
            "  --json    one JSON envelope on stdout: data.runs holds the records, data.truncated says older ones exist\n"
            "The log is $XDG_STATE_HOME/transcribe/runs.jsonl (default ~/.local/state/transcribe); one JSON line per file, never a secret or a transcript.\n"
        )
        sys.exit(0)
    count, words, bad = 10, iter(rest), None
    for word in words:
        flag, _, value = word.partition("=")
        if flag not in ("--last", "--limit"):
            bad = f"runs takes only --last N and --json, got {word}"
            break
        value = value or next(words, "")
        if not value.isdecimal() or int(value) < 1:
            bad = f"{flag} needs a positive number, got {value or 'nothing'}"
            break
        count = int(value)
    if bad:
        if json_out:
            _emit(_envelope("usage", 2, error=_error("usage", bad, "Run `transcribe runs --help`.")))
        else:
            err.print(f"[red]{bad}[/]")
        sys.exit(2)
    path, tail, total = paths.STATE_DIR / "runs.jsonl", deque(maxlen=count), 0
    with contextlib.suppress(OSError), path.open(encoding="utf-8") as stream:  # a missing log is an empty one
        for line in stream:
            total += 1
            tail.append(line)
    runs = []
    for line in tail:
        with contextlib.suppress(ValueError):  # a torn or foreign line is skipped
            runs.append(json.loads(line))
    if json_out:
        _emit(_envelope("ok", 0, {"path": str(path), "runs": runs, "total": total, "truncated": total > count}))
    else:
        for r in runs:
            tries = len(r.get("attempts") or [])
            sys.stdout.write(
                f"{r.get('ts')}  {r.get('outcome'):<7} {r.get('family') or '-'}/{r.get('model') or '-'}  {r.get('audio_s') or '-'} s audio  "
                f"{(r.get('total_ms') or 0) / 1000:.1f} s  {tries} attempt(s)  {r.get('audio')}"
                + (f"  ERROR {r['error']['code']}: {r['error']['message']}" if r.get("error") else "") + "\n"
            )
        if not runs:
            sys.stdout.write(f"No records yet ({path}).\n")
    sys.exit(0)


def _selftest_main(rest: list[str], *, json_out: bool) -> None:
    from transcribe.selftest import run_checks

    if {"-h", "--help"} & set(rest):
        sys.stdout.write(
            "Usage: transcribe selftest [--live] [--json]\n\n"
            "Run built-in offline checks. --live exercises real local PDF and preview commands.\n"
            "  --json  one JSON envelope on stdout\n"
        )
        sys.exit(0)
    if set(rest) - {"--live"}:
        failure = _error("usage", "selftest takes only --live and --json.", "Run `transcribe selftest --help`.")
        if json_out:
            _emit(_envelope("usage", 2, error=failure))
        else:
            err.print(failure["message"])
        sys.exit(2)
    checks = run_checks(live="--live" in rest, fixture_check=_self_check)
    code = int(any(check["status"] == "fail" for check in checks))
    if json_out:
        failure = _error("selftest_failed", "A selftest check failed.", "Review data.checks.") if code else None
        _emit(_envelope("error" if code else "ok", code, {"checks": checks}, failure))
    else:
        sys.stdout.write(f"{'COMMAND':<28} {'STATUS':<7} REASON\n")
        for check in checks:
            sys.stdout.write(f"{check['command']:<28} {check['status']:<7} {check['reason']}\n")
    sys.exit(code)


def _self_check(root: Path) -> None:
    from unittest.mock import AsyncMock, patch  # noqa: PLC0415 -- offline fixtures

    src = root / "fixture.pdf"
    src.write_bytes(b"%PDF-fixture")
    related = root / "related"
    related.mkdir()
    (related / "old.md").write_text(f"- **Source**: `{src}`\n- **SHA-256**: `old-digest`\nold text")
    with patch.object(log, "warning") as warning:
        _report_related_outputs(related, src, "new-digest", related / "new.md")
        assert warning.call_count == 1
    assert (related / "old.md").read_text().endswith("old text")
    _self_check_pdf_pages(root)
    with patch(f"{__name__}._extract_pdf_pages", return_value=PdfExtraction(("short invoice",), 1)):
        text, complete = _extract_pdf_text(src, src.name)
        assert complete
        assert text == "short invoice"  # noqa: PLR2004 -- fixture
    with patch(
        f"{__name__}._extract_pdf_pages",
        return_value=PdfExtraction(("retained page",), 4, (2, 3, 4)),
    ):
        text, complete = _extract_pdf_text(src, src.name)
        assert not complete
        assert "retained page" in text  # noqa: PLR2004 -- fixture
    options = TranscribeOptions()
    output = root / "out"
    with (
        patch(f"{__name__}.CACHE_DIR", root / "cache"),
        patch.object(paths, "STATE_DIR", root / "state"),  # never the user's run log
        patch(f"{__name__}._extract_pdf_text", return_value=(text, False)),
    ):
        first = asyncio.run(
            _transcribe_one(src, options, output, asyncio.Semaphore(1), force=False)
        )
        assert first.status == _ERROR
    with (
        patch(f"{__name__}.CACHE_DIR", root / "cache"),
        patch.object(paths, "STATE_DIR", root / "state"),
        patch(f"{__name__}._extract_pdf_text", return_value=("completed", True)) as extract,
    ):
        second = asyncio.run(
            _transcribe_one(src, options, output, asyncio.Semaphore(1), force=False)
        )
        assert second.status == _OK
        assert extract.call_count == 1
        dest = Path(second.detail)
        before = dest.read_text()
        with patch(
            f"{__name__}.write_ledger_md_verified", side_effect=OSError("fixture disk full")
        ):
            failed = asyncio.run(
                _transcribe_one(src, options, output, asyncio.Semaphore(1), force=True)
            )
        assert failed.status == _ERROR
        assert dest.read_text() == before
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    assert _completed_output(dest, src, digest, options)
    assert not _completed_output(dest, src, "0" * 64, options)
    full = dest.read_text()
    dest.write_text(full.partition("\n---\n")[0] + "\n---\n\n")
    assert not _completed_output(dest, src, digest, options)  # stale empty entry is retried
    dest.write_text(full)

    async def _cut_fixture(_source: Path, start: float, end: float) -> Path:
        path = root / f"chunk-{start}-{end}.flac"
        await asyncio.to_thread(path.write_bytes, b"x" * (20 if end - start > 2 else 5))
        return path

    with (
        patch(f"{__name__}._cut", _cut_fixture),
        patch(f"{__name__}._max_bytes", return_value=10),
        patch(f"{__name__}._transcribe_flac", AsyncMock(return_value="part")) as send,
    ):
        result = asyncio.run(_transcribe_window(src, 0, 4, options))
        assert send.await_count == 2
        assert result == "part\npart"  # noqa: PLR2004 -- fixture
    _self_check_dry_run_and_doctor(root, options)
    _self_check_provider_errors(root)


def _self_check_provider_errors(root: Path) -> None:
    from unittest.mock import patch  # noqa: PLC0415 -- offline fixtures

    import httpx2 as httpx  # noqa: PLC0415 -- openai 3.x transport
    import openai  # noqa: PLC0415

    request = httpx.Request("POST", _GROQ_API_ROOT + "/audio/transcriptions")

    def status(cls: type, code: int, headers: dict[str, str] | None = None) -> Exception:
        return cls("fixture", response=httpx.Response(code, headers=headers or {}, request=request), body=None)

    with patch.object(paths, "STATE_DIR", root), patch.dict(os.environ, {"GROQ_API_KEY": "fixture", "TRANSCRIBE_GROQ_KEYS": "GROQ_API_KEY"}):
        cases = [
            (status(openai.AuthenticationError, 401, {"retry-after": "5"}), 3, "auth", False),
            (status(openai.PermissionDeniedError, 403, {"retry-after": "5"}), 3, "auth", None),
            (status(openai.InternalServerError, 502), 6, "write_unverified", None),
            (openai.APITimeoutError(request=request), 6, "write_unverified", None),
            (status(openai.BadRequestError, 400), 4, "rejected", False),
            (status(openai.RateLimitError, 429, {"retry-after": "7"}), 5, "rate_limited", None),
        ]
        for exc, code, kind, billed in cases:
            error = _provider_error(exc, "GROQ_API_KEY")
            assert (error.exit_code, error.kind, error.billed) == (code, kind, billed), (exc, error.kind)
        assert 0 < groq_keys.wait_left() <= 7  # noqa: PLR2004 -- Retry-After fixture
        with patch(f"{__name__}._get_groq_client", side_effect=AssertionError("upload with every key cooling")):
            (root / "x.flac").write_bytes(b"x")
            try:
                asyncio.run(_groq_transcribe_audio(root / "x.flac"))
            except ProviderError as halted:
                assert halted.exit_code == 5  # noqa: PLR2004 -- the only key is cooling
            else:
                raise AssertionError("no halt")
    with patch.dict(os.environ, {"GROQ_API_KEY": "fixture", "TRANSCRIBE_GROQ_KEYS": "GROQ_API_KEY"}):
        _groq_clients.clear()
        assert _get_groq_client("GROQ_API_KEY").max_retries == 0
        _groq_clients.clear()
    for flag in ("--con", "--conf", "--sen", "--com", "--dry", "--js"):  # click never expands abbreviations
        try:
            app([str(root / "x.wav"), flag], standalone_mode=False)
        except Exception as exc:  # noqa: BLE001 -- click's private usage error, recognised by exit_code
            assert getattr(exc, "exit_code", None) == 2, flag  # noqa: PLR2004
        else:
            raise AssertionError(flag)


def _self_check_dry_run_and_doctor(root: Path, options: TranscribeOptions) -> None:
    import subprocess  # noqa: PLC0415 -- offline fixtures
    from unittest.mock import patch  # noqa: PLC0415

    options = replace(options, providers=(PROVIDER_GROQ,), provider=PROVIDER_GROQ)  # the fixtures fake Groq
    tone = root / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=d=2", str(tone)], check=True
    )
    plan_out = root / "plan-out"
    with patch(f"{__name__}._get_groq_client", side_effect=AssertionError("API used in a dry run")), patch.dict(os.environ, {"GROQ_API_KEY": "fixture", "TRANSCRIBE_GROQ_KEYS": "GROQ_API_KEY"}):
        entry = asyncio.run(_plan_one(tone, options, plan_out, *budget.projection(), force=False))
        assert (entry["action"], entry["chunks"]) == ("transcribe", 1)  # noqa: PLR2004 -- fixture
        assert entry["estimated_audio_seconds"] >= 2  # noqa: PLR2004 -- fixture
        dest = Path(entry["output"])
        meta = LedgerMeta(tone, _sha256(tone), dest.stem, PROVIDER_GROQ, GROQ_DEFAULT_MODEL, "audio/wav", "auto")
        write_ledger_md_verified(dest, meta, "cached text")
        cached = asyncio.run(_plan_one(tone, options, plan_out, *budget.projection(), force=False))
        assert (cached["action"], cached["chunks"]) == ("skip", 0)
        dest.write_text(dest.read_text(encoding="utf-8").replace("<!-- transcription: ", "<!-- legacy-transcription: "), encoding="utf-8")
        assert _completed_output(dest, tone, _sha256(tone), options)  # pre-rename ledgers stay cache hits
    with patch.dict(os.environ, {"GROQ_API_KEY": "SECRET_CANARY"}):
        assert "SECRET_CANARY" not in json.dumps(_doctor())


def _self_check_pdf_pages(root: Path) -> None:
    # Real PDF fixtures exercise MuPDF's display list, not a mocked text extractor.
    invoice = "Short invoice"
    with pymupdf.open() as scanned, pymupdf.open() as document:  # type: ignore[no-untyped-call]
        scanned.new_page().insert_text((72, 72), "Scanned clause")
        image = scanned[0].get_pixmap()
        document.new_page().insert_text((72, 72), invoice)
        document.new_page()  # genuinely blank page must remain valid
        sparse = root / "sparse.pdf"
        document.save(sparse)
        result = _extract_pdf_pages(sparse)
        assert result.complete
        assert result.page_count == 2
        assert _extract_pdf_text(sparse, sparse.name)[1]
        page = document.new_page()
        page.insert_image(page.rect, pixmap=image)
        page.set_rotation(90)
        vector = document.new_page()
        vector.draw_rect((72, 72, 120, 120))
        hybrid = root / "hybrid.pdf"
        document.save(hybrid)
    result = _extract_pdf_pages(hybrid)
    assert result.incomplete_pages == (3, 4)
    assert not result.complete
    assert invoice in result.text
    text, complete = _extract_pdf_text(hybrid, hybrid.name)
    assert not complete
    assert "3, 4" in text  # noqa: PLR2004 -- expected page numbers
    assert invoice in text
    with pymupdf.open() as document:  # type: ignore[no-untyped-call]
        document.new_page()
        blank = root / "blank.pdf"
        document.save(blank)
    text, complete = _extract_pdf_text(blank, blank.name)
    assert complete
    assert text.strip()


if __name__ == "__main__":
    main()
