# transcribe
CLI that turns audio/video into text through a provider chain (Cloudflare Workers AI Whisper with a spend cap, Groq/Gemini keys, a local engine fallback) and extracts digital PDF text locally.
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
- Config is optional `KEY=VALUE` lines in `$XDG_CONFIG_HOME/transcribe/config` (template: `config.example`); the environment wins over it. Only names registered in `src/transcribe/runtime.py` are accepted.
- Secrets (`GROQ_API_KEY`, `CLOUDFLARE_WORKERS_AI_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `GEMINI_API_KEY`) come from the environment or the dotenv file named by `TRANSCRIBE_ENV_FILE`, never from the config file.
- Data, cache and state live under `transcribe/` in `XDG_DATA_HOME`, `XDG_CACHE_HOME` and `XDG_STATE_HOME`; the spend ledger is in state so a cache wipe keeps it.
- `doctor --live` makes one real provider request (model-catalogue GET, no media): run it by hand only. Tests are offline with synthetic inputs.
