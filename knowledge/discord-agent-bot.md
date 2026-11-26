# discord-agent-bot — quick reference

Lightweight Discord agent in `~/projects/discord-agent-bot` (local git only).

- Entry point: `uv run python main.py` (config: `config.yaml`, secrets in `.env`)
- Gateway: discord.py; agent loop in `bot/agent.py`; LLM calls via OpenAI-compatible
  `/v1/chat/completions` with tool calling
- Skills: `skills/<name>/SKILL.md`, hot-reloaded with `/reload`
- Plugins: `plugins/<name>/` (in-process, agent can create its own with `plugin_create`)
- Knowledge base: `state/knowledge.db` (SQLite + FTS5 trigram); drop `*.md` / `*.txt`
  into `knowledge/` and run `/reload` to import
- Web UI: http://127.0.0.1:8321 — config form, raw YAML, status, knowledge search
- State to keep: `state/stats.db`, `state/history.db`, `state/reminders.db`,
  `state/knowledge.db`, `workspace/MEMORY.md`
- Tests: `uv run python -m pytest tests/ -q`

Restart flow after code changes: stop the running process, start
`uv run python main.py`, wait for `slash commands synced`.
