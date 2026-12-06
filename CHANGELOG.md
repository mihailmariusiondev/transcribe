# Changelog

## Unreleased

- Gemini second opinion: a piece that passed the silence gate (so it has sound) and that Gemini answers with the no-speech marker `[00:00]` (or only tags) is no longer empty at once. When providers other than `local` follow Gemini in the chain, that piece alone goes down them (Cloudflare Whisper first, with its voice filter on). Their text is kept only if it has at least 2 words outside a short generic list (`thank you`, `i'm sorry`, `music`, `gracias`, `sí`, `ok`) and none of the Whisper invention phrases of the Grabador app (`Gracias por ver`, `Subtítulos realizados por`, `Nu uitați să vă abonați`...); `.`, `Thank you.`, `Sí. Gracias.` and the like stay empty. A failed second opinion keeps the piece empty and the run goes on (exit 0 with `--allow-empty`). The local engine is never asked: it is too slow for a long run and its errors are not covered by the list. The decision is logged at info level (on a failure the exception class, `kind` and `billed`) without any words. Gemini alone, and silent pieces, are unchanged.
- Gemini never sleeps to retry a piece. The 30 s and 2 min backoffs are gone: a 5xx, an invalid answer or a request not answered in `10 + seconds/2` s (at most 300) steps down to the next model at once, a late answer also cools that model on every key for 1 h (`slow` in `gemini-keys.json`), and the last model's failure sends the piece to the next provider. Measured on a 23 s clip: the big models took 80-200 s for the same answer the lite ones gave in 1.5 s.
- `--patient` / `TRANSCRIBE_GEMINI_PATIENT=1`: deadline `max(600, 3 x seconds)`, a late answer steps down for that piece without writing the shared `slow` cool-down, and a `slow` cool-down written by a fast caller is ignored. A cool-down that is not extended keeps its original reason.
- Gemini silence gate: a piece whose loudest sample is below -50 dBFS (`volumedetect` on the cut piece) is never sent and gives an empty result, because a real run answered "Las matemáticas son muy difíciles." for 5 s of digital silence. The prompt also says to output only `[00:00]` when there is no intelligible speech.
- Gemini HTTP 404 (model missing for a key) cools that key and model until midnight Pacific and moves on, instead of ending the whole Gemini chain.
- Non-speech tags are removed in any case, including `[beep]`, `[Beep]` and `(pitido)`; brackets with other words stay.
- `--allow-empty`: a recording without speech exits 0 with nothing written (empty stdout under `--text`) instead of exit 1. README: use `--out` on a private temporary directory to keep the Markdown of a private recording out of the data directory.
- A file whose per-file lock another process holds now fails (exit 1, `retryable: true` in `--json`, nothing on stdout) instead of exiting 0 with no output; a caller using `--allow-empty` read that as a silent recording and kept an empty transcript. The `locked` count is gone from `--json`.
- Tests: only `CLOUDFLARE_API_TOKEN` set sends nothing to Cloudflare; the self-check passes with `TRANSCRIBE_GROQ_KEYS` set.

- Generate the command reference from CLI help and use synthetic examples.
- Gemini model chain: `TRANSCRIBE_GEMINI_MODELS` (`model[:rpm],...`, best first) replaces the single model; each piece uses the best model that any key can still serve before stepping down, cool-downs (429, retryDelay, 401/403) are kept per key and model in `gemini-keys.json` (`KEY:MODEL`, old plain entries are ignored), and requests of one key to one model are spaced by 60/rpm. `--model` replaces the chain.
- `--lang` takes a comma list (`es,ro`): Gemini is told the speakers mix those languages; Groq, Cloudflare and the local engine auto-detect.
- `TRANSCRIBE_LANG` (environment or config file) is the language hint when `--lang` is not given, with the same comma-list meaning.
- Groq HTTP 400 `organization_restricted` cools the key for a day and rotates, like a refusal.

- `gemini` provider (opt-in via `--provider gemini` or `TRANSCRIBE_PROVIDERS`), meant to be first in the chain: `gemini-3.5-flash-lite` on pieces of at most 600 s cut from the original audio without re-encoding, validated per piece (finishReason, stamps, loops), retried after 30 s and 2 min, then only the failed piece goes to the next provider. Keys rotate through `TRANSCRIBE_GEMINI_KEYS` with persistent cool-downs (`gemini-keys.json`); stamps and non-speech tags are removed unless `--timestamps`, which now works with Gemini. `doctor` lists `gemini_keys`. Replaces the whole-file request, which fabricated text after ~15 min.
- Groq key rotation: `TRANSCRIBE_GROQ_KEYS` names several keys; each upload tries them in order and moves to the next on 429, 401, 403 or a challenge, with per-key cool-downs kept in `$XDG_STATE_HOME/transcribe/groq-keys.json` (replaces the single global Groq cool-down in the cache). `doctor --json` lists `groq_keys`. A chain such as `groq,cloudflare,local` falls through to Cloudflare when every key is cooling.
- Provider chain: `cloudflare` (Workers AI `whisper-large-v3-turbo`) then `local` (a command from `TRANSCRIBE_LOCAL_CMD`) by default; `groq` stays as an explicit opt-in (`--provider groq`). `TRANSCRIBE_PROVIDERS` and `--provider` set the chain; any provider failure falls back to the next one.
- Cloudflare spend ledger in `$XDG_STATE_HOME/transcribe/`: free daily neurons first, paid spend capped per month (`TRANSCRIBE_CF_MONTHLY_CAP_USD`, default 1, `0` = free allowance only), Cloudflare error 3036 blocks it until 00:00 UTC. `--dry-run` and `doctor` show provider, neurons and USD.
- `--text` prints only the transcript on stdout. A finished output of any provider is a cache hit unless `--model` is given; `--model` needs one `--provider`.

- Added `selftest` and `selftest --live` for offline fixtures and real local preview, PDF and tool checks.
- Validate Groq replies on use and name any changed required field in the exit-4 error. Persist a cool-down on 403, 429 and HTTP challenges.
- Show planned Groq multipart fields in media dry-run JSON and identify PyMuPDF in new local PDF outputs.
- Added a Poppler differential script against public PDFs.

- Added the command inventory and removed an unused typing import.

- `--timestamps`: Groq `verbose_json` segments become `[hh:mm:ss]` lines in the Markdown plus an `.srt` next to it (a separate cache entry).
- `-o FILE.md` names the output file when there is one source.
- README: time ranges, URL input and the Groq quota are documented as unsupported.

## 0.2.0 (2026-11-29)

- `--help` names `transcribe doctor [--live] [--json]` and the cost rule (a plain run uploads, `--dry-run` previews).
- Release files: MIT `LICENSE`, `SECURITY.md`, this changelog, and licence in `pyproject.toml`.

## 0.1.0

- Groq Whisper transcription and local PDF extraction with the JSON envelope (schema 2), documented exit codes, offline `doctor`, `--dry-run` preview, no automatic re-upload, cool-down on 429 and an offline test suite. Earlier history is in git.
