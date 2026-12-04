# discord-agent-bot — self notes

The bot's own reference doc: what this project can do and where things live.
Re-created 2026-12-04 after the previous copy was deleted (kb_delete unlinks
files that live inside an import dir — that is by design, not a bug).

## Where things live

- Code: `~/projects/discord-agent-bot/` (main.py + bot/*.py); tests `tests/` run with `uv run pytest -q`
- Config: `config.yaml` (local, gitignored) edited live via the webui at http://100.77.207.49:8321 (token auth) — `POST /api/reload` applies most changes without restart
- Workspace: `workspace/` (memory is `workspace/MEMORY.md`, uploads land in `workspace/uploads/`)
- Permanent log: `state/history.db` (SQLite+FTS5, never trimmed) — `/search <text>` queries it

## User-facing abilities

- Mention the bot in a channel or DM it; it answers in a thread (auto-thread on)
- `ask_user` / `ask_secret` — the agent can pop a question form (choice buttons / modal / hidden secret input) mid-task and continue with the answer
- `tools.approve_tools` in config.yaml lists tools that need an explicit ✅ approve click before each run (e.g. run_shell)
- Reminders and schedules: chat "remind me …" or ask for daily/weekly agent jobs; they also show on /dash
- Dashboard: http://100.77.207.49:8321/dash — live widgets, notifications, schedules panel
- Send non-image files to the bot and they are saved into workspace/uploads/ so the agent can read them

## Conventions

- Momoka (admin) prefers concise Thai replies; dev artifacts (code/comments/tests) are English
- Feature work happens on its own branch, merge only when the user says "merge"
- Never print tokens/keys into chat or logs
