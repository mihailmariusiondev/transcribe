# transcribe

- Transcribe local audio and video through the configured engine chain. Extract digital PDF text locally.
- `src/transcribe/` contains the CLI, provider clients, output handling and diagnostics. `tests/` uses synthetic inputs. `scripts/` holds release and verification tooling.
- Build with `uv build`. Set up with `uv sync --locked` and run the offline suite with `uv run --locked pytest`.
- Regenerate the README help with `uv run --locked python scripts/command-inventory.py` when CLI help changes.
- Never commit personal data. Put non-secret settings in `$XDG_CONFIG_HOME/transcribe/config` (defaults to `~/.config/transcribe/config`). Use the environment or an external dotenv file for credentials.
- To run a real pre-publish check, wire the Grabador repo's `server/e2e.py` into a pre-push hook: one real transcription through a running receiver. Never run it on a schedule.
