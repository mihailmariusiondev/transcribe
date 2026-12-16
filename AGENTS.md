# transcribe
CLI that turns audio/video into text with Google Gemini (one model per audio; Whisper on Cloudflare/Groq only for an explicit non-Romanian `--lang`, or by `--provider`) and extracts digital PDF text locally.
Skill: `skill/SKILL.md`

## Commands
| Task | Command |
|------|---------|
| Install | `uv sync --locked` |
| Test | `uv run --locked pytest` |
| Test one | `uv run --locked pytest tests/test_cli.py -k NAME` |
| Command inventory | `uv run --locked python scripts/command-inventory.py` (CI runs it with `--check`) |
| Build | `uv build` |

## Runtime
- Python 3.12+, uv, ffmpeg (audio/video input).

## Gotchas
- Engine rule: Gemini only, no language detection (the prompt names Spanish, Romanian, English or a mix); one model from start to end of an audio (whole audio in one request up to 1 h, else 30-min pieces on the same model); 5xx/429/timeout retry the same model, and only a model that cannot finish restarts the whole audio on the next; Whisper never runs unless `--lang` is one code other than `ro`. Keep README, `skill/SKILL.md` and `config.example` in line with it.
- Config is optional `KEY=VALUE` lines in `$XDG_CONFIG_HOME/transcribe/config` (template: `config.example`); the environment wins over it. Only names registered in `src/transcribe/runtime.py` are accepted.
- Secrets (`GROQ_API_KEY`, `CLOUDFLARE_WORKERS_AI_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `GEMINI_API_KEY`) come from the environment or the dotenv file named by `TRANSCRIBE_ENV_FILE`, never from the config file.
- Each file transcribed appends one debug record to `runs.jsonl` in the state directory (`_record_run`; schema in README "Debug record"); it must never hold a key value, transcript text or audio.
- Data, cache and state live under `transcribe/` in `XDG_DATA_HOME`, `XDG_CACHE_HOME` and `XDG_STATE_HOME`; the spend ledger is in state so a cache wipe keeps it.
- `doctor --live` makes one real provider request (model-catalogue GET, no media): run it by hand only. Tests are offline with synthetic inputs.
