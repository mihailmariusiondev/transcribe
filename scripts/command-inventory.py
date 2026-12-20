#!/usr/bin/env python3
"""Update the README command block from the installed CLI help."""
import argparse
import os
from pathlib import Path
import subprocess

README = Path(__file__).resolve().parents[1] / "README.md"
START = "<!-- cli-help:start -->"
END = "<!-- cli-help:end -->"


def help_for(*command):
    result = subprocess.run(
        ["transcribe", *command, "--help"], check=True, capture_output=True, text=True,
        # typer forces a differently drawn help under GITHUB_ACTIONS/FORCE_COLOR/PY_COLORS: drop them so CI and local match
        env={**{k: v for k, v in os.environ.items() if k not in ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS")},
             "COLUMNS": "100", "NO_COLOR": "1", "TERM": "dumb"},
    )
    return "\n".join(line.rstrip() for line in result.stdout.splitlines()).strip("\n")


def inventory():
    sections = []
    for command in ((), ("doctor",), ("selftest",), ("runs",)):
        label = " ".join(("transcribe", *command))
        sections.append(f"**`{label}`**\n\n```text\n{help_for(*command)}\n```")
    return "\n\n".join(sections)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if the README is out of date.")
    args = parser.parse_args()
    current = README.read_text(encoding="utf-8")
    before, body = current.split(START)
    _, after = body.split(END)
    generated = before + START + "\n\n" + inventory() + "\n\n" + END + after
    if args.check:
        if current != generated:
            parser.exit(1, "README CLI help is stale. Run scripts/command-inventory.py.\n")
    else:
        README.write_text(generated, encoding="utf-8")


if __name__ == "__main__":
    main()
