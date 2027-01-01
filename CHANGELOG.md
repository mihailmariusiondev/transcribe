# Changelog

## Unreleased

- No other engine or model steps in on its own: the built-in chain is Gemini alone with one model (`--lang` no longer adds Whisper; `TRANSCRIBE_GEMINI_MODELS` and `--provider` still list more).
- An answer that says the same words four times in a row is a loop: with another engine left it is discarded, else the text is kept, the repeat cut to one copy and `[repetición quitada]` added (Gemini keeps its own check).
- Local engine: a long text comes in paragraphs, and speech it heard without words is marked `[falta texto: ...]` at the end. The mark only passes on the engine's own warning: it does not catch every loss, large ones included.
- The date in the `.md` header is the local time, with its zone (it was UTC).
- `selftest` no longer prints the errors its own fixtures provoke.
- Gemini gets AAC (`.m4a`, `.mp4`, `.aac`) in an M4A, not as raw ADTS. Raw ADTS carries no length, so the length was guessed from the bit rate and the end of the audio could be left out of the transcript without any error. A transcript already made stays cached; run it again with `--no-cache` if its end is missing.
- `--provider groq` with no key set is exit 3 (auth), as the exit table says and as Gemini does; it was exit 1.
- A control character in `--context`, a transcript or a PDF text no longer ends as `read-back mismatch after write` with the file written.
- `--timestamps -o FILE.md` also writes the `.srt` of the cache copy, so a later run of the same audio is a cache hit instead of a second upload.
- The `next_step` of exits 4 and 5 says "the provider" (the message names it) instead of always Groq, and covers an answer that was discarded.
- The Cloudflare ledger keeps the neurons of an upload answered 403 or 429, which may have been billed (it gave them back, so the monthly cap could be passed); only the "free allowance used up" error still gives them back.
- Ctrl+C or SIGTERM in a batch is exit 6 only when an unfinished file has an upload in doubt; with finished files alone it is exit 1, `write_happened: true`.
- Exit 6 after a refused key (403) says to fix the key first, and its description no longer says "never retried": within a run Gemini asks again after a 5xx or a lost answer.
- Once an upload left, only a 4xx other than 403, 408 and 429 proves that it was refused: a 403, a 429, a challenge, a 3xx, an error inside a 200, a failed local engine after it or a full disk is exit 6 (it was exit 3, 5, 4 or 1 with `billed: false`). Keys still rotate and cool down as before, and a run with every key cooling is still exit 5.
- Ctrl+C and SIGTERM end at once in the envelope (exit 6 with an upload in flight, else 1), without waiting for the request; an unexpected error ends in it too.
- An upload whose answer was lost is exit 6: `outcome: "unconfirmed"`, `error.code: "upstream"`, `write_happened: "unknown"` (was exit 4, `write_unverified`, `null`); `data.files[].error_kind` and `billed` are unchanged. In a batch it decides the exit code before any other error.
- An answer cut half-way (`http.client.IncompleteRead`) from Gemini or Cloudflare is that same lost answer; it ended as a local error, exit 1, as if nothing had been sent.
- Docs: AGENTS.md, README, `config.example` and the skill describe the provider chain (`--provider`, else `TRANSCRIBE_PROVIDERS`, else the `gemini` default) instead of "Gemini only"; no code change.
- Debug record: one JSON line per transcribed file (finished, cache hit, error) in `$XDG_STATE_HOME/transcribe/runs.jsonl` with the model family and model, timings, the SHA-256 and every request tried (key name, piece, ms, result, HTTP status, Gemini token counts); `transcribe runs [--last N] [--json]` reads it; the `.md` header gains `Duration` and `Attempts`; `TRANSCRIBE_CALLER` fills `caller`. Model order and fallback are unchanged.
- A recording is transcribed once: a finished text of the same bytes is a cache hit whatever the source path, `--lang` or `--context` (it is found by the hash in the file name in the output and data directories). Any provider's output lands in that cache; `--out FILE.md` also writes the hash-named entry in the data directory. `--model`, `--timestamps` and `--vad` still need a text made that way.
- `TRANSCRIBE_TEXT_DIRS`: roots of a recorder (`audio/<name>.<ext>` paired with `texto/<name>.txt`); a recording with the same bytes as such an audio takes that text, which is copied into the cache.
- A second run on bytes another run is transcribing waits (up to 30 min) and returns its text instead of failing; the lock is per content, not per path, and `--jobs` runs of the same bytes make one call. The wait gives up with exit 1 as before. Idle lock files older than a day are deleted at the start of a run.
- Breaking: Gemini is the only engine by default (`gemini`, was `cloudflare,local`). Whisper (Cloudflare, then Groq) follows it only when `--lang` is one code that is not Romanian; `--provider` and `TRANSCRIBE_PROVIDERS` still set any chain by hand. No language detection: the prompt always says Spanish, Romanian or English, or a mix.
- Breaking: one model from the start to the end of an audio. Models in order `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.6-flash` (`TRANSCRIBE_GEMINI_MODELS`). Up to 1 h the whole audio goes in one request, longer in 30-min pieces on the same model, each given the last lines and speaker names of the piece before; the prompt asks for speaker labels. A 5xx, a lost answer or a timeout waits (10 s, doubling) and asks the same model again, a 429 puts that key on cool-down; a model that cannot finish restarts the whole audio on the next model or provider, never mixing outputs. The `.md` header names the model.
- Gemini answers that stop more than 2 min before the end of a piece that still has sound after the last stamp are discarded (a silent tail is fine). Each request waits at most twice the piece length (1 to 30 min) and a whole recording spends at most 4 min plus twice its length across all models, so a short note ends well inside a caller limit of 15 min. An empty `TRANSCRIBE_GEMINI_MODELS` is a usage error (exit 2), and `--lang` in any name of Romanian (`romanian`, `rumano`, `română`) keeps Whisper out.
- Removed: the per-piece fallback to other providers, the Whisper second opinion on a wordless piece, the one-hour `slow` model cool-down, `--patient` and `TRANSCRIBE_GEMINI_PATIENT`. A codec Gemini cannot take is sent as lossless FLAC instead of falling to another provider; a piece too big for an inline request is halved.
- Gemini silence gate: a piece whose loudest sample is below -50 dBFS (`volumedetect` on the cut piece) is never sent and gives an empty result, because a real run answered "Las matemáticas son muy difíciles." for 5 s of digital silence. The prompt also says to output only `[00:00]` when there is no intelligible speech.
- Gemini HTTP 404 (model missing for a key) cools that key and model until midnight Pacific and moves on, instead of ending the whole Gemini chain.
- Non-speech tags are removed in any case, including `[beep]`, `[Beep]` and `(pitido)`; brackets with other words stay.
- `--allow-empty`: a recording without speech exits 0 with nothing written (empty stdout under `--text`) instead of exit 1. README: use `--out` on a private temporary directory to keep the Markdown of a private recording out of the data directory.
- A file whose per-file lock another process holds now fails (exit 1, `retryable: true` in `--json`, nothing on stdout) instead of exiting 0 with no output; a caller using `--allow-empty` read that as a silent recording and kept an empty transcript. The `locked` count is gone from `--json`.
- Tests: only `CLOUDFLARE_API_TOKEN` set sends nothing to Cloudflare; the self-check passes with `TRANSCRIBE_GROQ_KEYS` set.

- Generate the command reference from CLI help and use synthetic examples.
- Gemini model chain: `TRANSCRIBE_GEMINI_MODELS` (`model[:rpm],...`, best first) replaces the single model; each piece uses the best model that any key can still serve before stepping down, cool-downs (429, retryDelay) are kept per key and model in `gemini-keys.json` (`KEY:MODEL`, old plain entries are ignored), and requests of one key to one model are spaced by 60/rpm. `--model` replaces the chain.
- `--lang` takes a comma list (`es,ro`): Gemini is told the speakers mix those languages; Groq, Cloudflare and the local engine auto-detect.
- `TRANSCRIBE_LANG` (environment or config file) is the language hint when `--lang` is not given, with the same comma-list meaning.
- Groq HTTP 400 `organization_restricted` is treated like a refusal of that key.

- `gemini` provider (opt-in via `--provider gemini` or `TRANSCRIBE_PROVIDERS`), meant to be first in the chain: `gemini-3.5-flash-lite` on pieces of at most 600 s cut from the original audio without re-encoding, validated per piece (finishReason, stamps, loops), retried after 30 s and 2 min, then only the failed piece goes to the next provider. Keys are used in the order of `TRANSCRIBE_GEMINI_KEYS` with persistent cool-downs (`gemini-keys.json`); stamps and non-speech tags are removed unless `--timestamps`, which now works with Gemini. `doctor` lists `gemini_keys`. Replaces the whole-file request, which fabricated text after ~15 min.
- Groq multi-key fallback: `TRANSCRIBE_GROQ_KEYS` names several keys; each upload takes the first one, in order, that is not cooling down, with per-key cool-downs kept in `$XDG_STATE_HOME/transcribe/groq-keys.json` (replaces the single global Groq cool-down in the cache). `doctor --json` lists `groq_keys`. A chain such as `groq,cloudflare,local` falls through to Cloudflare when every key is cooling.
- Provider chain: `cloudflare` (Workers AI `whisper-large-v3-turbo`) then `local` (a command from `TRANSCRIBE_LOCAL_CMD`) by default; `groq` stays as an explicit opt-in (`--provider groq`). `TRANSCRIBE_PROVIDERS` and `--provider` set the chain; any provider failure falls back to the next one.
- Cloudflare spend ledger in `$XDG_STATE_HOME/transcribe/`: free daily neurons first, paid spend capped per month (`TRANSCRIBE_CF_MONTHLY_CAP_USD`, default 1, `0` = free allowance only), Cloudflare error 3036 blocks it until 00:00 UTC. `--dry-run` and `doctor` show provider, neurons and USD.
- `--text` prints only the transcript on stdout. A finished output of any provider is a cache hit unless `--model` is given; `--model` needs one `--provider`.

- Added `selftest` and `selftest --live` for offline fixtures and real local preview, PDF and tool checks.
- Validate Groq replies on use and name any changed required field in the exit-4 error. Persist a cool-down on a rate limit (429).
- Show planned Groq multipart fields in media dry-run JSON and identify PyMuPDF in new local PDF outputs.
- Added a Poppler differential script against public PDFs.

- Added the command inventory and removed an unused typing import.

- `--timestamps`: Groq `verbose_json` segments become `[hh:mm:ss]` lines in the Markdown plus an `.srt` next to it (a separate cache entry).
- `-o FILE.md` names the output file when there is one source.
- README: time ranges, URL input and the Groq usage limits are documented as unsupported.

## 0.2.0 (2026-11-29)

- `--help` names `transcribe doctor [--live] [--json]` and the cost rule (a plain run uploads, `--dry-run` previews).
- Release files: MIT `LICENSE`, `SECURITY.md`, this changelog, and licence in `pyproject.toml`.

## 0.1.0

- Groq Whisper transcription and local PDF extraction with the JSON envelope (schema 2), documented exit codes, offline `doctor`, `--dry-run` preview, no automatic re-upload, cool-down on 429 and an offline test suite. Earlier history is in git.
