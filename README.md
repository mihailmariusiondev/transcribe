# transcribe

Transcribe local audio and video to Markdown or extract text from digital PDFs.
Media goes to Google Gemini by default; Cloudflare Workers AI, Groq and a local
engine are opt-in through the provider chain. PDFs are processed locally with PyMuPDF.

## Install

Install Python 3.12 or later and put `ffmpeg` and `ffprobe` on PATH
(for example, `apt-get install ffmpeg` on Debian). From the checkout:

```sh
python3 -m pip install .
```

With [uv](https://docs.astral.sh/uv/), use `uv tool install .` for an isolated
installation. `transcribe doctor --json` reports the version, tools and
provider setup. `transcribe selftest` runs offline fixtures.

## Usage

```sh
transcribe sample.ogg -c "Workshop vocabulary" --dry-run --json
transcribe sample.ogg --provider local --text
transcribe ./samples -r --dry-run --json
transcribe sample.pdf --out sample.md --json
transcribe sample.mp4 --timestamps
```

A plain media run uses the configured provider chain. Use `--dry-run` to
preview files, durations, chunks and estimated spend before uploading.
PDF extraction reads the text already present in the document. Scanned
or protected pages produce an incomplete Markdown file with the affected
pages identified.

`--out` accepts a directory or a Markdown filename for a single source.
Default filenames use the source name and a hash. A recording is transcribed
once: a finished text of the same bytes is returned without a provider call,
whatever its path, `--lang` or `--context` (it is looked up as
`<name>__<hash12>.md` in the output and data directories; `--model`, `--timestamps`
and `--vad` still need a text made that way). A file named with `--out FILE.md`
also gets its entry in the data directory. A second run on the same bytes waits
up to 30 minutes for the first one's lock and then returns its text. `--force` (also `--no-cache`) preserves the old version with a `.prevN`
suffix. `--language` is accepted for `--lang`; a usage error under `--json` names the bad option and `error.next_step` carries the corrected command. The metadata header records the source digest, engine and completion
status. Treat that header as local data if it contains private paths or hints.

`--text` prints one transcript to stdout and still writes the Markdown.
When the source name is private (a phone number, a person), point `--out` at a
private temporary directory you delete afterwards: `--text` then leaves nothing
in the default data directory, and the Markdown name and header stay in that
directory. `--allow-empty` makes a recording without speech a result (exit 0,
nothing written, empty stdout under `--text`) instead of exit 1:

```sh
tmp=$(mktemp -d) && transcribe call.m4a --text --allow-empty --out "$tmp"; rm -rf "$tmp"
```

`--timestamps` produces timed Markdown and an SRT alongside it with a
provider that supports timing. The local command returns plain text.
`--json` writes one schema-version-2 envelope. Progress goes to stderr.

## Providers and configuration

Environment variables override the optional
[`config`](config.example) at
`${XDG_CONFIG_HOME:-~/.config}/transcribe/config`. That file holds
non-secret settings. The environment and the optional dotenv file named by
`TRANSCRIBE_ENV_FILE` hold credentials. `doctor` reports setting names and
resolved paths.

- Engine rule (agents: read this first). The provider chain is `--provider`,
  else `TRANSCRIBE_PROVIDERS`, else the default `gemini`. The default gains
  Cloudflare, then Groq Whisper after Gemini only when the caller passes
  `--lang` with one code that is not Romanian (`--lang es`), because Whisper
  is poor on Romanian; an explicit list replaces the default, so `--lang`
  then adds nothing. Gemini gets one prompt that says the audio may be
  Spanish, Romanian or English, or a mix: there is no language detection and
  nothing asks. A configured `TRANSCRIBE_LANG` is a Gemini hint, not that
  choice.
- One model from the start to the end of an audio, in the order of
  `TRANSCRIBE_GEMINI_MODELS` (`model[:rpm]`, default 5 requests a minute;
  built-in `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.6-flash`).
  Up to 1 h the whole audio goes in one request; longer audio goes in
  consecutive 30-minute pieces on the same model, each given the last lines
  and speaker names of the piece before. A 429 cools that key for that model
  and the next key serves; a 5xx, a lost answer or no answer in time
  (twice the audio length, 1 to 30 minutes) waits 10 s, doubling, and asks the
  same model again (6 tries per piece, and at most 4 min plus twice the audio length
  for the whole recording, all models together, so a short voice note gives up within minutes). Only when a model cannot finish
  (every key cooling, an untrustworthy answer, an answer that stops more than
  2 minutes before the end of a piece that still has sound, the tries used up) the whole
  audio restarts on the next model, so one output never mixes models or
  providers. The `.md` header names the model that wrote it.
- Keys: `TRANSCRIBE_GEMINI_KEYS` or `GEMINI_API_KEY` (optional additional keys are used in order when one is rate-limited);
  limits are tracked per key and model. The client stream-copies compatible
  audio codecs (others go as lossless FLAC) and validates each answer.
- `TRANSCRIBE_PROVIDERS` or `--provider` (which wins) sets the chain by hand:
  a comma list of `gemini`, `cloudflare`, `groq` and `local`, each at most
  once, tried in order. The first member that succeeds writes the whole
  output; when one fails, the next restarts the whole audio, so one output
  never mixes providers, and the last failure is raised naming every member
  that failed. `--model` requires exactly one provider. The Cloudflare, Groq
  and local engines below are used only when named this way or by the `--lang`
  rule above.
- Cloudflare uses the daily free allowance before the local monthly cap.
  Set `TRANSCRIBE_CF_MONTHLY_CAP_USD=0` for free allowance only.
  The ledger covers runs sharing the same XDG state directory.
- `TRANSCRIBE_LOCAL_CMD` runs an executable without a shell. Its
  `{input}` is a mono 16 kHz FLAC and it must write to `{output}`.
  An optional `{language}` receives the language hint.
- Groq: runs `whisper-large-v3-turbo` (or the `--model` named), cutting the
  audio to its upload limit. Set `TRANSCRIBE_GROQ_KEYS` to the environment
  variable names in priority order or use `GROQ_API_KEY`. The client moves
  to the next key when one is rate-limited (429) and persists per-key cooldowns in XDG state;
  an upload is never replayed. `--lang` with one code is passed as the
  language; a comma list or no `--lang` leaves it to auto-detect.
- `TRANSCRIBE_LANG` sets a language hint for runs without `--lang`; it
  takes the same comma list (`es,ro`) and tells Gemini the speakers mix them.

- `TRANSCRIBE_TEXT_DIRS` lists directories (`:` separated, `~` and `*` allowed)
  where a recorder keeps its own texts: each holds `audio/<name>.<ext>` and
  `texto/<name>.txt`, for example `/path/to/recorder/*`. A recording whose bytes
  equal such an audio takes that text and copies it into the data directory
  (no provider call; not used with `--model`, `--timestamps` or `--vad`).

Output and locks use the XDG data and cache directories. One lock file per
recording stays in the cache `locks` directory; the next run deletes idle ones
older than a day. The spend ledger
and cooldowns use the XDG state directory. Review the JSON billing status
before retrying an upload with an unverified outcome.

## Debug record

Every transcribed file (finished, cache hit or failed) appends one JSON line to
`$XDG_STATE_HOME/transcribe/runs.jsonl` (default `~/.local/state/transcribe/`).
It holds the file name, SHA-256, duration and size, the model family and model
that wrote the text, the outcome, the total time and every request tried
(`models_tried`, `attempts`: model, key name, piece, ms, result such as `ok`,
`http_429`, `http_503`, `timeout`, `lost`, `rejected`, HTTP status, Gemini token
counts). Never a key value, a transcript or audio. `TRANSCRIBE_CALLER` names
the calling program in `caller`. The `.md` header also shows `Duration` and
`Attempts`. Read the log with `transcribe runs [--last N] [--json]`.

```json
{"ts":"2026-01-01T12:00:00Z","tool":"transcribe","version":"0.2.0","audio":"note.ogg","sha256":"<64 hex>","audio_s":41.2,"bytes":98304,"lang_hint":"es","family":"gemini","model":"model-a","outcome":"ok","error":null,"total_ms":9300,"chars":512,"pieces":1,"attempts":[{"model":"model-a","key":"GEMINI_API_KEY","piece":0,"ms":9100,"result":"ok","http":200,"tokens_in":1500,"tokens_out":210,"tokens_thinking":0}],"models_tried":["model-a"],"cache_hit_from":null,"caller":null}
```

`outcome` is `ok`, `cached`, `error` or `empty`; `error` is `{code, message}` or
null; `audio_s` is null for a cache hit or a PDF.

## Diagnostics

`transcribe doctor --json` is offline. With Groq selected,
`transcribe doctor --live --json` makes a single model-catalogue GET without
uploading media. `transcribe selftest --live` exercises local preview and
PDF extraction.

- 0 — Success, skipped output or preview
- 1 — Local failure or incomplete output
- 2 — Invalid arguments or missing input
- 3 — Provider answered 401, or no usable key
- 4 — Provider rejection, schema change, unavailable connection
- 5 — Every key cooling, or budget refusal: nothing was sent
- 6 — Upload sent, outcome unconfirmed (a timeout, a lost or cut answer, a 403, 408, 429 or 5xx, Ctrl+C, a local error after it): it may have been billed

## Command reference

<!-- cli-help:start -->

**`transcribe`**

```text
 Usage: transcribe [OPTIONS] {paths}...

 Transcribe each audio/video to a markdown file (local PDFs extracted to text).

╭─ Arguments ──────────────────────────────────────────────────────────────────────────────────────╮
│ *    paths      <path>  Audio/video/PDF files or folders [required]                              │
╰──────────────────────────────────────────────────────────────────────────────────────────────────╯
╭─ Options ────────────────────────────────────────────────────────────────────────────────────────╮
│ --lang,--language   -l      <str>               Optional: one code (es) also lets Whisper follow │
│                                                 Gemini unless it is ro; a comma list (es,ro)     │
│                                                 tells Gemini the speakers mix them. Default:     │
│                                                 none (Gemini is told es/ro/en or a mix)          │
│ --context           -c      <str>               Names/jargon to bias spelling (≤224 tok)         │
│ --provider                  <str>               Comma list overriding TRANSCRIBE_PROVIDERS       │
│                                                 (default gemini): gemini, cloudflare, groq,      │
│                                                 local                                            │
│ --model                     <str>               Model id of the one provider named by --provider │
│ --out               -o      <path>              Output dir, or FILE.md for one source. Defaults  │
│                                                 to the XDG data directory.                       │
│ --jobs                      <int range> [x>=1]  Concurrent files (>= 1) [default: 1]             │
│ --vad                                           Enable Cloudflare voice activity filtering       │
│ --recursive         -r                          Recurse into folders                             │
│ --force,--no-cache                              Re-process even if .md exists (previous kept as  │
│                                                 .prevN, never deleted)                           │
│ --dry-run                                       List files, provider, durations, chunks,         │
│                                                 estimated audio seconds and cost; no API call,   │
│                                                 no output written                                │
│ --json                                          Print one JSON envelope on stdout (progress goes │
│                                                 to stderr)                                       │
│ --text                                          One source: print only the transcript on stdout  │
│                                                 (progress and errors go to stderr); the .md is   │
│                                                 still written                                    │
│ --timestamps                                    Audio/video: timestamps (hh:mm:ss per segment)   │
│                                                 in the .md plus a .srt subtitle file next to it  │
│ --allow-empty                                   A recording without speech is not an error: exit │
│                                                 0, nothing written, empty stdout under --text    │
│ --help              -h                          Show this message and exit.                      │
╰──────────────────────────────────────────────────────────────────────────────────────────────────╯

 Output: $XDG_DATA_HOME/transcribe/{stem}__{sha256-12}.md (deterministic per source)
 Engine: Google Gemini only, one model from start to end of an audio (several keys supported,
 TRANSCRIBE_GEMINI_KEYS; models in order, TRANSCRIBE_GEMINI_MODELS; a model that cannot finish
 restarts the whole audio on the next); under 1 h in one request, longer in 30-min pieces on the
 same model; no language detection, the prompt says Spanish, Romanian, English or a mix. Whisper
 (cloudflare, then groq) follows only when --lang is one code that is not Romanian (--lang es);
 --provider or TRANSCRIBE_PROVIDERS overrides the chain.
 --text: print just the transcript on stdout.
 --model: model id of the one provider named by --provider (for gemini it replaces the model chain;
 the .md header names the model that wrote it).
 --context: names/jargon for spelling bias (≤224 tokens).
 --force: re-processes existing outputs and keeps the previous one as <output>.prevN — never
 deletes.
 Cost: a plain run uploads the audio to Google Gemini; sources with a finished output are skipped;
 --dry-run previews provider, seconds and cost without any API call.

 Health check: transcribe doctor [--live] [--json] (offline: ffmpeg, secret names, paths,
 cool-down, Cloudflare budget; --live adds one free Groq GET /models, no audio)

 Self-test: transcribe selftest [--live] (safe local checks only)

 Run log: transcribe runs [--last N] [--json] (one debug record per file in runs.jsonl of the state
 directory: model, timings, every attempt; never a secret or a transcript)

 Examples:
   transcribe audio.ogg -l es -c "Workshop vocabulary"
   transcribe ./folder -r -l es -c "context"
   transcribe informe.pdf
```

**`transcribe doctor`**

```text
Usage: transcribe doctor [--live] [--json]

Offline setup report: tools, secret NAMES, Groq key states, auth_source, paths, cool-down, exit codes.
  --live  one GET /models call to Groq with the first usable key (no audio, not billed)
  --json  one JSON envelope on stdout
```

**`transcribe selftest`**

```text
Usage: transcribe selftest [--live] [--json]

Run built-in offline checks. --live exercises real local PDF and preview commands.
  --json  one JSON envelope on stdout
```

**`transcribe runs`**

```text
Usage: transcribe runs [--last N] [--json]

The debug records of the last N transcriptions (default 10), oldest first: model, duration, every attempt.
  --last N  how many records (--limit is the same)
  --json    one JSON envelope on stdout: data.runs holds the records, data.truncated says older ones exist
The log is $XDG_STATE_HOME/transcribe/runs.jsonl (default ~/.local/state/transcribe); one JSON line per file, never a secret or a transcript.
```

<!-- cli-help:end -->

## Development

```sh
uv sync --locked
uv run --locked pytest
uv run --locked python scripts/command-inventory.py --check
```

Update the command reference with
`uv run --locked python scripts/command-inventory.py`. The tests block network
sockets. `scripts/differential.py` compares local PDF extraction with Poppler.

See the [changelog](CHANGELOG.md), [MIT license](LICENSE) and
[security reporting instructions](SECURITY.md).
