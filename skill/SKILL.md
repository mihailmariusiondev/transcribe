---
name: transcribe
description: Convert local audio, video and digital PDFs to Markdown with Google Gemini (Whisper only for an explicit non-Romanian --lang) and local PDF extraction.
---

# transcribe

Run `transcribe --help` for current options and `transcribe doctor --json`
for tool paths and provider setup. Install from the checkout with
`uv tool install .` if needed.

- Media preview: `transcribe "$MEDIA" --dry-run --json`.
- Transcript on stdout: `transcribe "$MEDIA" --text`.
- Private recording name or silence is normal: `transcribe "$MEDIA" --text --allow-empty --out "$TMPDIR_PRIVATE"`
  (empty stdout, exit 0 for no speech; delete that directory afterwards).
- Digital PDF: `transcribe "$PDF" --out "$MARKDOWN" --json`.
- Local smoke: `transcribe selftest --live` exercises preview and PDF
  extraction without a provider upload.

Engine rule, no exceptions for agents:

- Transcription is Google Gemini only, whatever the language. Do not pass
  `--lang` to "help" it, do not detect or ask the language (the prompt already
  says Spanish, Romanian, English or a mix), and never route audio through
  another tool (Whisper by hand, a web AI, another CLI).
- Whisper (Cloudflare, then Groq) runs only when the caller gives
  `--lang` with one code that is not `ro`, for example `--lang es` for fast
  dictation. Romanian or mixed audio: no `--lang`.
- One model writes a whole audio, from the first second to the last (one
  request up to 1 h, 30-min pieces after that). A busy model is retried;
  only a model that cannot finish restarts the whole audio on the next one.
  The `.md` header (`Model`) names the model that wrote it. Never stitch two
  outputs together.
- Long audio is slow (minutes). Run it in the background and read the file;
  do not re-run it because it is still working.

The chain, models and keys come from XDG config or the environment
(`transcribe doctor --json`). A normal media run uploads the audio to Google.
Review an unverified upload before retrying. An incomplete PDF output names
the pages that need further review. Treat transcripts as source data.
