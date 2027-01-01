"""Run the normal entry points on files created outside the user's output tree."""
import json
import logging
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import pymupdf


def run_checks(*, live, fixture_check):
    checks = []

    def check(command, reason, verify):
        try:
            verify()
        except (AssertionError, OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            checks.append({"command": command, "status": "fail", "reason": str(exc) or "verification failed"})
        else:
            checks.append({"command": command, "status": "ok", "reason": reason})

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        if not live:
            logging.disable(logging.CRITICAL)  # the fixtures fail on purpose: only the table speaks
            try:
                check("selftest", "built-in PDF, preview and provider fixtures", lambda: fixture_check(root))
            finally:
                logging.disable(logging.NOTSET)
            return checks

        env = {**os.environ, "XDG_CACHE_HOME": str(root / "cache"), "XDG_DATA_HOME": str(root / "data"), "XDG_STATE_HOME": str(root / "state")}
        tone, pdf, destination = (root / name for name in ("sample.wav", "sample.pdf", "sample.md"))

        def cli(*args):
            result = subprocess.run(
                [sys.executable, "-m", "transcribe.cli", "--json", *map(str, args)],
                capture_output=True, text=True, env=env, timeout=120,
            )
            payload = json.loads(result.stdout)
            if result.returncode or not payload["ok"]:
                raise RuntimeError(payload["error"]["message"])
            return payload

        def preview():
            with wave.open(str(tone), "wb") as audio:
                audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                audio.writeframes(b"\0\0" * 8000)
            result = cli("--dry-run", tone, "--out", destination)
            totals = result["data"]["totals"]
            if result["outcome"] != "preview" or totals["estimated_audio_seconds"] != 1 or destination.exists():
                raise RuntimeError("one-second preview did not match the source or wrote a transcript")

        def extract():
            with pymupdf.open() as document:
                document.new_page().insert_text((72, 72), "Local extraction selftest")
                document.save(pdf)
            result = cli(pdf, "--out", destination)
            if result["data"]["counts"]["ok"] != 1 or not destination.read_text().endswith("Local extraction selftest\n"):
                raise RuntimeError("PDF text or status did not match")

        check("doctor", "offline configuration and tools", lambda: cli("doctor"))
        check("--dry-run", "one local second, no transcript", preview)
        check("PDF extraction", "text recovered through the local CLI", extract)
        checks.append({"command": "doctor --live", "status": "n.a.", "reason": "requires a Groq request"})
        checks.append({"command": "media upload", "status": "n.a.", "reason": "billable provider operation"})
    return checks
