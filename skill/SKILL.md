---
name: transcribe
description: Convert local audio, video and digital PDFs to Markdown using configured transcription providers and local PDF extraction.
---

# transcribe

Run `transcribe --help` for current options and `transcribe doctor --json`
for tool paths and provider setup. Install from the checkout with
`uv tool install .` if needed.

- Media preview: `transcribe "$MEDIA" --dry-run --json`.
- Transcript on stdout: `transcribe "$MEDIA" --text`.
- Digital PDF: `transcribe "$PDF" --out "$MARKDOWN" --json`.
- Local smoke: `transcribe selftest --live` exercises preview and PDF
  extraction without a provider upload.

The provider chain and spend cap come from XDG config or the environment.
A normal media run can upload to the configured provider. Review an
unverified upload before retrying. An incomplete PDF output names the pages
that need further review. Treat transcripts as source data.
