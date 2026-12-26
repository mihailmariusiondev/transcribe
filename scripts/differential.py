#!/usr/bin/env python3
"""Compare local PDF extraction against Poppler using the same public bytes."""
import argparse
from collections import Counter
from datetime import datetime, UTC
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unicodedata


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def poppler(pdf, *options):
    return subprocess.check_output(["pdftotext", "-enc", "UTF-8", *options, str(pdf), "-"], text=True)


def compare(cli, pdf, scratch):
    if pdf.suffix.lower() != ".pdf" or not pdf.is_file():
        raise ValueError(f"expected a local PDF: {pdf}")
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        destination = Path(temporary) / "text.md"
        command = [cli, str(pdf), "--out", str(destination), "--json"]
        started = datetime.now(UTC).isoformat()
        before = time.monotonic()
        env = {**os.environ, **{f"XDG_{kind}_HOME": str(Path(temporary) / kind.lower()) for kind in ("CACHE", "DATA", "STATE")}}
        result = subprocess.run(command, capture_output=True, text=True, check=True, env=env, timeout=60)
        reference = poppler(pdf)
        stream_order = poppler(pdf, "-raw")
        elapsed = time.monotonic() - before
        if elapsed >= 60:
            raise RuntimeError(f"comparison took {elapsed:.1f}s for {pdf.name}")
        payload = json.loads(result.stdout)
        header, divider, actual = destination.read_text().partition("\n---\n")
        if not divider or payload["data"]["files"][0]["status"] != "ok":
            raise RuntimeError(f"incomplete CLI output for {pdf.name}")

    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    expected, extracted = normalized(reference), normalized(actual)
    fields = {
        "source_digest": (digest, next(line.split("`")[1] for line in header.splitlines() if line.startswith("- **SHA-256**"))),
        "normalized_text": (expected, extracted),
        "word_count": (len(expected.split()), len(extracted.split())),
        "token_counts": (dict(Counter(expected.split())), dict(Counter(extracted.split()))),
        "character_count": (len(expected), len(extracted)),
    }
    presentation = extracted != expected and extracted == normalized(stream_order)
    return {
        "pdf": pdf.name, "presentation_difference": presentation, "started_utc": started, "elapsed_seconds": round(elapsed, 3),
        "fields": {key: {"match": a == b, **({"poppler": a, "transcribe": b} if a != b else {})}
                   for key, (a, b) in fields.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path, nargs="+")
    parser.add_argument("--cli", default="transcribe")
    parser.add_argument("--out", type=Path, required=True, help="JSON report path under /tmp")
    args = parser.parse_args()
    if not args.out.resolve().is_relative_to("/tmp"):
        parser.error("--out must be under /tmp")
    comparisons = [compare(args.cli, pdf.resolve(), args.out.parent) for pdf in args.pdf]
    results = [result["match"] for item in comparisons for result in item["fields"].values()]
    explained = sum(not result["match"] for item in comparisons if item["presentation_difference"]
                    for result in item["fields"].values())
    args.out.write_text(json.dumps({"matches": sum(results), "checks": len(results), "explained": explained,
                                    "pdfs": comparisons},
                                   indent=2, ensure_ascii=False) + "\n")
    print(f"{sum(results)}/{len(results)} matched across {len(comparisons)} PDFs")
    for item in comparisons:
        differences = [key for key, result in item["fields"].items() if not result["match"]]
        if differences:
            reason = " (matches Poppler content-stream order)" if item["presentation_difference"] else ""
            print(item["pdf"], ", ".join(differences) + reason)
    print(f"{explained} explained presentation differences, {len(results) - sum(results) - explained} unexplained")
    return int(sum(results) + explained != len(results))


if __name__ == "__main__":
    raise SystemExit(main())
