"""Offline tests: Groq is faked, sockets are blocked by pytest-socket (--disable-socket). Needs ffmpeg/ffprobe."""
import asyncio
import base64
import fcntl
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.client import IncompleteRead
from types import SimpleNamespace

import httpx2 as httpx  # openai's transport; imported before sockets are blocked
import openai
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def fake_groq(cli, monkeypatch, transport):
    client = openai.AsyncOpenAI(base_url="https://api.groq.com/openai/v1", api_key="fixture", max_retries=0,
                                http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    monkeypatch.setattr(cli.mod, "_get_groq_client", lambda name: client)


def sound(path, source, *arguments):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source, *arguments, str(path)], check=True)


def status_error(cls, code, headers=None, message="fixture"):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions")
    return cls(message, response=httpx.Response(code, headers=headers or {}, request=request), body=None)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))  # never the real user config
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))  # never the real spend ledger
    monkeypatch.setenv("GROQ_API_KEY", "SECRET_CANARY")
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "groq")  # the Groq tests below; the default chain has its own tests
    monkeypatch.delenv("TRANSCRIBE_ENV_FILE", raising=False)
    importlib.reload(importlib.import_module("transcribe.paths"))
    mod = importlib.reload(importlib.import_module("transcribe.cli"))
    real_client, uploads = mod._get_groq_client, []
    reply = {"value": "hola mundo"}

    async def create(**arguments):
        uploads.append(arguments["file"][0])
        if isinstance(reply["value"], Exception):
            raise reply["value"]
        return reply["value"]
    monkeypatch.setattr(mod, "_get_groq_client", lambda name: SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create))))
    tone = tmp_path / "tone.wav"
    sound(tone, "sine=d=2")

    def run(*argv, groq="hola mundo"):
        reply["value"] = groq
        monkeypatch.setattr(sys, "argv", ["transcribe", *argv])
        with pytest.raises(SystemExit) as e:
            mod.main()
        return e.value.code

    run.mod, run.uploads, run.tone, run.home, run.real_client = mod, uploads, tone, tmp_path, real_client
    return run


def envelope(capsys):
    out = capsys.readouterr().out
    assert "SECRET_CANARY" not in out
    env = json.loads(out)
    assert set(env) >= {"schema_version", "ok", "outcome", "exit_code", "data", "error"}
    if env["error"]:
        assert set(env["error"]) >= {"code", "message", "retryable", "write_happened", "next_step"}
    return env


def test_default_run_is_the_billed_upload(cli, capsys):
    # deliberate: a plain run executes (uploads and writes); --dry-run is the only preview
    assert cli(str(cli.tone), "-l", "es", "--json") == 0
    env = envelope(capsys)
    assert (env["ok"], env["outcome"]) == (True, "ok") and len(cli.uploads) == 1
    text = pathlib.Path(env["data"]["files"][0]["output"]).read_text()
    assert "<!-- transcription: " in text and text.rstrip().endswith("hola mundo")
    assert cli(str(cli.tone), "-l", "es", "--json") == 0 and len(cli.uploads) == 1  # finished output is skipped, nothing re-sent
    capsys.readouterr()


def test_dry_run_sends_nothing(cli, capsys):
    assert cli(str(cli.tone), "--dry-run", "--json") == 0
    env = envelope(capsys)
    assert env["outcome"] == "preview"
    assert cli.uploads == [] and env["data"]["totals"]["estimated_audio_seconds"] >= 2
    assert not (cli.home / "data" / "transcribe").exists() or not list((cli.home / "data" / "transcribe").glob("*.md"))


def test_usage_errors(cli, capsys):
    assert cli(str(cli.home / "missing.ogg"), "--json") == 2
    assert envelope(capsys)["exit_code"] == 2
    assert cli(str(cli.tone), "--bogus", "--json") == 2
    assert envelope(capsys)["error"]["code"] == "usage"


def test_usage_hint_and_aliases(cli, capsys):
    assert cli(str(cli.tone), "--lagn", "es", "--json") == 2
    error = envelope(capsys)["error"]
    assert "--lagn" in error["message"] and error["next_step"].startswith("Did you mean `transcribe ") and "--lang" in error["next_step"]
    assert cli(str(cli.tone), "-l", "es", "--json") == 0
    capsys.readouterr()
    assert cli(str(cli.tone), "--language", "es", "--no-cache", "--json") == 0  # --language is --lang, --no-cache is --force
    assert len(cli.uploads) == 2
    capsys.readouterr()


def test_auth_error_exit_3(cli, capsys):
    assert cli(str(cli.tone), "--json", groq=status_error(openai.AuthenticationError, 401)) == 3
    assert envelope(capsys)["outcome"] == "auth"


def test_no_groq_key_is_exit_3_like_no_gemini_key(cli, capsys, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY")
    assert cli(str(cli.tone), "--json") == 3
    env = envelope(capsys)
    assert env["outcome"] == "auth" and env["data"]["files"][0]["billed"] is False and cli.uploads == []


def test_provider_error_text_is_redacted(cli, capsys):
    echoed = "Invalid API Key SECRET_CANARY, Authorization: Bearer abcdefgh12345678, other gsk_0123456789abcdef"
    assert cli(str(cli.tone), "--json", groq=status_error(openai.PermissionDeniedError, 403, message=echoed)) == 6
    message = envelope(capsys)["error"]["message"]  # envelope() also asserts the key never reaches stdout
    assert "abcdefgh12345678" not in message and "gsk_0123456789abcdef" not in message and "[redacted]" in message


def test_a_control_character_in_the_context_or_the_text_is_dropped_not_an_error(cli, capsys, monkeypatch):
    for name in ("DATA_DIR", "CACHE_DIR"):  # the fixture does not reload durable.py
        monkeypatch.setattr(sys.modules["transcribe.durable"], name, getattr(cli.mod, name))
    assert cli(str(cli.tone), "--context", "a\x02b", "--json", groq="hola\x02 mundo") == 0
    assert "- **Context**: ab\n" in (text := pathlib.Path(envelope(capsys)["data"]["files"][0]["output"]).read_text()) and text.endswith("hola mundo\n")


def test_a_429_is_exit_6_with_a_durable_cooldown_and_the_next_run_exit_5(cli, capsys, monkeypatch):
    assert cli(str(cli.tone), "--json", groq=status_error(openai.RateLimitError, 429, {"retry-after": "120"})) == 6
    error = envelope(capsys)["error"]
    assert (error["retryable"], error["write_happened"]) == (False, "unknown") and "transcribe doctor" in error["next_step"]
    assert json.loads((cli.home / "state" / "transcribe" / "groq-keys.json").read_text())["GROQ_API_KEY"]["until"] > 0
    cli.uploads.clear()

    async def unexpected_work(*args, **kwargs):
        pytest.fail("cool-down must stop the run before processing media")

    monkeypatch.setattr(cli.mod, "_run", unexpected_work)
    assert cli(str(cli.tone), "--json") == 5 and cli.uploads == []  # nothing sent during the cool-down
    capsys.readouterr()


def test_upstream_5xx_exit_6_never_retried(cli, capsys):
    assert cli(str(cli.tone), "--json", groq=status_error(openai.InternalServerError, 502)) == 6
    env = envelope(capsys)
    assert (env["outcome"], env["error"]["code"], env["error"]["write_happened"], len(cli.uploads)) == ("unconfirmed", "upstream", "unknown", 1)


def connection_error(cause):
    error = openai.APIConnectionError(request=httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions"))
    error.__cause__ = cause  # what openai raises `from` its transport error
    return error


def test_connect_failure_is_not_billed_and_retryable(cli, capsys):
    assert cli(str(cli.tone), "--json", groq=connection_error(httpx.ConnectError("name resolution failed"))) == 4
    env = envelope(capsys)
    assert env["outcome"] == "unavailable" and env["error"]["retryable"] is True and env["error"]["write_happened"] is False
    assert env["data"]["files"][0]["billed"] is False


def test_lost_answer_after_upload_stays_unverified(cli, capsys):
    assert cli(str(cli.tone), "--json", groq=connection_error(httpx.ReadError("connection reset"))) == 6
    env = envelope(capsys)
    assert (env["outcome"], env["error"]["code"], env["error"]["write_happened"]) == ("unconfirmed", "upstream", "unknown")
    assert env["data"]["files"][0]["billed"] is None and env["error"]["retryable"] is False


@pytest.mark.parametrize("flag", ["--con", "--dry", "--js", "--lan", "--for"])
def test_abbreviated_flags_rejected(cli, capsys, flag):
    assert cli(str(cli.tone), flag, "--json") == 2
    capsys.readouterr()


def test_doctor_offline_names_only(cli, capsys):
    assert cli("--json", "doctor") == 0
    data = envelope(capsys)["data"]
    assert data["auth_source"] == "env" and data["secrets"]["names_present"] == ["GROQ_API_KEY"]
    assert set(data["exit_codes"]) >= {"0", "1", "2", "3", "4", "5"}


def test_help_non_empty(cli, capsys):
    assert cli("--help") == 0
    help_text = capsys.readouterr().out
    assert "Usage" in help_text and "Workshop vocabulary" in " ".join(help_text.split())
    assert str(cli.mod.DATA_DIR) not in help_text
    assert cli("doctor", "--help") == 0 and "--live" in capsys.readouterr().out


def test_self_check(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.mod, "_get_groq_client", cli.real_client)  # it builds a real client offline to check max_retries
    (tmp_path / "self").mkdir()
    cli.mod._self_check(tmp_path / "self")  # the built-in fixtures (PDF extraction, retries, legacy marker)


def test_self_check_ignores_a_configured_groq_key_list(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.mod, "_get_groq_client", cli.real_client)
    monkeypatch.setenv("GROQ_API_KEY_7", "other")
    monkeypatch.setenv("TRANSCRIBE_GROQ_KEYS", "GROQ_API_KEY_7,GROQ_API_KEY")  # a user's key list, not the fixture's single key
    (tmp_path / "self").mkdir()
    cli.mod._self_check(tmp_path / "self")


def test_settings_env_then_config_file_then_default(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("GROQ_API_KEY=from-file\n")
    (tmp_path / "transcribe").mkdir()
    (tmp_path / "transcribe/config").write_text(f'# comment\nTRANSCRIBE_ENV_FILE="{secrets}"\nGROQ_MAX_FILE_MB=10\nGROQ_API_KEY=ignored\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in ("TRANSCRIBE_ENV_FILE", "GROQ_MAX_FILE_MB", "GROQ_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    paths = importlib.reload(importlib.import_module("transcribe.paths"))
    runtime = importlib.import_module("transcribe.runtime")
    assert paths.SECRETS_FILE == secrets
    assert runtime.optional_text("GROQ_MAX_FILE_MB") == "10"
    assert runtime.optional_text("GROQ_API_KEY") is None  # secrets never come from the config file
    monkeypatch.setenv("GROQ_MAX_FILE_MB", "20")
    assert runtime.optional_text("GROQ_MAX_FILE_MB") == "20"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "none"))
    assert importlib.reload(paths).SECRETS_FILE is None


def test_timestamps_srt_and_output_file(cli, capsys):
    verbose = dict(text="hola mundo", segments=[{"start": 0.0, "end": 1.25, "text": " hola"}, {"start": 61.5, "end": 62.0, "text": "mundo "}])
    target = cli.home / "notes" / "voz.md"
    target.parent.mkdir()
    assert cli(str(cli.tone), "--timestamps", "-o", str(target), "--json", groq=verbose) == 0
    assert envelope(capsys)["data"]["files"][0]["output"] == str(target)
    assert target.read_text().rstrip().endswith("[00:00:00] hola\n[00:01:01] mundo")
    assert target.with_suffix(".srt").read_text() == "1\n00:00:00,000 --> 00:00:01,250\nhola\n\n2\n00:01:01,500 --> 00:01:02,000\nmundo\n"
    assert cli(str(cli.tone), "--timestamps", "-o", str(target), "--json", groq=verbose) == 0 and len(cli.uploads) == 1  # cached
    assert cli(str(cli.tone), "--timestamps", "--json") == 0 and len(cli.uploads) == 1  # the cache copy has its .srt too
    assert cli(str(cli.tone), "-o", str(target), "--json") == 0 and len(cli.uploads) == 2  # a plain run is not the timed output
    assert cli(str(cli.tone), str(cli.tone.parent), "-o", str(target), "--json") == 2  # one file name, several sources
    capsys.readouterr()
    assert cli.mod._shift_tsv("1.000\t2.000\thi", 10) == "11.000\t12.000\thi"


@pytest.mark.parametrize(("status", "headers", "body", "exit_code", "kind", "field"), [
    (200, {"content-type": "application/json"}, {"segments": [{"start": 0, "end": 1}]}, 4, "drift", "$.segments[0].text"),
    (401, {"content-type": "application/json"}, {"error": {"message": "API key expired"}}, 3, "auth", None),
    (403, {"content-type": "application/json"}, {"error": {"message": "Access forbidden"}}, 6, "unconfirmed", None),
    (403, {"cf-mitigated": "challenge"}, None, 6, "unconfirmed", None),
    (429, {"retry-after": "120"}, None, 6, "unconfirmed", None),
    (304, {}, None, 6, "unconfirmed", None),
    (404, {"content-type": "application/json"}, {"error": {"message": "no such model"}}, 4, "rejected", None),
])
def test_response_via_sdk(cli, capsys, monkeypatch, status, headers, body, exit_code, kind, field):
    calls = []

    async def transport(request):
        calls.append(request.url.path)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "whisper-large-v3-turbo"}]})
        if body is None:
            return httpx.Response(status, headers=headers, text="fixture")
        return httpx.Response(status, headers=headers, json=body)

    fake_groq(cli, monkeypatch, transport)
    assert cli(str(cli.tone), "--timestamps", "--json") == exit_code
    result = envelope(capsys)
    assert result["outcome"] == kind and result["error"]["code"] == ("upstream" if exit_code == 6 else kind)
    assert result["error"]["write_happened"] == ("unknown" if exit_code == 6 else kind == "drift")
    assert calls == ["/openai/v1/audio/transcriptions"]
    if field:
        assert field in result["error"]["message"] and "transcribe --timestamps" in result["error"]["message"]
        assert result["error"]["write_happened"] is True and not result["error"]["retryable"]
        assert "may have billed it" in result["error"]["next_step"]
    if status in (403, 429):
        assert "transcribe doctor --json" in result["error"]["next_step"]
        assert cli("doctor", "--json") == 0
        assert envelope(capsys)["data"]["cooldown_seconds_left"] > 0
        assert cli("doctor", "--live", "--json") == 5
        assert envelope(capsys)["error"]["write_happened"] is False
        assert calls == ["/openai/v1/audio/transcriptions"]
    if status == 401:
        assert "groq_keys" in result["error"]["next_step"]
    if status != 200:
        (cli.home / "state" / "transcribe" / "groq-keys.json").write_text("{}")  # the key is retried only after its wait
        assert cli("doctor", "--live", "--json") == 0
        assert envelope(capsys)["data"]["live"]["default_model_listed"] is True
        assert calls[-1] == "/openai/v1/models"


def test_models_drift_from_actual_sdk_shape(cli, capsys, monkeypatch):
    async def transport(request):
        return httpx.Response(200, json={"data": [{"model_name": "renamed"}]})

    fake_groq(cli, monkeypatch, transport)
    assert cli("doctor", "--json", "--live") == 4
    failure = envelope(capsys)["error"]
    assert failure["code"] == "drift" and "$.data[0].id" in failure["message"]
    assert "changed field" in failure["next_step"] and not failure["write_happened"]


def test_schema_replay_and_required_field_mutations():
    from copy import deepcopy

    from transcribe.response import violations

    samples = {
        "transcribe": [
            ({"text": "Example transcript"}, [("text",)]),
        ],
        "transcribe --timestamps": [
            ({"segments": [{"start": 0, "end": 0.5, "text": "Example segment"}], "text": "Example"},
             [("segments",), ("segments", 0, "start"), ("segments", 0, "end"), ("segments", 0, "text")]),
        ],
        "doctor --live": [
            ({"data": [{"id": "model-0"}]}, [("data",), ("data", 0, "id")]),
            ({"data": [{"id": "model-1", "owned_by": "provider"}]}, [("data",), ("data", 0, "id")]),
        ],
    }
    for command, payloads in samples.items():
        for payload, paths in payloads:
            assert list(violations(command, payload)) == []
            for path in paths:
                field = "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path)
                for wrong_type in (False, True):
                    changed = deepcopy(payload)
                    parent = changed
                    for part in path[:-1]:
                        parent = parent[part]
                    if wrong_type:
                        parent[path[-1]] = None
                    else:
                        del parent[path[-1]]
                    assert list(violations(command, changed)) == [(field, True)]
    assert list(violations("doctor --live", {"data": [{"id": "model", "owned_by": False}]})) == [
        ("$.data[0].owned_by", False)
    ]
    assert list(violations("doctor --live", {"data": [None]})) == [("$.data[0]", True)]
    for bad in (True, "0", float("inf"), float("nan")):
        result = list(violations("transcribe --timestamps", {"segments": [{"start": bad, "end": 1, "text": "x"}]}))
        assert result == [("$.segments[0].start", True)]


def test_optional_drift_keeps_timed_result(cli, capsys, monkeypatch):
    warnings = []
    monkeypatch.setattr(cli.mod.log, "warning", lambda *params: warnings.append(params[0] % params[1:]))
    reply = {"text": 2, "segments": [{"start": 0, "end": 1, "text": "example"}]}
    assert cli(str(cli.tone), "--timestamps", "--json", groq=reply) == 0
    assert envelope(capsys)["ok"] is True and len(cli.uploads) == 1
    assert any("$.text" in message and "optional" in message for message in warnings)


def test_local_pdf_metadata_and_legacy_cache(cli, capsys):
    source = cli.home / "document.pdf"
    with cli.mod.pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Local text")
        pdf.save(source)
    assert cli(str(source), "--json") == 0
    file = envelope(capsys)["data"]["files"][0]
    doc = pathlib.Path(file["output"])
    text = doc.read_text()
    assert "- **Provider**: pymupdf" in text and "- **Model**: local text extraction" in text
    assert text.endswith("Local text\n") and cli.uploads == []
    doc.write_text(text.replace("- **Provider**: pymupdf", "- **Provider**: groq"))
    assert cli(str(source), "--json") == 0
    assert envelope(capsys)["data"]["files"][0]["status"] == "skipped"


def test_selftest_live_cli(cli, capsys):
    assert cli("selftest", "--liv", "--json") == 2
    assert envelope(capsys)["outcome"] == "usage"
    assert cli("selftest", "--help") == 0 and "--live" in capsys.readouterr().out
    assert cli("selftest", "--live", "--json") == 0
    checks = {check["command"]: check["status"] for check in envelope(capsys)["data"]["checks"]}
    assert checks == {"doctor": "ok", "--dry-run": "ok", "PDF extraction": "ok",
                      "doctor --live": "n.a.", "media upload": "n.a."}


@pytest.mark.parametrize(("flags", "response_format"), [
    ((), "text"),
    (("--timestamps",), "verbose_json"),
])
def test_documented_groq_multipart_fields(cli, capsys, monkeypatch, flags, response_format):
    from email import policy
    from email.parser import BytesParser

    async def transport(request):
        assert request.method == "POST" and request.url.path == "/openai/v1/audio/transcriptions"
        header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
        parts = BytesParser(policy=policy.default).parsebytes(header + await request.aread()).iter_parts()
        fields = {part.get_param("name", header="content-disposition"): part for part in parts}
        file = fields.pop("file")
        assert file.get_content_type() == "audio/flac" and file.get_payload(decode=True).startswith(b"fLaC")
        assert {key: value.get_content() for key, value in fields.items()} == {
            "model": "whisper-large-v3-turbo", "language": "es", "prompt": "Example phrase",
            "response_format": response_format,
        }
        if response_format == "text":
            return httpx.Response(200, text="Example phrase")
        return httpx.Response(200, json={
            "text": "Example phrase", "segments": [{"start": 0, "end": 1, "text": "Example phrase"}],
        })

    fake_groq(cli, monkeypatch, transport)
    args = (str(cli.tone), "--json", "--lang", "es", "--context", "Example phrase", *flags)
    assert cli(*args, "--dry-run") == 0
    preview = envelope(capsys)["data"]["files"][0]["provider_request"]
    assert preview == {"file": "audio/flac", "model": "whisper-large-v3-turbo", "language": "es",
                       "prompt": "[provided]", "response_format": response_format}
    assert cli(*args) == 0
    assert envelope(capsys)["ok"] is True


def test_overlapping_provider_cooldown_preserves_longer_wait(cli, monkeypatch):
    monkeypatch.setattr(cli.mod.time, "time", lambda: 1000)
    cli.mod._provider_error(status_error(openai.RateLimitError, 429, {"retry-after": "7200"}), "GROQ_API_KEY")
    cli.mod._provider_error(status_error(openai.PermissionDeniedError, 403), "GROQ_API_KEY")
    assert cli.mod.groq_keys.wait_left() == 7200


def test_groq_organization_restricted_400_cools_the_key_a_day(cli, monkeypatch):
    monkeypatch.setattr(cli.mod.time, "time", lambda: 1000)
    error = cli.mod._provider_error(status_error(openai.BadRequestError, 400, message="Error code: 400 - {'error': {'code': 'organization_restricted'}}"), "GROQ_API_KEY")
    assert (error.exit_code, error.kind) == (3, "auth") and cli.mod.groq_keys.wait_left() == 86400
    plain = cli.mod._provider_error(status_error(openai.BadRequestError, 400), "GROQ_API_KEY")
    assert plain.kind == "rejected"  # any other 400 is still the request's fault


@pytest.mark.parametrize(("headers", "wait"), [({}, 3600), ({"retry-after": "30"}, 30)])
def test_groq_403_refusal_cools_the_key_an_hour_unless_retry_after(cli, monkeypatch, headers, wait):
    monkeypatch.setattr(cli.mod.time, "time", lambda: 1000)
    cli.mod._provider_error(status_error(openai.PermissionDeniedError, 403, headers), "GROQ_API_KEY")
    assert cli.mod.groq_keys.wait_left() == wait


def test_provider_halt_during_preparation_prevents_upload(cli, capsys, monkeypatch):
    prepare = cli.mod._prepare_groq_audio

    async def prepare_then_halt(path):
        prepared = await prepare(path)
        cli.mod._provider_error(status_error(openai.PermissionDeniedError, 403), "GROQ_API_KEY")
        return prepared

    monkeypatch.setattr(cli.mod, "_prepare_groq_audio", prepare_then_halt)
    assert cli(str(cli.tone), "--json") == 3
    result = envelope(capsys)
    assert result["error"]["code"] == "auth" and not result["error"]["write_happened"]
    assert cli.uploads == []


# --- Cloudflare first, local fallback, spend ledger (everything faked; the local engine is a real tiny script) ---

@pytest.fixture
def cf(cli, monkeypatch):
    for name, value in (("CLOUDFLARE_WORKERS_AI_TOKEN", "CF_CANARY"), ("CLOUDFLARE_ACCOUNT_ID", "acct")):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "cloudflare,local")  # the Cloudflare tests name their chain; the built-in default is Gemini
    engine = cli.home / "engine.py"
    engine.write_text("import sys, pathlib\npathlib.Path(sys.argv[2]).write_text(('hola local ' + ' '.join(sys.argv[3:])).strip())\n")
    monkeypatch.setenv("TRANSCRIBE_LOCAL_CMD", f"{sys.executable} {engine} {{input}} {{output}} {{language}}")
    calls, reply = [], {"value": (200, {"success": True, "result": {"text": " hola cf", "usage": {"neurons": 5.0}}})}

    def post(model, payload, credentials):
        calls.append((model, payload))
        return reply["value"]

    monkeypatch.setattr(cli.mod, "_cf_post", post)
    cli.cf_calls, cli.cf_reply = calls, reply
    return cli


def ledger(cli):
    return json.loads((cli.home / "state" / "transcribe" / "cloudflare-ledger.json").read_text())


def body(env):
    return pathlib.Path(env["data"]["files"][0]["output"]).read_text()


def test_cloudflare_chain_records_neurons(cf, capsys):
    assert cf(str(cf.tone), "-l", "es", "-c", "Ana", "--json") == 0
    env = envelope(capsys)
    text = body(env)
    assert "- **Provider**: cloudflare" in text and text.rstrip().endswith("hola cf")
    model, payload = cf.cf_calls[0]
    assert model == "@cf/openai/whisper-large-v3-turbo"
    assert payload["language"] == "es" and payload["initial_prompt"] == "Ana" and payload["audio"]
    assert sum(ledger(cf)["days"].values()) == 5.0 and cf.uploads == []  # real neurons from the reply; Groq untouched


def test_cloudflare_failure_falls_back_to_local(cf, capsys):
    cf.cf_reply["value"] = (401, {"success": False, "errors": [{"code": 10000, "message": "Authentication error CF_CANARY"}]})
    assert cf(str(cf.tone), "-l", "es", "--json") == 0
    text = body(envelope(capsys))
    assert "- **Provider**: local" in text and text.rstrip().endswith("hola local es") and len(cf.cf_calls) == 1


def test_free_allowance_is_used_first_then_cap_decides(cf, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_CF_MONTHLY_CAP_USD", "0")
    cf.mod.budget.adjust(cf.mod.budget.projection()[1], 9_990)  # 2 s of audio is 1.6 neurons: still inside the free 10,000
    assert cf(str(cf.tone), "-l", "es", "--json") == 0
    assert "- **Provider**: cloudflare" in body(envelope(capsys))
    cf.mod.budget.adjust(cf.mod.budget.projection()[1], 100)  # now past the allowance: a cap of 0 refuses, a cap of 1 USD allows
    assert cf(str(cf.tone), "-l", "es", "--json", "--force") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and len(cf.cf_calls) == 1
    monkeypatch.setenv("TRANSCRIBE_CF_MONTHLY_CAP_USD", "1")
    assert cf(str(cf.tone), "-l", "es", "--json", "--force") == 0
    assert "- **Provider**: cloudflare" in body(envelope(capsys)) and len(cf.cf_calls) == 2


def test_free_plan_error_blocks_cloudflare_for_the_day(cf, capsys):
    cf.cf_reply["value"] = (429, {"success": False, "errors": [{"code": 3036, "message": "daily free allocation used up"}]})
    assert cf(str(cf.tone), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and len(cf.cf_calls) == 1
    assert ledger(cf)["blocked_day"]
    assert cf(str(cf.tone), "--json", "--force") == 0 and len(cf.cf_calls) == 1  # not asked again today
    capsys.readouterr()


def test_both_providers_failing_reports_both(cf, capsys, monkeypatch):
    cf.cf_reply["value"] = (500, {"success": False, "errors": []})
    monkeypatch.setenv("TRANSCRIBE_LOCAL_CMD", f"{sys.executable} -c 'raise SystemExit(3)'")
    assert cf(str(cf.tone), "--json") == 6  # the local engine failed too, but the upload before it may have been billed
    message = envelope(capsys)["error"]["message"]
    assert "cloudflare:" in message and "local:" in message and "exit 3" in message


def test_dry_run_names_provider_and_cost(cf, capsys):
    assert cf(str(cf.tone), "--dry-run", "--json") == 0
    entry = envelope(capsys)["data"]["files"][0]
    assert entry["provider"] == "cloudflare" and entry["estimated_cost_usd"] == 0 and entry["estimated_neurons"] > 1
    assert cf.cf_calls == []


def test_provider_flags(cf, capsys):
    assert cf(str(cf.tone), "--model", "x", "--json") == 2  # a model id only means something for one provider
    assert "--provider" in envelope(capsys)["error"]["message"]
    assert cf(str(cf.tone), "--provider", "nope", "--json") == 2
    capsys.readouterr()
    assert cf(str(cf.tone), "--provider", "local", "--json") == 0 and cf.cf_calls == []
    assert "- **Provider**: local" in body(envelope(capsys))


def test_only_the_broad_cloudflare_api_token_sends_nothing_to_cloudflare(cf, capsys, monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_WORKERS_AI_TOKEN")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "BROAD_CANARY")  # the all-powerful token must never stand in for the narrow Workers AI one
    assert cf(str(cf.tone), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and cf.cf_calls == []


def test_ledger_math(cf):
    b = cf.mod.budget
    assert b.allows(60, cap_usd=0, free=10_000)
    b.adjust(b.projection()[1], 9_990)
    assert not b.allows(60, cap_usd=0, free=10_000) and b.allows(60, cap_usd=1, free=10_000)
    b.adjust(b.projection()[1], 5_000)  # 4,990 paid neurons
    assert b.summary(cap_usd=1, free=10_000)["paid_usd_this_month"] == round(4_990 * b.USD_PER_NEURON, 4)


def test_text_flag_prints_only_the_transcript(cf, capsys):
    assert cf(str(cf.tone), "--text") == 0
    assert capsys.readouterr().out == "hola cf\n"  # no header, no progress line on stdout
    assert cf(str(cf.tone), "--text") == 0 and len(cf.cf_calls) == 1  # the cached .md answers the second call
    assert capsys.readouterr().out == "hola cf\n"
    assert cf(str(cf.tone), "--text", "--json") == 2
    capsys.readouterr()


def test_network_failures_fall_back_and_count_only_what_may_have_been_sent(cf, capsys, monkeypatch):
    import urllib.error

    def refuse(*_args):
        raise urllib.error.URLError(ConnectionRefusedError())  # nothing left this machine

    monkeypatch.setattr(cf.mod, "_cf_post", refuse)
    assert cf(str(cf.tone), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and sum(ledger(cf)["days"].values()) == 0

    def lose_answer(*_args):
        raise urllib.error.URLError(ConnectionResetError())  # a reset can occur after sending the audio

    monkeypatch.setattr(cf.mod, "_cf_post", lose_answer)
    assert cf(str(cf.tone), "--json", "--force") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and sum(ledger(cf)["days"].values()) > 1  # worst case counted


def cut_answer(*_args, **_kwargs):
    raise IncompleteRead(b"{", 100)  # not an OSError


def test_an_answer_cut_half_way_is_a_lost_answer_not_a_local_error(cf, capsys, monkeypatch):
    monkeypatch.setattr(cf.mod, "_cf_post", cut_answer)
    assert cf(str(cf.tone), "--json", "--provider", "cloudflare") == 6
    env = envelope(capsys)
    assert (env["outcome"], env["error"]["write_happened"], env["error"]["retryable"], env["data"]["files"][0]["billed"]) == ("unconfirmed", "unknown", False, None)
    monkeypatch.setattr(cf.mod, "_gemini_http", cut_answer)
    with pytest.raises(cf.mod.ProviderError) as lost:
        asyncio.run(cf.mod._gemini_call("key", "https://example.invalid", b"", 1))
    assert (lost.value.exit_code, lost.value.kind, lost.value.billed) == (6, "write_unverified", None)


def test_batch_preview_consumes_balance_without_writing(cf, capsys, monkeypatch):
    second = cf.tone.with_name("second.wav")
    second.write_bytes(cf.tone.read_bytes())
    monkeypatch.setenv("TRANSCRIBE_CF_MONTHLY_CAP_USD", "0")
    monkeypatch.setenv("TRANSCRIBE_CF_FREE_NEURONS", "2")
    assert cf(str(cf.tone), str(second), "--dry-run", "--vad", "--json") == 0
    data = envelope(capsys)["data"]
    first, last = data["files"]
    assert (first["provider"], last["provider"]) == ("cloudflare", "local")
    assert first["provider_request"]["vad_filter"] is True
    assert "language" not in first["provider_request"] and "initial_prompt" not in first["provider_request"]
    assert cf.cf_calls == [] and not (cf.home / "state").exists()


def test_concurrent_calls_cannot_reserve_same_neurons(cf):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        reservations = list(pool.map(lambda _: cf.mod.budget.reserve(2, cap_usd=0, free=3), range(8)))
    assert sum(day is not None for day in reservations) == 1
    assert sum(ledger(cf)["days"].values()) == 2


def test_duration_windows_match_preview_and_requests(cf, capsys, monkeypatch):
    monkeypatch.setattr(cf.mod, "_STT_WINDOW_SECONDS", 1)
    assert cf(str(cf.tone), "--dry-run", "--vad", "--json") == 0
    assert envelope(capsys)["data"]["files"][0]["chunks"] == 2
    assert cf(str(cf.tone), "--vad", "--json") == 0
    assert len(cf.cf_calls) == 2
    assert all(payload["vad_filter"] is True for _, payload in cf.cf_calls)


def test_vad_change_refreshes_cache(cf, capsys):
    assert cf(str(cf.tone), "--text") == 0
    assert cf(str(cf.tone), "--text", "--vad") == 0
    assert cf(str(cf.tone), "--text", "--vad") == 0
    capsys.readouterr()
    assert len(cf.cf_calls) == 2 and cf.cf_calls[-1][1]["vad_filter"] is True


@pytest.mark.parametrize("contents", ["bad json", "[]", '{"days":{"2026-11-30":NaN}}'])
def test_corrupt_ledger_disables_cloudflare(cf, capsys, contents):
    path = cf.home / "state" / "transcribe" / "cloudflare-ledger.json"
    path.parent.mkdir(parents=True)
    path.write_text(contents)
    assert cf(str(cf.tone), "--dry-run", "--json") == 0
    assert envelope(capsys)["data"]["files"][0]["provider"] == "local"
    assert cf(str(cf.tone), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys))
    assert not cf.cf_calls and path.read_text() == contents


# --- Groq multi-key fallback: Groq keys first, then Cloudflare, then local ---

@pytest.fixture
def multikey(cf, monkeypatch):
    """Two extra keys plus the default GROQ_API_KEY in the environment; chain groq,cloudflare,local."""
    base, replies, seen = "GROQ_API_KEY", {"GROQ_API_KEY_2": "uno", "GROQ_API_KEY_3": "dos"}, []
    for name in (base, *replies):
        monkeypatch.setenv(name, f"VALUE_{name}")
    monkeypatch.setenv("TRANSCRIBE_GROQ_KEYS", ",".join(replies))
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "groq,cloudflare,local")

    def client(name):
        async def create(**arguments):
            seen.append(name)
            if isinstance(replies[name], Exception):
                raise replies[name]
            return replies[name]
        return SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))

    monkeypatch.setattr(cf.mod, "_get_groq_client", client)
    cf.replies, cf.seen = replies, seen
    return cf


def groq_keys_doctor(cli, capsys):
    assert cli("doctor", "--json") == 0
    out = capsys.readouterr().out
    assert "VALUE_" not in out  # names only
    return {row["name"]: row for row in json.loads(out)["data"]["groq_keys"]}


def test_429_moves_to_the_next_key_and_cools_the_limited_one(multikey, capsys):
    multikey.replies["GROQ_API_KEY_2"] = status_error(openai.RateLimitError, 429, {"retry-after": "120"})
    assert multikey(str(multikey.tone), "--json") == 0
    text = body(envelope(capsys))
    assert "- **Provider**: groq" in text and text.rstrip().endswith("dos")
    assert multikey.seen == ["GROQ_API_KEY_2", "GROQ_API_KEY_3"] and multikey.cf_calls == []
    keys = groq_keys_doctor(multikey, capsys)
    assert (keys["GROQ_API_KEY_2"]["cooling"], keys["GROQ_API_KEY_2"]["reason"]) == (True, "rate_limited")
    assert 0 < keys["GROQ_API_KEY_2"]["seconds_left"] <= 120 and keys["GROQ_API_KEY_3"]["cooling"] is False
    multikey.seen.clear()  # a separate invocation skips the cooling key without calling it
    assert multikey(str(multikey.tone), "--force", "--json") == 0 and multikey.seen == ["GROQ_API_KEY_3"]
    capsys.readouterr()


def test_401_skips_the_key_and_doctor_says_so(multikey, capsys):
    multikey.replies["GROQ_API_KEY_2"] = status_error(openai.AuthenticationError, 401)
    assert multikey(str(multikey.tone), "--json") == 0
    assert body(envelope(capsys)).rstrip().endswith("dos") and multikey.seen == ["GROQ_API_KEY_2", "GROQ_API_KEY_3"]
    assert groq_keys_doctor(multikey, capsys)["GROQ_API_KEY_2"]["reason"] == "refused"


def test_all_keys_cooling_falls_to_cloudflare(multikey, capsys):
    for name in multikey.replies:
        multikey.replies[name] = status_error(openai.RateLimitError, 429, {"retry-after": "60"})
    assert multikey(str(multikey.tone), "--json") == 0
    assert "- **Provider**: cloudflare" in body(envelope(capsys)) and len(multikey.cf_calls) == 1
    assert multikey.seen == ["GROQ_API_KEY_2", "GROQ_API_KEY_3"]
    multikey.seen.clear()  # both keys are cooling now: no Groq call at all, Cloudflare again
    assert multikey(str(multikey.tone), "--force", "--json") == 0
    assert multikey.seen == [] and len(multikey.cf_calls) == 2


def test_base_key_stays_out_of_the_default_chain(multikey, monkeypatch, capsys):
    assert multikey.mod._chain(None) == ("groq", "cloudflare", "local")  # what the env above asks for
    monkeypatch.delenv("TRANSCRIBE_PROVIDERS")
    assert multikey.mod._chain(None) == ("gemini",)  # the built-in default has no Whisper at all
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "groq,cloudflare,local")
    multikey.replies["GROQ_API_KEY_2"] = multikey.replies["GROQ_API_KEY_3"] = status_error(openai.RateLimitError, 429)
    assert multikey(str(multikey.tone), "--json") == 0  # every extra key limited: Cloudflare, never the default key
    assert "GROQ_API_KEY" not in multikey.seen and set(multikey.seen) == {"GROQ_API_KEY_2", "GROQ_API_KEY_3"}
    capsys.readouterr()
    assert "GROQ_API_KEY" not in groq_keys_doctor(multikey, capsys)


def test_long_audio_picks_a_key_per_chunk(multikey, monkeypatch, capsys):
    long = multikey.home / "long.wav"
    sound(long, "sine=d=20")
    monkeypatch.setattr(multikey.mod, "_max_bytes", lambda provider="groq": 30_000)  # force several upload chunks
    multikey.replies["GROQ_API_KEY_2"] = status_error(openai.RateLimitError, 429, {"retry-after": "120"})
    assert multikey(str(long), "--json") == 0
    assert "- **Provider**: groq" in body(envelope(capsys))
    assert multikey.seen.count("GROQ_API_KEY_3") > 1 and multikey.seen.count("GROQ_API_KEY_2") == 1  # the limited key is tried once


# --- Gemini only: the whole audio on one model (30-min pieces past an hour), stream-copied, validated, several keys (HTTP faked; the local engine is a real tiny script) ---

KEY1, KEY2 = "AIzaGEMINI_CANARY_0123456789", "AIzaGEMINI_CANARY_SECOND_9876"


def gemini_reply(text="[00:00] hola gemini", reason="STOP"):
    return 200, {}, {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": reason}], "usageMetadata": {"totalTokenCount": 80}}


def busy(status=503):
    return status, {}, {"error": {"message": f"x {KEY1}", "status": "UNAVAILABLE"}}


@pytest.fixture
def gem(cli, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY1)
    monkeypatch.setenv("GEMINI_API_KEY_2", KEY2)
    monkeypatch.setenv("TRANSCRIBE_GEMINI_KEYS", "GEMINI_API_KEY,GEMINI_API_KEY_2")
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini,local")
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "gemini-3.5-flash-lite:15")  # one model: the chain has its own tests
    engine = cli.home / "engine.py"
    engine.write_text("import sys, pathlib\npathlib.Path(sys.argv[2]).write_text('hola local')\n")
    monkeypatch.setenv("TRANSCRIBE_LOCAL_CMD", f"{sys.executable} {engine} {{input}} {{output}} {{language}}")
    calls, sleeps, models, timeouts, state = [], [], [], [], {"generate": gemini_reply()}  # generate: a reply tuple, or a function (key, request, size) -> reply

    def http(method, url, headers, data=None, timeout=300):
        assert method == "POST" and url.endswith(":generateContent") and headers["x-goog-api-key"] in (KEY1, KEY2)
        request = json.loads(data)
        timeouts.append(timeout)
        calls.append((headers["x-goog-api-key"], request))
        state["model"] = url.rsplit("/", 1)[1].split(":")[0]  # the model of the request being answered
        models.append(state["model"])
        size = len(base64.b64decode(request["contents"][0]["parts"][0]["inline_data"]["data"]))
        reply = state["generate"]
        return reply(headers["x-goog-api-key"], request, size) if callable(reply) else reply

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(cli.mod, "_gemini_http", http)
    monkeypatch.setattr(cli.mod.asyncio, "sleep", no_sleep)
    long = cli.home / "long.wav"  # 7 s: with 3 s pieces, [0-3] and [3-7]
    sound(long, "sine=d=7")
    cli.gem_calls, cli.gem_sleeps, cli.gem_models, cli.gem_timeouts, cli.gem_state, cli.long = calls, sleeps, models, timeouts, state, long

    def two_pieces():  # the 7 s file counts as "long": [0-3] and [3-7]
        monkeypatch.setattr(cli.mod, "_GEMINI_WHOLE_SECONDS", 5)
        monkeypatch.setattr(cli.mod, "_GEMINI_PIECE_SECONDS", 3)
        monkeypatch.setattr(cli.mod, "_GEMINI_MIN_PIECE_SECONDS", 2)

    cli.two_pieces = two_pieces
    return cli


def gem_state_file(gem):
    return json.loads((gem.home / "state" / "transcribe" / "gemini-keys.json").read_text())


def test_gemini_success_is_one_stream_copied_piece_without_stamps_or_tags(gem, capsys):
    gem.gem_state["generate"] = gemini_reply("[00:00] hola gemini\n[00:20] [MUSIC]\n[00:21] <noise> adios [00:22] amigo")
    assert gem(str(gem.tone), "-l", "es", "-c", "Ana", "--json") == 0
    text = body(envelope(capsys))
    assert "- **Provider**: gemini" in text and "- **Model**: gemini-3.5-flash-lite" in text and text.rstrip().endswith("hola gemini\nadios amigo")
    assert len(gem.gem_calls) == 1
    request = gem.gem_calls[0][1]
    audio, prompt = request["contents"][0]["parts"]
    assert request["generationConfig"] == {"temperature": 0, "maxOutputTokens": 65536} and audio["inline_data"]["mime_type"] == "audio/wav"
    assert base64.b64decode(audio["inline_data"]["data"])[:4] == b"RIFF"  # the original wav bytes, not a FLAC re-encode
    assert "verbatim" in prompt["text"] and "[mm:ss]" in prompt["text"] and "language is es" in prompt["text"] and "Ana" in prompt["text"]
    assert gem(str(gem.tone), "-l", "es", "-c", "Ana", "--json") == 0 and len(gem.gem_calls) == 1  # cached like any provider
    capsys.readouterr()


def test_non_speech_tags_go_in_any_case_and_bracketed_speech_stays(gem):
    text = "[00:00] hola [beep] [Beep] (pitido) [noise] [BEEP] <Noise> [Ana] (dijo que si) [beeps] adios"
    assert gem.mod._gemini_output(text, 5, timestamps=False) == "hola [Ana] (dijo que si) adios"


def test_gemini_windows_are_the_whole_audio_up_to_an_hour_then_30_min_pieces():
    from transcribe.cli import gemini_windows
    assert gemini_windows(75) == [(0, 75)] and gemini_windows(3600) == [(0, 3600)]
    assert gemini_windows(3620) == [(0, 1800), (1800, 3620)]
    assert gemini_windows(3630) == [(0, 1800), (1800, 3600), (3600, 3630)]
    windows = gemini_windows(170 * 60)  # the 2 h 50 call
    assert len(windows) == 6 and windows[0] == (0, 1800) and windows[-1] == (9000, 10200)
    assert gemini_windows(5420) == [(0, 1800), (1800, 3600), (3600, 5420)]


def test_gemini_sends_the_whole_audio_to_one_model_in_one_request_and_the_header_names_it(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "big:5,small:15")
    assert gem(str(gem.long), "--json") == 0
    text = body(envelope(capsys))
    assert len(gem.gem_calls) == 1 and gem.gem_models == ["big"]  # 7 s: one request, the best model
    assert "- **Provider**: gemini" in text and "- **Model**: big\n" in text


def test_gemini_pieces_join_on_one_clock_and_stamps_follow_only_timestamps(gem, capsys):
    gem.two_pieces()
    gem.gem_state["generate"] = lambda key, request, size: gemini_reply("[00:00] Ana: alfa" if size < 300_000 else "[00:01] Ana: beta")  # 3 s vs 4 s of wav
    assert gem(str(gem.long), "--json") == 0
    assert body(envelope(capsys)).rstrip().endswith("Ana: alfa\nAna: beta") and len(gem.gem_calls) == 2
    assert {k for k, _ in gem.gem_calls} == {KEY1, KEY2}  # the second piece takes the other key, its slot is free
    first, second = (c[1]["contents"][0]["parts"][1]["text"] for c in gem.gem_calls)
    assert "next part" not in first and "next part" in second and "Speakers so far: Ana" in second and "Ana: alfa" in second  # told how the piece before ended
    assert gem(str(gem.long), "--timestamps", "--json") == 0
    env = envelope(capsys)
    assert body(env).rstrip().endswith("[00:00:00] Ana: alfa\n[00:00:04] Ana: beta")  # the second piece starts at 3 s
    srt = pathlib.Path(env["data"]["files"][0]["output"]).with_suffix(".srt").read_text()
    assert "00:00:00,000 --> 00:00:03,000\nAna: alfa" in srt and "00:00:04,000 --> 00:00:07,000\nAna: beta" in srt


def test_gemini_piece_too_big_for_one_request_is_halved_on_the_same_model(gem, capsys, monkeypatch):
    monkeypatch.setattr(gem.mod, "_GEMINI_INLINE_MAX", 400_000)  # the 7 s wav is 617 kB
    monkeypatch.setattr(gem.mod, "_GEMINI_MIN_PIECE_SECONDS", 1)
    assert gem(str(gem.long), "--json") == 0
    capsys.readouterr()
    assert len(gem.gem_calls) == 2 and len(set(gem.gem_models)) == 1


def test_gemini_requests_of_one_key_are_spaced_4_s(gem, capsys, monkeypatch):
    gem.two_pieces()
    monkeypatch.setenv("TRANSCRIBE_GEMINI_KEYS", "GEMINI_API_KEY")
    monkeypatch.setattr(gem.mod, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: 100.0}))  # a stopped clock: the gap is exact on a busy machine too
    assert gem(str(gem.long), "--json") == 0
    capsys.readouterr()
    assert [k for k, _ in gem.gem_calls] == [KEY1, KEY1] and gem.gem_sleeps == [0, 4]


def test_gemini_requests_are_spaced_by_the_rpm_of_their_model(gem, capsys, monkeypatch):
    gem.two_pieces()
    monkeypatch.setenv("TRANSCRIBE_GEMINI_KEYS", "GEMINI_API_KEY")
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "big:5,small:15")
    monkeypatch.setattr(gem.mod, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: 100.0}))  # a stopped clock: the gap is exact on a busy machine too
    assert gem(str(gem.long), "--json") == 0
    capsys.readouterr()
    assert gem.gem_models == ["big", "big"] and gem.gem_sleeps == [0, 12]  # 5 a minute: 12 s apart


DAILY = (429, {}, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "q", "details": [{"violations": [{"quotaId": "RequestsPerDay"}]}]}})


def test_gemini_failover_uses_every_key_of_the_best_model_before_stepping_down(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "big:5,small:15")
    gem.gem_state["generate"] = lambda key, request, size: DAILY if key == KEY1 and gem.gem_state["model"] == "big" else gemini_reply()
    assert gem(str(gem.tone), "--json") == 0
    text = body(envelope(capsys))
    assert "- **Model**: big" in text and [(k, m) for (k, _), m in zip(gem.gem_calls, gem.gem_models, strict=True)] == [(KEY1, "big"), (KEY2, "big")]
    assert set(gem_state_file(gem)) == {"GEMINI_API_KEY:big"}  # the daily limit of one key on one model cools nothing else
    gem.gem_state["generate"] = lambda key, request, size: DAILY if gem.gem_state["model"] == "big" else gemini_reply()
    gem.gem_models.clear()
    assert gem(str(gem.tone), "--json", "--force") == 0
    assert "- **Model**: small" in body(envelope(capsys)) and gem.gem_models == ["big", "small"]  # KEY1/big was cooling: KEY2 tried big, then small
    assert set(gem_state_file(gem)) == {"GEMINI_API_KEY:big", "GEMINI_API_KEY_2:big"}
    gem.gem_models.clear()
    assert gem(str(gem.tone), "--json", "--force") == 0 and gem.gem_models == ["small"]  # a later run skips the cooled model


def test_gemini_model_flag_replaces_the_chain(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "big:5,small:15")
    assert gem(str(gem.tone), "--json", "--provider", "gemini", "--model", "other") == 0
    assert "- **Model**: other" in body(envelope(capsys)) and gem.gem_models == ["other"]


@pytest.mark.parametrize("lang", [" es , ro "])
def test_gemini_comma_languages_become_a_mixed_speech_hint(gem, capsys, lang):
    assert gem(str(gem.tone), "-l", lang, "-c", "Ana", "--json") == 0
    capsys.readouterr()
    prompt = gem.gem_calls[0][1]["contents"][0]["parts"][1]["text"]
    assert "Speakers use es and ro (ISO codes or names), often mixed in the same sentence." in prompt and "Ana" in prompt and "language is" not in prompt
    assert gem.mod._gemini_language_hint("es,ro,en").startswith(" Speakers use es, ro and en ")


def test_transcribe_lang_is_the_default_hint_and_the_flag_overrides_it(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_LANG", "es,ro")
    assert gem(str(gem.tone), "--json") == 0
    capsys.readouterr()
    assert "Speakers use es and ro" in gem.gem_calls[0][1]["contents"][0]["parts"][1]["text"]
    assert gem(str(gem.tone), "--json", "-l", "en", "--force") == 0
    capsys.readouterr()
    assert "The main language is en." in gem.gem_calls[1][1]["contents"][0]["parts"][1]["text"]


def test_gemini_prompt_always_says_spanish_romanian_english_or_a_mix_and_no_language_is_detected(gem, capsys):
    assert gem(str(gem.tone), "--json") == 0
    capsys.readouterr()
    assert "Spanish, Romanian or English, or a mix of them" in gem.gem_calls[0][1]["contents"][0]["parts"][1]["text"]


def test_comma_languages_are_left_to_auto_detect_by_the_other_engines(cli, capsys):
    assert cli(str(cli.tone), "--json", "-l", "es,ro", "--dry-run") == 0
    request = envelope(capsys)["data"]["files"][0]["provider_request"]
    assert "language" not in request
    assert cli(str(cli.tone), "--json", "-l", "es", "--dry-run") == 0 and envelope(capsys)["data"]["files"][0]["provider_request"]["language"] == "es"


@pytest.mark.parametrize(("text", "finish", "seconds", "problem"), [
    ("hola", "MAX_TOKENS", 10, "finishReason MAX_TOKENS"),
    ("  ", "STOP", 10, "empty"),
    ("hola amigos", "STOP", 120, "no stamps in 120 s"),
    ("hola amigos", "STOP", 90, None),  # short clips need no stamps
    ("[00:00] hola\n[03:00] adios", "STOP", 100, "stamp 180 s past the end"),
    ("[00:00] hola\n[01:00] adios", "STOP", 600, None),  # an early last stamp is a quiet tail
    ("[00:00] hola\n[19:17:76] adios", "STOP", 100, None),  # seconds above 59 are not a stamp
    ("[00:00] uno dos tres cuatro cinco\n" * 4, "STOP", 100, "line repeated"),
    ("[00:00] uno dos tres cuatro cinco\n" * 3 + "[00:30] otra cosa distinta aqui", "STOP", 100, None),  # three times is a real menu
    ("[00:00] uno dos tres cuatro cinco\n" + "[00:10] a b c d e f\n[00:20] uno dos tres cuatro cinco\n[00:30] g h i j k\n" * 2 + "[00:40] uno dos tres cuatro cinco\n[00:50] l m n o p\n[01:00] uno dos tres cuatro cinco", "STOP", 100, "line repeated"),
    ("[00:00] uno dos tres cuatro cinco\n" + "".join(f"[01:{i:02d}] palabra{i} uno dos tres cuatro\n" for i in range(20)) + "[00:30] uno dos tres cuatro cinco\n[00:40] uno dos tres cuatro cinco\n[00:50] uno dos tres cuatro cinco", "STOP", 100, None),  # 4 of 24 lines
])
def test_gemini_problem_rules(gem, text, finish, seconds, problem):
    found = gem.mod._gemini_problem(text, finish, seconds)
    assert (found is None) if problem is None else (found or "").startswith(problem)


@pytest.mark.parametrize("reply", [
    gemini_reply("[00:00] cortado", "MAX_TOKENS"),
    gemini_reply("", "STOP"),
    (200, {}, {"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}}),
    (400, {}, {"error": {"message": "bad audio"}}),
])
def test_gemini_answer_that_cannot_be_trusted_ends_that_model_at_once_and_the_chain_falls_to_local(gem, capsys, reply):
    gem.gem_state["generate"] = reply
    assert gem(str(gem.tone), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and len(gem.gem_calls) == 1  # no retry of a bad answer
    assert not [s for s in gem.gem_sleeps if s >= 1]  # no wait before the next model


@pytest.mark.parametrize("failure", [busy(503), busy(408), "timeout"])
def test_gemini_5xx_or_timeout_asks_the_same_model_again_with_a_growing_wait(gem, capsys, failure):
    answers = iter([failure, failure, gemini_reply("[00:00] por fin")])

    def generate(key, request, size):
        answer = next(answers)
        if answer == "timeout":
            raise TimeoutError("timed out")
        return answer

    gem.gem_state["generate"] = generate
    assert gem(str(gem.tone), "--json") == 0
    text = body(envelope(capsys))
    assert "- **Provider**: gemini" in text and text.rstrip().endswith("por fin") and len(gem.gem_calls) == 3
    assert len(set(gem.gem_models)) == 1 and [s for s in gem.gem_sleeps if s >= 10] == [10, 20]  # same model, 10 s then 20 s; no model was dropped
    assert not (gem.home / "state" / "transcribe" / "gemini-keys.json").exists()  # nothing is cooled for the next run


def test_gemini_model_that_keeps_failing_restarts_the_whole_audio_on_the_next_model_and_never_mixes(gem, capsys, monkeypatch):
    gem.two_pieces()
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "big:5,small:15")

    def generate(key, request, size):
        if gem.gem_state["model"] == "big":  # the first piece works, the second never answers
            return gemini_reply("[00:00] BIG uno") if size < 300_000 else busy(503)
        return gemini_reply("[00:00] small uno" if size < 300_000 else "[00:01] small dos")

    gem.gem_state["generate"] = generate
    assert gem(str(gem.long), "--json") == 0
    text = body(envelope(capsys))
    assert text.rstrip().endswith("small uno\nsmall dos") and "BIG" not in text and "- **Model**: small\n" in text
    attempts = gem.mod._GEMINI_ATTEMPTS
    assert gem.gem_models == ["big"] + ["big"] * attempts + ["small", "small"]  # piece 1 on big, piece 2 retried on big, then the whole audio again on small


def test_gemini_every_model_failing_names_each_and_exits_with_the_last_kind(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "big:5,small:15")
    gem.gem_state["generate"] = busy(503)
    assert gem(str(gem.tone), "--json") == 6
    message = envelope(capsys)["error"]["message"]
    assert "big: Gemini answered HTTP 503" in message and "small: Gemini answered HTTP 503" in message


def test_by_default_one_model_hears_the_audio_and_no_other_engine_steps_in(gem, cf, capsys, monkeypatch):
    monkeypatch.delenv("TRANSCRIBE_PROVIDERS")
    assert gem.mod._chain(None) == ("gemini",)
    gem.gem_state["generate"] = busy(503)
    for flags in ((), ("-l", "es"), ("-l", "ro")):
        assert gem(str(gem.tone), "--json", "--force", *flags) == 6 and cf.cf_calls == []
        capsys.readouterr()
    monkeypatch.delenv("TRANSCRIBE_GEMINI_MODELS")
    assert list(gem.mod.gemini_models()) == ["gemini-4-hydrogen"]


def test_a_longer_cooldown_keeps_its_reason(gem):
    keys = gem.mod.groq_keys
    keys.cool("GEMINI_API_KEY", 3600, "rate_limited", "gemini", "m")
    keys.cool("GEMINI_API_KEY", 60, "slow", "gemini", "m")
    assert [r["reason"] for r in keys.status("gemini", "m") if r["name"] == "GEMINI_API_KEY"] == ["rate_limited"]
    keys.cool("GEMINI_API_KEY", 7200, "slow", "gemini", "m")
    assert [r["reason"] for r in keys.status("gemini", "m") if r["name"] == "GEMINI_API_KEY"] == ["slow"]


def test_gemini_request_deadline_is_twice_the_audio_length_between_1_and_30_minutes(gem, capsys):
    assert gem(str(gem.tone), "--json") == 0  # 2 s of audio
    capsys.readouterr()
    long = gem.home / "long200.wav"
    sound(long, "sine=d=200", "-ar", "8000")
    assert gem(str(long), "--json") == 0
    capsys.readouterr()
    assert gem.gem_timeouts == [60, 400]


def test_a_short_note_whose_tries_all_hang_ends_well_inside_the_bots_900_s(gem, capsys, monkeypatch):
    note = gem.home / "note60.wav"
    sound(note, "sine=d=60")
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")
    monkeypatch.delenv("TRANSCRIBE_GEMINI_MODELS")  # the default model alone
    clock = {"now": 0.0}

    async def tick(seconds):  # the waits and the hung tries both spend time on this fake clock
        gem.gem_sleeps.append(seconds)
        clock["now"] += seconds

    def hang(key, request, size):
        clock["now"] += gem.gem_timeouts[-1]
        raise TimeoutError("timed out")

    monkeypatch.setattr(gem.mod.asyncio, "sleep", tick)
    monkeypatch.setattr(gem.mod, "_retry_clock", lambda: clock["now"])
    gem.gem_state["generate"] = hang
    assert gem(str(note), "--json") == 6
    capsys.readouterr()
    assert gem.gem_timeouts[0] == 120 and clock["now"] <= 500 and len(gem.gem_calls) < gem.mod._GEMINI_ATTEMPTS  # stopped by the time budget, not by the 6 tries
    assert len(set(gem.gem_models)) == 1  # no model after the first had time left


def test_an_answer_that_stops_early_with_sound_after_it_is_a_model_failure_but_a_silent_tail_is_not(gem, capsys):
    loud = gem.home / "loud200.wav"
    sound(loud, "sine=d=200", "-ar", "8000")
    gem.gem_state["generate"] = gemini_reply("[00:00] hola\n[00:10] adios")  # says nothing for the last 190 s
    assert gem(str(loud), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys))  # Gemini's answer was discarded: this model cannot finish
    quiet_end = gem.home / "quiet_end.wav"
    sound(quiet_end, "sine=d=5", "-af", "apad=whole_dur=200", "-ar", "8000")
    assert gem(str(quiet_end), "--json") == 0
    text = body(envelope(capsys))
    assert "- **Provider**: gemini" in text and text.rstrip().endswith("adios")  # the same answer is right when the rest is silence
    gem.gem_state["generate"] = gemini_reply("[00:00] hola\n[01:20] adios")  # 120 s or less uncovered: accepted
    assert gem(str(loud), "--json", "--force") == 0 and "- **Provider**: gemini" in body(envelope(capsys))


def test_an_empty_model_list_is_a_usage_error_not_a_crash(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", " , ")
    assert gem(str(gem.tone), "--json") == 2
    env = envelope(capsys)
    assert env["error"]["code"] == "usage" and "TRANSCRIBE_GEMINI_MODELS" in env["error"]["message"]
    assert gem("--json", "doctor") == 1
    assert any("TRANSCRIBE_GEMINI_MODELS" in p for p in envelope(capsys)["data"]["problems"])


def test_gemini_404_cools_that_key_and_model_until_midnight_pacific_and_the_chain_goes_on(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "gone:5,small:15")
    missing = (404, {}, {"error": {"status": "NOT_FOUND", "message": f"models/gone is not found {KEY1}"}})
    gem.gem_state["generate"] = lambda key, request, size: missing if gem.gem_state["model"] == "gone" else gemini_reply()
    assert gem(str(gem.tone), "--json") == 0
    text = body(envelope(capsys))
    assert "- **Provider**: gemini" in text and "- **Model**: small" in text and gem.gem_models == ["gone", "gone", "small"]  # each key learns it once
    state = gem_state_file(gem)
    assert set(state) == {"GEMINI_API_KEY:gone", "GEMINI_API_KEY_2:gone"} and KEY1 not in json.dumps(state)
    assert all(e["reason"] == "missing" and 300 < e["until"] - time.time() <= 86400 + 300 + 3600 for e in state.values())
    gem.gem_models.clear()
    assert gem(str(gem.tone), "--json", "--force") == 0 and gem.gem_models == ["small"]  # not asked again today


def test_gemini_failover_to_next_key_on_rate_limit(gem, capsys):
    limited = (429, {"retry-after": "7"}, {"error": {"status": "RESOURCE_EXHAUSTED", "message": f"rate limited {KEY1}", "details": [{"retryDelay": "34s"}]}})
    gem.gem_state["generate"] = lambda key, request, size: limited if key == KEY1 else gemini_reply()
    assert gem(str(gem.tone), "--json") == 0
    assert "- **Provider**: gemini" in body(envelope(capsys)) and [k for k, _ in gem.gem_calls] == [KEY1, KEY2]
    state = gem_state_file(gem)
    entry = state["GEMINI_API_KEY:gemini-3.5-flash-lite"]  # cooled per key and model
    assert set(state) == {"GEMINI_API_KEY:gemini-3.5-flash-lite"} and entry["reason"] == "rate_limited" and 30 < entry["until"] - time.time() <= 35
    assert KEY1 not in json.dumps(state)
    gem.gem_calls.clear()
    assert gem(str(gem.tone), "--json", "--force") == 0
    capsys.readouterr()
    assert [k for k, _ in gem.gem_calls] == [KEY2]  # the cooling key is not called, even by a later run


def test_gemini_short_cooldown_of_every_key_is_waited_out(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_GEMINI_KEYS", "GEMINI_API_KEY")
    replies = iter([(429, {}, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "q", "details": [{"retryDelay": "0s"}]}}), gemini_reply()])
    gem.gem_state["generate"] = lambda key, request, size: next(replies)
    assert gem(str(gem.tone), "--json") == 0
    assert "- **Provider**: gemini" in body(envelope(capsys)) and len(gem.gem_calls) == 2


def test_gemini_daily_limit_cools_until_midnight_pacific_and_falls_through(gem, capsys):
    gem.gem_state["generate"] = DAILY
    assert gem(str(gem.tone), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and len(gem.gem_calls) == 2  # one try per key
    left = [row["until"] - time.time() for row in gem_state_file(gem).values()]
    assert len(left) == 2 and all(300 < x <= 86400 + 300 + 3600 for x in left)


def test_gemini_cool_seconds_sources(gem):
    cool = gem.mod._gemini_cool_seconds
    assert cool({"error": {"details": [{"retryDelay": "34s"}]}}, {"retry-after": "7"}) == 35
    assert cool({}, {"retry-after": "7"}) == 8 and cool({}, {}) == 61


def test_gemini_refused_key_is_retired_and_the_next_serves(gem, capsys):
    gem.gem_state["generate"] = lambda key, request, size: (403, {}, {"error": {"message": f"not allowed {key}"}}) if key == KEY1 else gemini_reply()
    assert gem(str(gem.tone), "--json") == 0
    assert "- **Provider**: gemini" in body(envelope(capsys))
    state = gem_state_file(gem)
    entry = state["GEMINI_API_KEY:gemini-3.5-flash-lite"]
    assert entry["reason"] == "refused" and entry["until"] - time.time() > 80000


def test_gemini_alone_reports_the_exit_code(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")
    daily = {"error": {"status": "RESOURCE_EXHAUSTED", "message": f"x {KEY1}", "details": [{"quotaId": "RequestsPerDay"}]}}
    for reply, code, kind in (((403, {}, {"error": {"message": f"x {KEY1}"}}), 6, "unconfirmed"), (busy(503), 6, "unconfirmed"), ((429, {}, daily), 6, "unconfirmed"), ((401, {}, {}), 3, "auth"), ((302, {}, {}), 6, "unconfirmed")):
        gem.gem_state["generate"] = reply
        (gem.home / "state" / "transcribe" / "gemini-keys.json").unlink(missing_ok=True)  # each case starts with fresh keys
        assert gem(str(gem.tone), "--json", "--force") == code
        env = envelope(capsys)
        assert env["outcome"] == kind and "AIzaGEMINI_CANARY" not in json.dumps(env)


def test_the_next_step_does_not_blame_groq_for_another_provider(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")
    gem.gem_state["generate"] = gemini_reply(reason="SAFETY")
    assert gem(str(gem.tone), "--json") == 4
    assert "Groq" not in envelope(capsys)["error"]["next_step"]
    (gem.home / "state" / "transcribe" / "gemini-keys.json").write_text(json.dumps(
        {f"{key}:gemini-3.5-flash-lite": {"until": time.time() + 9999, "reason": "rate_limited"} for key in ("GEMINI_API_KEY", "GEMINI_API_KEY_2")}))
    assert gem(str(gem.tone), "--json") == 5
    assert "Groq" not in envelope(capsys)["error"]["next_step"]


def test_gemini_one_bad_piece_restarts_the_whole_audio_on_the_next_provider_and_nothing_is_mixed(gem, capsys):
    gem.two_pieces()
    gem.gem_state["generate"] = lambda key, request, size: gemini_reply("[00:00] alfa") if size < 300_000 else busy(503)
    assert gem(str(gem.long), "--json") == 0
    text = body(envelope(capsys))
    assert "- **Provider**: local\n" in text and "- **Model**: local-command\n" in text and text.rstrip().endswith("hola local") and "alfa" not in text


def test_empty_transcription_fails_unless_allow_empty_and_text_goes_to_the_named_directory_only(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")  # no second opinion: the local engine would write "hola local"
    gem.gem_state["generate"] = gemini_reply("[00:00] [MUSIC]")  # a beep: stamps and a tag, no words
    private = gem.home / "private"
    assert gem(str(gem.tone), "--text", "--out", str(private)) == 1
    assert capsys.readouterr().out == ""
    assert gem(str(gem.tone), "--text", "--allow-empty", "--out", str(private)) == 0
    assert capsys.readouterr().out == "" and list(private.iterdir()) == []  # nothing written for silence
    assert gem(str(gem.tone), "--json", "--allow-empty", "--out", str(private)) == 0
    entry = envelope(capsys)["data"]
    assert entry["files"][0]["status"] == "ok" and entry["files"][0]["output"] is None and entry["counts"]["error"] == 0
    gem.gem_state["generate"] = gemini_reply("[00:00] hola gemini")
    assert gem(str(gem.tone), "--text", "--allow-empty", "--out", str(private), "--force") == 0
    assert capsys.readouterr().out == "hola gemini\n" and [f.name for f in private.glob("*.md")] and not list((gem.home / "data").rglob("*.md"))  # speech still printed, the .md only in --out


@pytest.fixture
def second(gem, cf, monkeypatch):
    """Gemini says [00:00] on a sine that has sound; Cloudflare (faked, replies in second.cf_reply) is the second opinion, the local engine only writes 'hola local'."""
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini,cloudflare,local")
    gem.gem_state["generate"] = gemini_reply("[00:00]")  # the prompt's "no intelligible speech" answer
    gem.cf_reply["value"] = (200, {"success": True, "result": {"text": "", "usage": {"neurons": 5.0}}})
    return gem


def test_a_wordless_answer_and_a_silent_audio_stay_empty_and_ask_no_whisper(second, capsys):
    assert second(str(second.tone), "--text", "--allow-empty", "--out", str(second.home / "o")) == 0 and capsys.readouterr().out == ""
    silent = second.home / "silent.wav"
    sound(silent, "anullsrc=r=16000:cl=mono:d=2")
    assert second(str(silent), "--text", "--allow-empty", "--out", str(second.home / "o")) == 0 and capsys.readouterr().out == ""
    assert second.cf_calls == [] and len(second.gem_calls) == 1  # Gemini answered "[00:00]" once; the silent file was never sent


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hold_lock(gem, digest, release):
    """Hold the per-bytes lock on a second open file description, as another process would; ``release`` runs after 0.3 s, still holding it."""
    lock = gem.mod.CACHE_DIR / "locks" / f"{digest}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    held = open(lock, "w")
    fcntl.flock(held, fcntl.LOCK_EX)

    def finish():
        time.sleep(0.3)
        release()
        held.close()

    thread = threading.Thread(target=finish)
    thread.start()
    return thread


def test_a_file_whose_lock_another_process_keeps_fails_after_the_bounded_wait_with_no_output(gem, capsys, monkeypatch):
    monkeypatch.setattr(gem.mod, "_LOCK_WAIT_SECONDS", 0.2)
    lock = gem.mod.CACHE_DIR / "locks" / f"{sha(gem.tone)}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # a second open file description, as another process's lock would be
        assert gem(str(gem.tone), "--text", "--allow-empty", "--out", str(gem.home / "o")) == 1
        assert capsys.readouterr().out == "" and gem.gem_calls == []
        assert gem(str(gem.tone), "--json", "--out", str(gem.home / "o")) == 1
        assert envelope(capsys)["error"]["retryable"] is True


def test_a_second_run_waits_for_the_first_and_returns_its_text_with_no_provider_call(gem, capsys):
    digest = sha(gem.tone)

    def first_process_writes():
        meta = gem.mod.LedgerMeta(gem.tone, digest, "x__" + digest[:12], "gemini", "m", "audio/wav")
        gem.mod.write_ledger_md_verified(gem.mod.DATA_DIR / f"x__{digest[:12]}.md", meta, "texto del primero")

    thread = hold_lock(gem, digest, first_process_writes)
    assert gem(str(gem.tone), "--text") == 0
    thread.join()
    assert capsys.readouterr().out == "texto del primero\n" and gem.gem_calls == []


def test_the_same_bytes_in_one_run_make_one_provider_call(gem, capsys):
    twin = gem.home / "twin.wav"
    shutil.copy(gem.tone, twin)
    assert gem(str(gem.tone), str(twin), "--jobs", "2", "--json") == 0
    files = envelope(capsys)["data"]
    assert len(gem.gem_calls) == 1 and files["counts"] == {"ok": 1, "skipped": 1, "error": 0}
    assert list((gem.mod.CACHE_DIR / "locks").glob("*.lock")) == []  # each run deletes its own lock: nothing piles up


def test_the_same_bytes_from_another_path_or_language_are_not_transcribed_again(gem, capsys):
    twin = gem.home / "elsewhere" / "other-name.wav"
    twin.parent.mkdir()
    shutil.copy(gem.tone, twin)
    assert gem(str(gem.tone), "--json") == 0
    first = envelope(capsys)["data"]["files"][0]["output"]
    assert gem(str(twin), "--json", "-l", "es,en", "-c", "Ana") == 0
    second = envelope(capsys)["data"]["files"][0]
    assert len(gem.gem_calls) == 1 and second["status"] == "skipped" and second["output"] == first


def test_a_text_of_a_configured_recorder_directory_counts_as_the_transcript(gem, capsys, monkeypatch):
    device = gem.home / "recorder" / "phone-1"
    (device / "audio").mkdir(parents=True)
    (device / "texto").mkdir()
    shutil.copy(gem.tone, device / "audio" / "call-1.wav")
    (device / "texto" / "call-1.txt").write_text("[00:00] hola desde la grabadora\n")
    unpaired = gem.home / "call-2.wav"  # same size, other bytes: not a match for tone.wav
    sound(unpaired, "sine=f=880:d=2")
    shutil.copy(unpaired, device / "audio" / "call-2.wav")
    (device / "texto" / "call-2.txt").write_text("otra llamada\n")
    monkeypatch.setenv("TRANSCRIBE_TEXT_DIRS", f"/nonexistent:{gem.home}/recorder/*")
    assert gem(str(gem.tone), "--text") == 0
    assert capsys.readouterr().out == "[00:00] hola desde la grabadora\n" and gem.gem_calls == []
    shutil.rmtree(gem.home / "recorder")  # now it is in the cache, whatever happens to the recorder's files
    assert gem(str(gem.tone), "--text") == 0
    assert capsys.readouterr().out == "[00:00] hola desde la grabadora\n" and gem.gem_calls == []
    monkeypatch.delenv("TRANSCRIBE_TEXT_DIRS")
    assert gem(str(unpaired), "--text") == 0 and len(gem.gem_calls) == 1  # no configured directory: the provider is asked


def test_a_named_output_of_any_provider_lands_in_the_hash_cache(cf, capsys):
    twin = cf.home / "twin.wav"
    shutil.copy(cf.tone, twin)
    assert cf(str(cf.tone), "--out", str(cf.home / "chosen" / "my-name.md")) == 0
    capsys.readouterr()
    assert cf(str(twin), "--text") == 0
    assert capsys.readouterr().out == "hola cf\n" and len(cf.cf_calls) == 1


def test_idle_lock_files_of_earlier_days_are_pruned_and_held_or_recent_ones_stay(gem, capsys):
    locks = gem.mod.CACHE_DIR / "locks"
    locks.mkdir(parents=True)
    old, recent, busy = locks / "old.lock", locks / "recent.lock", locks / "busy.lock"
    for lock in (old, recent, busy):
        lock.touch()
    for lock in (old, busy):
        os.utime(lock, (time.time() - 3 * 86400,) * 2)
    with open(busy, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert gem(str(gem.tone), "--json") == 0
    assert not old.exists() and recent.exists() and busy.exists()


def test_a_silent_piece_is_never_sent_but_a_quiet_one_with_sound_is(gem, capsys):
    def wav(name, source):
        path = gem.home / name
        sound(path, source)
        return path

    silent = wav("silent.wav", "anullsrc=r=16000:cl=mono:d=2")
    assert gem(str(silent), "--text", "--allow-empty", "--out", str(gem.home / "o")) == 0
    assert capsys.readouterr().out == "" and gem.gem_calls == []  # no request, no fallback engine either
    assert gem(str(silent), "--json", "--out", str(gem.home / "o")) == 1
    assert envelope(capsys)["error"]["message"].startswith("1 of 1 file(s) failed") and gem.gem_calls == []
    faint = wav("faint.wav", "sine=d=2,volume=-30dB")  # peak near -48 dBFS
    quiet = wav("quiet.wav", "sine=d=2,volume=-20dB")  # peak near -38 dBFS: a quiet speaker
    assert gem(str(quiet), "--json", "--out", str(gem.home / "o")) == 0 and len(gem.gem_calls) == 1
    assert "no intelligible speech" in gem.gem_calls[0][1]["contents"][0]["parts"][1]["text"]
    assert gem(str(faint), "--json", "--out", str(gem.home / "o")) == 0 and len(gem.gem_calls) == 2  # still above the gate
    capsys.readouterr()


@pytest.mark.parametrize("name", ["uneven.aac", "uneven.m4a"])
def test_gemini_aac_goes_whole_in_a_file_that_says_its_length(gem, capsys, name):
    """Raw ADTS carries no length: ffprobe and Gemini guess it from the bit rate of the first frames, so a loud start and a quiet rest lose the end."""
    source = gem.home / name
    sound(source, "anoisesrc=d=3:r=16000", "-af", "apad=whole_dur=12", "-c:a", "aac", "-b:a", "64k")
    assert gem(str(source), "--json") == 0
    assert len(gem.gem_calls) == 1
    audio = gem.gem_calls[0][1]["contents"][0]["parts"][0]["inline_data"]
    sent = gem.home / "sent"
    sent.write_bytes(base64.b64decode(audio["data"]))
    probe = ["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration", "-of", "json", str(sent)]
    found = json.loads(subprocess.run(probe, check=True, capture_output=True).stdout)["format"]
    assert audio["mime_type"] == "audio/mp4" and "mp4" in found["format_name"]
    assert float(found["duration"]) == pytest.approx(12, abs=0.2)


def test_gemini_aac_that_cannot_be_copied_into_m4a_is_sent_as_flac(gem, capsys):
    damaged = gem.home / "damaged.aac"
    sound(damaged, "anoisesrc=d=3:r=16000", "-c:a", "aac", "-b:a", "64k")
    data, at, frame = bytearray(damaged.read_bytes()), 0, 0
    while at + 7 <= len(data):
        length = (data[at + 3] & 3) << 11 | data[at + 4] << 3 | data[at + 5] >> 5
        if frame % 8 == 2 and frame > 8:
            data[at + 2] |= 15 << 2  # a sample rate that does not exist: ffmpeg decodes past it, but cannot copy it into M4A
        at, frame = at + length, frame + 1
    damaged.write_bytes(data)
    assert gem(str(damaged), "--json") == 0
    assert "- **Provider**: gemini" in body(envelope(capsys)) and len(gem.gem_calls) == 1
    assert gem.gem_calls[0][1]["contents"][0]["parts"][0]["inline_data"]["mime_type"] == "audio/flac"


def test_gemini_codec_it_cannot_copy_is_sent_as_flac(gem, capsys):
    odd = gem.home / "odd.wav"
    sound(odd, "sine=d=2", "-c:a", "adpcm_ima_wav")
    assert gem(str(odd), "--json") == 0
    assert "- **Provider**: gemini" in body(envelope(capsys)) and len(gem.gem_calls) == 1
    assert gem.gem_calls[0][1]["contents"][0]["parts"][0]["inline_data"]["mime_type"] == "audio/flac"  # lossless, never a lossy re-encode


def test_gemini_piece_over_the_inline_limit_goes_to_local_without_a_request(gem, capsys, monkeypatch):
    monkeypatch.setattr(gem.mod, "_GEMINI_INLINE_MAX", 10)
    assert gem(str(gem.tone), "--json") == 0
    assert "- **Provider**: local" in body(envelope(capsys)) and gem.gem_calls == []


def test_gemini_without_any_key_goes_to_local_or_exits_3(gem, capsys, monkeypatch):
    for name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2"):
        monkeypatch.delenv(name)
    assert gem(str(gem.tone), "--json") == 0 and "- **Provider**: local" in body(envelope(capsys))
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")
    assert gem(str(gem.tone), "--json", "--force") == 3
    assert envelope(capsys)["outcome"] == "auth" and gem.gem_calls == []


def test_gemini_dry_run_plans_the_pieces_with_or_without_timestamps(gem, capsys):
    gem.two_pieces()
    for flags in ((), ("--timestamps",)):
        assert gem(str(gem.long), "--dry-run", "--json", *flags) == 0
        entry = envelope(capsys)["data"]["files"][0]
        assert (entry["provider"], entry["model"], entry["chunks"]) == ("gemini", "gemini-3.5-flash-lite", 2) and gem.gem_calls == []
        assert "stream-copied" in entry["provider_request"]["audio"]


def test_doctor_reports_gemini_keys(gem, capsys, monkeypatch):
    assert gem("--json", "doctor") == 0
    data = envelope(capsys)["data"]
    assert data["providers"] == ["gemini", "local"] and data["default_model"] == "gemini-3.5-flash-lite"
    assert {"GEMINI_API_KEY", "GEMINI_API_KEY_2"} <= set(data["secrets"]["names_present"])
    assert [(r["name"], r["present"], r["cooling"]) for r in data["gemini_keys"]] == [("GEMINI_API_KEY", True, False), ("GEMINI_API_KEY_2", True, False)]
    assert "AIzaGEMINI_CANARY" not in json.dumps(data)
    monkeypatch.delenv("GEMINI_API_KEY")
    assert gem("--json", "doctor") == 1
    assert "GEMINI_API_KEY" in envelope(capsys)["data"]["secrets"]["names_missing"]
    monkeypatch.delenv("TRANSCRIBE_GEMINI_KEYS")  # default: the single GEMINI_API_KEY
    assert gem("--json", "doctor") == 1
    assert [r["name"] for r in envelope(capsys)["data"]["gemini_keys"]] == ["GEMINI_API_KEY"]


def test_gemini_keys_are_read_from_the_env_file(gem, capsys, monkeypatch):
    for name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2"):
        monkeypatch.delenv(name)
    env_file = gem.home / "secrets.env"
    env_file.write_text(f"GEMINI_API_KEY={KEY1}\nGEMINI_API_KEY_2={KEY2}\n")
    gem.mod.SECRETS_FILE = env_file
    assert gem("--json", "doctor") == 0
    data = envelope(capsys)["data"]
    assert data["secrets"]["names_missing"] == [] and data["auth_source"] == "config" and all(r["present"] for r in data["gemini_keys"])



def test_config_example_uses_supported_defaults(tmp_path, monkeypatch):
    from transcribe import paths

    example = ROOT / "config.example"
    config_path = tmp_path / "config"
    config_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(paths, "CONFIG_FILE", config_path)
    assert paths._read_config() == {
        "TRANSCRIBE_GEMINI_KEYS": "GEMINI_API_KEY",
        "TRANSCRIBE_CF_MONTHLY_CAP_USD": "0",
    }


# --- the per-file debug record in runs.jsonl and `transcribe runs` ---

def run_records(cli):
    log = cli.home / "state" / "transcribe" / "runs.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_run_record_of_a_finished_transcription_and_the_header_lines(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_CALLER", "bot")
    usage = {"promptTokenCount": 70, "candidatesTokenCount": 9, "thoughtsTokenCount": 3, "totalTokenCount": 82}
    gem.gem_state["generate"] = (200, {}, {**gemini_reply("[00:00] frase secreta")[2], "usageMetadata": usage})
    assert gem(str(gem.tone), "-l", "es", "--json") == 0
    text = body(envelope(capsys))
    (record,) = run_records(gem)
    assert record["ts"].endswith("Z") and record["tool"] == "transcribe" and record["version"] and record["audio"] == "tone.wav"
    assert record["sha256"] == hashlib.sha256(gem.tone.read_bytes()).hexdigest() and record["bytes"] == gem.tone.stat().st_size and 1.9 < record["audio_s"] < 2.1
    assert (record["lang_hint"], record["family"], record["model"], record["outcome"], record["error"]) == ("es", "gemini", "gemini-3.5-flash-lite", "ok", None)
    assert record["chars"] == len("frase secreta") and record["pieces"] == 1 and record["models_tried"] == ["gemini-3.5-flash-lite"] and record["caller"] == "bot"
    assert record["cache_hit_from"] is None and record["total_ms"] >= 0
    (attempt,) = record["attempts"]
    assert attempt.pop("ms") >= 0
    assert attempt == {"model": "gemini-3.5-flash-lite", "key": "GEMINI_API_KEY", "piece": 0, "result": "ok", "http": 200, "tokens_in": 70, "tokens_out": 9, "tokens_thinking": 3}
    assert re.search(r"- \*\*Duration\*\*: \d+\.\d s", text) and "- **Attempts**: 1" in text and "- **Model**: gemini-3.5-flash-lite" in text
    raw = (gem.home / "state" / "transcribe" / "runs.jsonl").read_text()
    assert KEY1 not in raw and KEY2 not in raw and "secreta" not in raw  # no key value, no transcript


def test_run_record_of_a_cache_hit_names_where_it_came_from(gem, capsys):
    assert gem(str(gem.tone), "--json") == 0
    out = envelope(capsys)["data"]["files"][0]["output"]
    assert gem(str(gem.tone), "--json") == 0
    capsys.readouterr()
    first, second = run_records(gem)
    assert first["outcome"] == "ok" and second["outcome"] == "cached" and second["cache_hit_from"] == out
    assert (second["family"], second["model"], second["attempts"], second["models_tried"], second["sha256"]) == ("gemini", "gemini-3.5-flash-lite", [], [], first["sha256"])
    assert second["chars"] == first["chars"] and second["error"] is None


def test_run_record_of_a_failure_lists_every_attempt_without_the_key(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")
    gem.gem_state["generate"] = busy(503)  # the error text echoes KEY1
    assert gem(str(gem.tone), "--json") == 6
    capsys.readouterr()
    (record,) = run_records(gem)
    assert (record["outcome"], record["error"]["code"], record["chars"], record["pieces"]) == ("error", "write_unverified", None, 0)
    assert "HTTP 503" in record["error"]["message"] and KEY1 not in record["error"]["message"]
    assert [(a["result"], a["http"], a["piece"]) for a in record["attempts"]] == [("http_503", 503, 0)] * gem.mod._GEMINI_ATTEMPTS
    assert {a["key"] for a in record["attempts"]} == {"GEMINI_API_KEY", "GEMINI_API_KEY_2"}  # env-var names
    assert KEY1 not in (gem.home / "state" / "transcribe" / "runs.jsonl").read_text()


def test_run_record_attempt_results_429_timeout_then_ok_and_the_model_that_restarted(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_GEMINI_MODELS", "big:5,small:15")
    limited = (429, {}, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "q", "details": [{"retryDelay": "30s"}]}})
    answers = iter([limited, "timeout", busy(503), "bad", gemini_reply()])  # big: 429 (key 1 cools), timeout, 503, an untrustworthy answer ends big; small answers

    def generate(key, request, size):
        answer = next(answers)
        if answer == "timeout":
            raise TimeoutError("timed out")
        return gemini_reply("[00:00]", "SAFETY") if answer == "bad" else answer

    gem.gem_state["generate"] = generate
    assert gem(str(gem.tone), "--json") == 0
    capsys.readouterr()
    (record,) = run_records(gem)
    assert [(a["model"], a["key"], a["result"], a["http"]) for a in record["attempts"]] == [
        ("big", "GEMINI_API_KEY", "http_429", 429), ("big", "GEMINI_API_KEY_2", "timeout", None), ("big", "GEMINI_API_KEY_2", "http_503", 503),
        ("big", "GEMINI_API_KEY_2", "incomplete", None), ("small", "GEMINI_API_KEY", "ok", 200)]
    assert record["models_tried"] == ["big", "small"] and record["model"] == "small" and record["pieces"] == 1


def test_runs_command_prints_the_last_records_as_table_or_envelope(gem, capsys):
    assert gem("runs", "--json") == 0 and envelope(capsys)["data"]["runs"] == []  # no log yet
    assert gem(str(gem.tone), "--json") == 0 and gem(str(gem.tone), "--json") == 0
    capsys.readouterr()
    assert gem("runs", "--last", "1", "--json") == 0
    data = envelope(capsys)["data"]
    assert [r["outcome"] for r in data["runs"]] == ["cached"] and data["total"] == 2 and data["truncated"] is True and data["path"].endswith("transcribe/runs.jsonl")
    assert gem("runs", "--limit=5") == 0
    table = capsys.readouterr().out
    assert "gemini/gemini-3.5-flash-lite" in table and "cached" in table and "tone.wav" in table
    assert gem("runs", "--lasst", "2", "--json") == 2
    error = envelope(capsys)["error"]
    assert error["code"] == "usage" and "--lasst" in error["message"] and "runs --help" in error["next_step"]
    assert gem("runs", "--help") == 0 and "--last N" in capsys.readouterr().out


@pytest.mark.parametrize("status", [200, 201, 302])
def test_a_cloudflare_answer_that_is_no_plain_refusal_may_have_been_billed(cf, capsys, status):
    cf.cf_reply["value"] = (status, {"success": False, "errors": [{"code": 1, "message": "try later"}]})
    assert cf(str(cf.tone), "--json", "--provider", "cloudflare") == 6
    assert envelope(capsys)["data"]["files"][0]["billed"] is None
    cf.cf_reply["value"] = (400, {"success": False, "errors": [{"code": 1, "message": "bad audio"}]})
    assert cf(str(cf.tone), "--json", "--provider", "cloudflare") == 4
    assert envelope(capsys)["error"]["write_happened"] is False


@pytest.mark.parametrize("failure", [OSError(28, "No space left on device"), ZeroDivisionError("bug")])
def test_a_local_error_is_exit_6_after_the_upload_and_exit_1_before_it(cli, capsys, monkeypatch, failure):
    def fail(*_args, **_kwargs):
        raise failure
    monkeypatch.setattr(cli.mod, "_write_output", fail)
    assert cli(str(cli.tone), "--json") == 6 and len(cli.uploads) == 1
    env = envelope(capsys)
    assert (env["outcome"], env["error"]["write_happened"], env["data"]["files"][0]["billed"]) == ("unconfirmed", "unknown", None)
    monkeypatch.setattr(cli.mod, "_snapshot_source", fail)
    assert cli(str(cli.tone), "--json") == 1 and len(cli.uploads) == 1
    assert envelope(capsys)["error"]["write_happened"] is False


@pytest.mark.parametrize(("sent", "ctrl_c"), [(signal.SIGINT, signal.default_int_handler), (signal.SIGTERM, signal.default_int_handler),
                                              (signal.SIGTERM, signal.SIG_IGN)])  # a job in the background starts with SIGINT ignored
def test_a_signal_ends_in_the_envelope(cli, capsys, monkeypatch, sent, ctrl_c):
    old, old_int = signal.signal(signal.SIGTERM, signal.default_int_handler), signal.signal(signal.SIGINT, ctrl_c)
    monkeypatch.setattr(cli.mod.os, "_exit", sys.exit)

    async def stopped(*_args, **_kwargs):
        os.kill(os.getpid(), sent)
        await asyncio.sleep(5)
    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=stopped)))
    try:
        with monkeypatch.context() as patched:
            patched.setattr(cli.mod, "_get_groq_client", lambda _name: client)
            assert cli(str(cli.tone), "--json") == 6
        env = envelope(capsys)
        assert (env["outcome"], env["error"]["write_happened"], env["error"]["retryable"]) == ("unconfirmed", "unknown", False)
        assert not list((cli.home / "cache" / "transcribe" / "locks").glob("*.lock"))  # cleaned up before the exit
        monkeypatch.setattr(cli.mod, "_snapshot_source", stopped)
        assert cli(str(cli.tone), "--json") == 1
        env = envelope(capsys)
        assert (env["outcome"], env["error"]["write_happened"]) == ("error", False)
    finally:
        signal.signal(signal.SIGTERM, old)
        signal.signal(signal.SIGINT, old_int)


def test_a_full_disk_behind_stdout_leaves_the_exit_code(cli, monkeypatch, tmp_path):
    def full(_envelope):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(cli.mod, "_emit", full)
    for argv, code in (([], 6), (["--dry-run"], 1)):
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", sys.stdout)  # main replaces it: put it back
            assert cli(str(cli.tone), "--json", "--force", *argv) == code


@pytest.mark.parametrize("status", [403, 429])
def test_the_ledger_keeps_what_a_403_or_429_may_have_billed(cf, capsys, status):
    cf.cf_reply["value"] = (status, {"success": False, "errors": [{"code": 1, "message": "no"}]})
    assert cf(str(cf.tone), "--json", "--provider", "cloudflare") == 6
    assert envelope(capsys)["data"]["files"][0]["billed"] is None and sum(ledger(cf)["days"].values()) == 2  # 2 s of audio
    for refused in ((400, [{"code": 1, "message": "bad audio"}]), (429, [{"code": 3036, "message": "daily free allocation used up"}])):
        cf.cf_reply["value"] = (refused[0], {"success": False, "errors": refused[1]})
        cf(str(cf.tone), "--json", "--provider", "cloudflare")
        assert sum(ledger(cf)["days"].values()) == 2  # a plain refusal and the known "nothing left" code give it back
    capsys.readouterr()


@pytest.mark.parametrize(("second", "code", "happened"), [("waiting", 1, True), ("uploading", 6, "unknown")])
def test_ctrl_c_in_a_batch_counts_only_unfinished_files(cli, capsys, monkeypatch, second, code, happened):
    other = cli.home / "zz.wav"
    sound(other, "sine=d=1")
    monkeypatch.setattr(cli.mod.os, "_exit", sys.exit)
    snapshot, calls = cli.mod._snapshot_source, []

    async def stopped():
        os.kill(os.getpid(), signal.SIGINT)
        await asyncio.sleep(5)

    async def create(**_arguments):
        calls.append(1)
        if len(calls) > 1:
            await stopped()
        return "hola"

    async def snapshot_or_stop(src):
        if src == other and second == "waiting":
            await stopped()
        return await snapshot(src)
    monkeypatch.setattr(cli.mod, "_get_groq_client", lambda _name: SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create))))
    monkeypatch.setattr(cli.mod, "_snapshot_source", snapshot_or_stop)
    old = signal.signal(signal.SIGINT, signal.default_int_handler)  # a background job starts with it ignored
    try:
        assert cli(str(cli.tone), str(other), "--jobs", "1", "--json") == code
    finally:
        signal.signal(signal.SIGINT, old)
    error = envelope(capsys)["error"]
    assert error["write_happened"] == happened and ("Nothing was sent" not in error["next_step"])
    assert len(calls) == (1 if second == "waiting" else 2)


def test_a_403_on_a_key_says_to_fix_it(gem, capsys, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "gemini")
    gem.gem_state["generate"] = (403, {}, {"error": {"message": "key blocked"}})
    assert gem(str(gem.tone), "--json") == 6
    assert "fix that key" in envelope(capsys)["error"]["next_step"]
    (gem.home / "state" / "transcribe" / "gemini-keys.json").unlink()
    gem.gem_state["generate"] = busy(503)
    assert gem(str(gem.tone), "--json") == 6 and len(gem.gem_calls) > 3  # asked again
    assert "fix that key" not in envelope(capsys)["error"]["next_step"]


def test_text_refuses_a_folder_with_several_sources(cli, tmp_path, capsys):
    folder = tmp_path / "several"
    folder.mkdir()
    for name in ("a.wav", "b.wav"):
        shutil.copy(cli.tone, folder / name)
    assert cli(str(folder), "--text", "--out", str(tmp_path / "o")) == 2
    assert capsys.readouterr().out == "" and cli.uploads == []


def test_the_selftests_leave_the_run_log_alone(cli, tmp_path, monkeypatch):
    log = cli.mod.paths.STATE_DIR / "runs.jsonl"
    monkeypatch.setattr(cli.mod, "_get_groq_client", cli.real_client)
    (tmp_path / "self").mkdir()
    cli.mod._self_check(tmp_path / "self")
    assert not log.exists()
    selftest = importlib.import_module("transcribe.selftest")
    checks = selftest.run_checks(live=True, fixture_check=None)  # local only: doctor, dry run, a PDF
    assert [c for c in checks if c["status"] == "fail"] == []
    assert not log.exists()


def ears(cli, monkeypatch, text, said_on_stderr=""):
    """A local engine that writes `text`."""
    engine = cli.home / "ears.py"
    engine.write_text(f"import sys, pathlib\npathlib.Path(sys.argv[2]).write_text({text!r})\nsys.stderr.write({said_on_stderr!r})\n")
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "local")
    monkeypatch.setenv("TRANSCRIBE_LOCAL_CMD", f"{sys.executable} {engine} {{input}} {{output}}")


def test_speech_the_local_engine_heard_without_words_is_marked_in_the_text(cli, capsys, monkeypatch):
    ears(cli, monkeypatch, "hola que tal", "warning: 40 s of 90 s of speech have few or no words\n")
    assert cli(str(cli.tone), "--text") == 0
    assert capsys.readouterr().out.strip() == "hola que tal\n[falta texto: 40 s of 90 s of speech have few or no words]"


def test_a_long_local_text_comes_in_paragraphs_with_every_word(cli, capsys, monkeypatch):
    said = " ".join(f"Frase número {n} de una nota larga." for n in range(60))
    ears(cli, monkeypatch, said)
    assert cli(str(cli.tone), "--text") == 0
    out = capsys.readouterr().out.strip()
    assert "\n\n" in out and out.split() == said.split() and max(map(len, out.splitlines())) < 600


@pytest.mark.parametrize("looped", ["y entonces le dije que ", "gracias "])
def test_one_repeat_in_a_long_text_is_cut_and_every_other_word_stays(cli, capsys, monkeypatch, looped):
    before, after = " ".join(f"antes{i}" for i in range(450)), " ".join(f"luego{i}" for i in range(450))
    ears(cli, monkeypatch, f"{before} {looped * 30}{after}")
    assert cli(str(cli.tone), "--text") == 0
    said = capsys.readouterr().out.split()
    assert said == f"{before} {looped}{after} [repetición quitada]".split()
    ears(cli, monkeypatch, "y entonces le dije que " * 3 + "no")  # three times is something a real call says
    assert cli(str(cli.tone), "--text", "--force") == 0 and "[repetición" not in capsys.readouterr().out


def test_a_looping_answer_gives_way_to_the_next_engine(cli, capsys, monkeypatch):
    ears(cli, monkeypatch, "bien " + "gracias " * 30)
    monkeypatch.setenv("TRANSCRIBE_PROVIDERS", "local,groq")
    assert cli(str(cli.tone), "--text") == 0 and capsys.readouterr().out.strip() == "hola mundo"


def test_a_repeat_cut_across_timed_rows_leaves_three_columns():
    from transcribe.cli import _unloop

    rows = "0.000\t1.000\thola\n" + "".join(f"{i}.000\t{i + 1}.000\tgracias gracias gracias\n" for i in range(1, 11)) + "11.000\t12.000\tadios"
    cut = _unloop(rows)
    assert cut.count("gracias") == 1 and "adios" in cut and all(len(line.split("\t")) == 3 for line in cut.splitlines()), cut


def test_the_header_gives_the_local_time(cli, capsys, monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Madrid")
    time.tzset()
    try:
        ears(cli, monkeypatch, "hola")
        assert cli(str(cli.tone), "--json") == 0
        assert re.search(r"\*\*Fecha\*\*: \d{4}-\d\d-\d\d \d\d:\d\d:\d\d CES?T\n", body(envelope(capsys)))
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_passing_selftest_logs_none_of_the_failures_it_provokes(caplog):
    from transcribe import selftest

    log = logging.getLogger("transcribe")
    checks = selftest.run_checks(live=False, fixture_check=lambda root: log.error("provoked on purpose"))
    assert [c["status"] for c in checks] == ["ok"] and not caplog.records
    log.error("and heard again afterwards")
    assert len(caplog.records) == 1
