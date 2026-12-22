# discord-agent-bot

Lightweight self-hosted Discord agent gateway, Hermes-style:

- **Discord gateway** (discord.py) — DMs, mention-gated guild channels, auto-thread per conversation, slash commands
- **Any OpenAI-compatible LLM** — vLLM, Ollama (`/v1`), Hermes gateway, OpenAI, ... (`/v1/chat/completions` + tool calling)
- **Skills** — drop a `SKILL.md` folder into `skills/`, then `/reload`; the catalog goes into the system prompt and the agent loads full bodies on demand via `read_skill`
- **MCP tools** — stdio (`command/args`) and streamable-HTTP (`url`) servers in `config.yaml`, hot-reloaded via `/reload`
- **Built-in tools** — `web_fetch`, `web_search`, `read_file`/`write_file`/`list_files` (jailed to `workspace/`), optional admin-only `run_shell`
- **Memory** — `workspace/MEMORY.md` edited by the agent via `memory_read`/`memory_write`; injected into the system prompt each turn
- **Vision** — image attachments *and* MCP screenshots (browser tools) are sent to the model as base64 parts (needs a vision-capable model); `send_file` posts workspace files back to the channel
- **Session persistence** — per-channel history saved under `state/` and restored on restart; `/reset` clears both memory and disk
- **Transparent response** — with `discord.transparent` the bot posts a live "working…" trail and edits it in place as it calls tools (rollover to a new message at the length limit; the final answer replaces the last message)
- **Reactions** — with `discord.reactions` the bot marks the user's message 👀 while working and swaps it for ✅ once the reply is out (⚠️ instead when the turn errored); emojis configurable via `react_working`/`react_done`/`react_error`
- **Stop a turn** — send `หยุด` or `stop` by itself in the same DM, channel, or thread. Yume replies `หยุดแล้ว` and cancels your running and queued turns there; bot admins can stop all turns there, including scheduled agent runs. Other sessions and future scheduled runs are unaffected. Completed actions are not undone, and external work already dispatched may still finish.
- **Retry answer** — when a live Discord turn receives tool results but the model fails, the original requester can regenerate the answer with tools disabled. The button is valid for up to 10 minutes in the same channel, until another turn, reset, successful manual compaction, or restart. An interrupted tool batch reports the unknown outcome and unrun calls instead of retrying them.
- **Secret prompt** — `ask_secret` lets the agent request a password/token via a private Discord popup (button + modal); the value is stored in memory only and substituted into tool arguments as `{{secret:name}}` at dispatch — the model sees the placeholder, never the value (config `tools.ask_secret`, `ask_secret_timeout`, `secret_ttl`)
- **Ask the user (feat/ask-user)** — `ask_user` generalizes the popup: mid-task the agent can post a question with 2-5 choice buttons (or a free-text modal when no choices); the ANSWER is public to the agent and returns in the tool result ("user answered: …"), asker-only + double-answer guarded, timeout → explicit ERROR (config `tools.ask_user`, `ask_user_timeout`)
- **Tool approval gate (feat/tool-approval)** — list tool names in `tools.approve_tools` (raw YAML, e.g. `[run_shell]`) and every dispatch of those tools first posts 🛡 approve/deny buttons with an args preview; the tool runs only on an explicit ✅ (asker-only, double-decide guarded, timeout/deny/missing hook → the tool is NOT executed and the model gets an explicit ERROR). Empty list = feature off (config `tools.approve_tools`, `approve_timeout`)
- **Saved attachments (feat/attachment-files)** — non-image (and oversized) message attachments are downloaded into `workspace/uploads/` (`<timestamp>_<safe-name>`), and the model's note now carries the saved path with a read_file hint, so "summarize this PDF" just works; images within the inline limit keep the base64 path unchanged
- **History & search** — every message also lands in a SQLite + FTS5 log; `/search <text>` finds anything ever said in any channel (admin)
- **Auto-compaction** — when the prompt passes `compression.threshold` of the context window, old messages are folded into a rolling summary by one LLM call; `/compact` triggers it manually (admin)
- **Catch-up digest** — on reconnect the bot reads what was posted while it was offline and answers each channel once with a combined reply
- **Usage stats** — `/stats` shows messages/replies/LLM calls/tokens/tool calls since startup (admin)

No queue, no server: sessions are plain JSON files, memory is a markdown file, and the only
database is the optional single-file SQLite history log.

## Deploy with Docker Compose

Requires Docker Engine with the Compose plugin (or Docker Desktop). No host Python,
Node.js, or browser install needed. The image bundles React Admin, Chromium, and
`agent-browser` registered as a built-in MCP server with the core tool profile.

1. Copy `.env.example` to `.env` on a fresh install. If `.env` already exists, add
   the missing variables without overwriting it. Set `DISCORD_BOT_TOKEN`, your
   numeric `YUME_DISCORD_USER_ID`, and `YUME_WEBUI_TOKEN` (generate one with
   `openssl rand -hex 32`). Enable **Message Content Intent** in the Discord
   Developer Portal. Stop any existing instance using the same bot token first.
2. Set `YUME_LLM_BASE_URL`, `YUME_LLM_MODEL`, and `LLM_API_KEY` for your
   OpenAI-compatible provider as needed. Default URL is
   `http://host.docker.internal:20128/v1`; it must be reachable from the container.
   On Linux, a host service listening only on `127.0.0.1` is not reachable via the
   host gateway. Use a reachable address and firewall it appropriately.
3. Run `docker compose up -d --build`. Check `docker compose ps` and
   `docker compose logs -f yume`. Open <http://localhost:8321/admin/> and sign in
   with `YUME_WEBUI_TOKEN`. If the host port is taken, set `YUME_PORT` in `.env`.
   Compose binds to loopback by default; keep it private or use a trusted HTTPS
   reverse proxy. Only the configured Discord user is allowed on a fresh install.

Config, editable skills, identity, workspace, plugins, and SQLite state are saved
in the `data` volume. Settings from `YUME_DISCORD_USER_ID`, `YUME_WEBUI_TOKEN`,
`YUME_LLM_BASE_URL`, and `YUME_LLM_MODEL` seed only the first launch. After setup,
change persisted settings in Admin, then restart if required. `.env` changes to
runtime credentials require container recreation (`docker compose up -d`). Fresh
volumes seed bundled skills and the hello plugin; upgrades do not overwrite edits.
Run `docker compose up -d --build` again to update; back up the `data` volume and
`.env` separately. Do not run `docker compose down -v` if you want to keep data.

## Quick start

```bash
uv sync
cp config.yaml.example config.yaml   # local config (gitignored) — edit as needed
cp .env.example .env                 # put DISCORD_BOT_TOKEN (and LLM_API_KEY if needed) in .env
uv run python main.py
```

Discord dev portal (https://discord.com/developers/applications):

1. New Application → Bot → copy the token into `.env` as `DISCORD_BOT_TOKEN`.
2. Bot page → Privileged Gateway Intents → enable **Message Content Intent**.
3. OAuth2 URL Generator → scopes `bot` + `applications.commands`; permissions: View Channels, Send Messages, Send Messages in Threads, Create Public Threads, Embed Links, Attach Files, Read Message History.
4. Open the invite URL, add the bot to your server.
5. In `config.yaml`, set `discord.admin_users: ["<your Discord user id>"]` so you can use `/reload`.

Point `llm.base_url` at any OpenAI-compatible endpoint that honors the `tools` parameter and set `llm.model` to a model id it serves (some gateways don't expose `GET /v1/models` — just set the id directly, e.g. `auto`). Keyless local servers work with an empty `LLM_API_KEY`.

## Adding skills

```
skills/
  my-skill/
    SKILL.md     # frontmatter: name, description; body: instructions
```

Then `/reload` in Discord. Skills are instructions (not code) — the agent reads them via the `read_skill` tool only when relevant, so the prompt stays small.

## Adding MCP servers

```yaml
mcp:
  servers:
    filesystem:
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "./workspace"]
    agent-browser:             # real browser control (core profile keeps the context small)
      command: agent-browser
      args: [mcp, --tools, core]
      env:
        AGENT_BROWSER_SESSION: yume  # isolated session; omit to share the default one
    remote:
      url: https://example.com/mcp
```

Then `/reload`. Tools appear as `mcp_<server>_<tool>` in the agent's tool list.

## Identity: SYSTEM.md / SOUL.md

Two optional files next to `config.yaml` separate *instructions* from *persona*:

- `SYSTEM.md` — the system prompt. When present it replaces `agent.system_prompt`.
- `SOUL.md` — the persona (character, voice, values). Appended to the prompt as a `# Who you are (soul)` section.

Both are optional; missing files fall back to the default prompt with no persona.
Paths are configurable:

```yaml
identity:
  system_file: SYSTEM.md
  soul_file: SOUL.md
```

Start from `SYSTEM.md.example` / `SOUL.md.example`. Edits apply to **live conversations automatically** — the system prompt is re-synced every message, no `/reset` needed (`/reload` also re-reads them and reports `identity: SYSTEM+SOUL`).

## Memory

The agent keeps durable facts in `workspace/MEMORY.md` (path configurable under `memory:`). The
file (capped by `memory.max_prompt_chars`) is injected into the system prompt every turn, and the
agent updates it via `memory_read` / `memory_write`. Set `memory.enabled: false` to remove both
tools and the injection. Unlike session history, memory survives `/reset` and restarts — clear it
by deleting the file.

A changed `memory_write` posts **🧠 Memory updated** in its Discord conversation. To also
receive notices for saves from Admin, set `discord.change_notice_channel_id` to a Discord
channel or thread ID in Config (or Raw YAML), then reload the bot. Admin memory saves use
the same 🧠 notice; Config and Raw YAML saves post **⚙️ Config saved**. Use a private
destination the bot can write to. Notices never include file contents or config values.
Unchanged or failed saves do not post. Reload alone and edits made outside these save
paths do not post.

## Sessions on disk

With `sessions.enabled: true` each channel's history is written to `state/<channel>.json` after
every reply and restored when the bot restarts (or when a new session starts after a gap).
`/reset` deletes the file too. History is still capped in memory by `agent.max_history`.

## History & search

On top of the working session, every message (user, assistant, tool calls and
outputs) is appended to a permanent SQLite log (`history.db`, SQLite + FTS5 —
stdlib only). It survives `/reset` and restarts, and is never trimmed.

- `/search <text> (admin)` runs a full-text query across **all** channels and
  returns snippets with channel, role and timestamp.
- Query tokens are quoted before hitting FTS5, so user input can't inject
  operators; legacy `state/<channel>.json` sessions are imported once on first
  start (tracked in `history_meta`, never double-imported).
- Set `history.enabled: false` to turn it off entirely.

## Context compaction

Long conversations are kept inside the model's context window by folding the
middle into a summary. When the prompt (real token count from the previous
call, or a chars/4 estimate for the first turn) reaches
`compression.threshold × compression.context_length`, the agent:

1. keeps the system prompt, the opening exchange and a verbatim tail of at
   least `compression.protect_last_n` messages — a tool-call group is never
   split, and at least one real user message always survives;
2. sends the folded middle to the model once with a summarization instruction
   (its usage counts towards `/stats`);
3. replaces the middle with a single `[CONTEXT SUMMARY …]` message. On the
   next compaction the summary is *updated in place*, so there is always
   exactly one.

The permanent history log is written **before** compaction, so nothing is ever
lost — `/search` still finds messages the model no longer sees. `/compact`
(admin) runs the same fold on demand. Tune it to your endpoint:

```yaml
compression:
  enabled: true
  threshold: 0.5          # start folding at 50% of the window
  context_length: 128000  # set to your model's real context window
  protect_last_n: 20      # recent messages kept verbatim
```

## Catch-up digest

Discord's gateway does not replay events after a disconnect, so on the first
READY after startup the bot walks its channels and reads what it missed via
the REST history API. Scope:

- guild **text channels** — only messages that @mention the bot;
- **threads** the bot has ever replied in (active or archived) — every user message;
- **DM channels** the bot has ever replied in — every user message.

All missed messages are folded into the channel session as a single prompt and
answered with **one reply per channel** — a digest, not a replay. Each missed
message is also archived to the history log with its original timestamp, so
`/search` finds it. A per-channel progress marker (`catchup_progress` in
`history.db`) means messages are processed exactly once; the marker is seeded
on the first run, so history from *before* catch-up was enabled is never
replayed. Messages that arrive while the bot is online are answered by the
normal pipeline and skipped by the digest.

Requires the history log (progress lives there). Tune it:

```yaml
catchup:
  enabled: true
  max_per_channel: 50  # oldest first; the rest wait for the next catch-up
```

## Reminders & schedules

The model can schedule things through chat: "remind me in 20 minutes", "ping me
tomorrow 9am", "every weekday at 8 brief me on the repo". Three tools are exposed —
`remind`, `remind_list`, `remind_cancel` — and a bundled skill (`skills/reminders/`)
teaches the model how to turn conversational time into precise ISO datetimes.

One store (`state/reminders.db`) holds every scheduled item. Two independent axes:

| axis | values | meaning |
| --- | --- | --- |
| `kind` | `once` / `daily` / `weekly` / `interval` | when it runs |
| `action` | `say` / `agent` | what happens when it runs |

- `once` needs a `due` timestamp. `daily`/`weekly` take `rule.at` (`HH:MM` in the
  configured tz); `weekly` also takes `rule.days` (`0`=Mon … `6`=Sun);
  `interval` takes `rule.every_min`.
- `action="say"` posts text to the channel, rendered with `fire_template`
  (`{mention}` = `<@user>` of whoever asked, or empty). `action="agent"` instead
  runs **one full agent turn** with the stored text as the prompt and posts the
  answer — "every Monday 9am summarize my open issues" is a scheduled agent job,
  not a canned message.
- Items are stored in SQLite and **survive restarts**. A one-shot that came due
  while the bot was offline fires right after boot with a `(late)` prefix;
  recurring items never replay a backlog — the next occurrence is always
  computed strictly in the future.
- A cap (`max_pending`) bounds the store; when it is full `remind` fails and
  the model is told to cancel one first.
- Every item is visible and cancellable in the dashboard (see **Schedules** below).

```yaml
reminders:
  enabled: true
  tz: Asia/Bangkok   # bare datetimes the model passes get this timezone
  max_pending: 20
  poll_s: 20         # scheduler granularity (seconds)
```

## Plugins

Plugins are Python packages under `plugins/<name>/` that run **in-process** and add
new tools to the agent. Unlike skills (instructions) or MCP servers (external
processes), a plugin can register OpenAI tool schemas, run background tasks and
observe messages — through a capability-scoped `PluginContext` (a log channel, a
data dir jailed to `plugins/<name>/`, and its own `plugins.config.<name>` dict;
no gateway, no discord, no config tokens).

The agent can **write plugins itself**: ask it for a capability and it uses
`plugin_create` (syntax checks and revision submission), `plugin_read`,
`plugin_list`, `plugin_reload`, and `plugin_delete` (admin only).
`plugins/hello/` is a bundled template the agent starts from. Custom plugins
under `plugins/` are local deployment files, not tracked in Git. For Docker,
install them in the persisted `/data/plugins/` directory rather than baking them
into the image.

```python
# plugins/<name>/main.py — must define class Plugin
from bot.plugin_api import Plugin as BasePlugin, PluginTool

class Plugin(BasePlugin):
    def tools(self):
        return [PluginTool(name="my_tool", description="...",
                           parameters={"type": "object", "properties": {}},
                           handler=self._run)]   # handler(args, session) -> str
    def setup(self): ...      # once after load; raising fails the load
    def self_test(self): ...  # load-time smoke check; raising rejects a rewrite
    def teardown(self): ...   # on unload/reload/shutdown — stop what you started
    def tasks(self): ...      # async loops ([self._watch] or [self._watch()]), started after READY
    def on_message(self, author, text): ...  # observer for messages the bot answers
```

- `plugin.yaml` (`api_version: 1`, `entry: main.py`) is auto-created on create;
  a version mismatch refuses the load with a clear message instead of crashing.
- Failure isolation: a plugin that fails to load is disabled with its traceback
  in `plugin_list` — the bot boots normally without it. `unload`/`reload` run
  `teardown()` and cancel background tasks before the fresh load.
- Bot-created and bot-edited plugins always wait for admin approval. Revisions
  are stored separately in `plugins/.revisions/` and survive restarts. Pending
  code is not imported or loaded by reload; the previous active version keeps serving.
- Find the revision using `/plugins action:list`. Review its file list with
  `/plugins action:inspect name:<plugin> revision:<id>` and inspect individual
  files using `path:<file>`. Activate with
  `/plugins action:approve name:<plugin> revision:<id>`. Only configured bot
  admins can inspect or approve through Discord. The command requires the exact
  pending ID; a newer submission makes an older approval request stale.
- If asked, the agent can tag visible bot admins in the originating guild channel
  or thread, on submission or later with `plugin_request_approval`. It does not
  forward approval requests from DMs to another room.
- On approval, the loader imports and checks the submitted revision before
  switching tools and tasks. Import, setup, or self-test failure leaves the prior
  revision active and the proposed revision pending. Plugin data stays under
  `ctx.dir`; revision assets are under `ctx.source_dir`.
- Existing packages installed directly under `plugins/<name>/` are treated as
  trusted operator-installed code. Review those directories before upgrading:
  older releases did not persist whether a package was waiting for approval.
  The legacy `plugins.auto_approve` setting is ignored. This is an approval
  gate, not a sandbox: approved code runs with the bot's privileges.

```yaml
plugins:
  enabled: true
  disabled: []             # plugin names to skip at load
  config:                  # per-plugin settings -> ctx.config
    my_plugin:
      city: Bangkok
```

## Knowledge base

A shared reference library stored in `state/knowledge.db` (SQLite + **FTS5 with the trigram
tokenizer**, so Thai text without spaces and English both match by substring — no extra
dependency, no tokenizer to install). The agent searches it before answering questions about
this server, projects or procedures, and can add docs itself when someone shares reference
material.

```yaml
knowledge:
  enabled: true
  db: state/knowledge.db
  import_dirs: ["knowledge"]   # drop *.md / *.txt here; imported on boot and /reload
  max_doc_chars: 200000
  max_upload_mb: 8             # per-file cap for dashboard uploads
  search_limit: 5
```

Tools: `kb_search(query, limit?)`, `kb_get(id)`, `kb_add(title, content, tags?, source?)`,
`kb_list(limit?)`, `kb_delete(id)` (admin-only). Passing the same `source` to `kb_add`
updates that doc instead of creating a duplicate — handy after a correction.

Files under `knowledge/` are upserted by path on boot and on `/reload`: unchanged files are
skipped, edited files are re-indexed, and the file's first `# heading` becomes the title.

The dashboard's **Knowledge** tab manages the library end to end: drop `*.md` / `*.txt`
files (or pick them) and press **Upload** — each file is written into `knowledge/` and
indexed immediately; the same name overwrites, so re-uploading a fixed doc updates it in
place. Below it, **Browse** lists the newest docs or searches the index, and every row has
a **Delete** button (the open doc has one too) — deleting a doc that came from `knowledge/`
removes the file as well, so it does not reappear on the next reload. Endpoints behind the
buttons:
`GET /api/kb/list`, `POST /api/kb/upload` (multipart field `file`), `GET /api/kb/doc`,
`POST /api/kb/delete`; `/api/status` reports the doc count. Uploads are capped per file by
`knowledge.max_upload_mb` and by `max_doc_chars` on ingest — docs the agent saves at runtime
live only in the DB, so back up `state/knowledge.db` to keep them.

## Agent dashboard

A second web surface, separate from the config editor: `/dash` is a cyber-styled wall of
widgets that **the agent itself maintains** from chat. Nothing is hand-coded per card — the
model renders data you ask for ("graph tool calls for the week", "watch my disk", "put a
briefing card up") by calling tools, and every open browser updates instantly over a
WebSocket.

```yaml
dashboard:
  enabled: true
  db: state/dashboard.db
  max_widgets: 40
  notify_keep: 100        # notifications kept for the alerts panel
  live_refresh_s: 15      # live feeds recompute + push every N seconds (also the page poll)
  agent_edit: true        # dash_* tools; false = read-only dashboard
```

Widgets are **structured data, not HTML** — the model picks a type and a payload, the page
renders it, so an injected string can only ever become text:

| type | payload |
| --- | --- |
| `metric` | `{value, unit?, delta?, trend?}` — one big number |
| `stats` | `{items: [{label, value, hint?}]}` — 2×N label/value grid |
| `bars` | `{items: [{label, value}], max?}` |
| `line` | `{series: [numbers], labels?}` — sparkline with area fill |
| `table` | `{columns: [...], rows: [[...]]}` |
| `list` | `{items: [{title, meta?, badge?}]}` — checklist / feed |
| `progress` | `{items: [{label, value, max}]}` |
| `markdown` | `{text}` — headings, bullets, inline code |
| `gauge` | `{value, max, unit?, label?}` — SVG ring, 3/4 arc |
| `heatmap` | `{values: [numbers], cols?, labels?}` — level-coloured grid |
| `timeline` | `{items: [{time, title, note?}]}` — event rail |
| `code` | `{text, lang?}` — wrapped monospace block |

Tools: `dash_put(key, type, title?, payload?, subtitle?, w?, accent?, live?, place?)` (upsert —
the same key refreshes a card in place), `dash_widgets()`, `dash_get(key)`, `dash_place(key,
placed)`, `dash_preview(key)`, `dash_delete(key)`, `dash_notify(title, body?, level?)`. Each
accepts `w` (1-12 grid columns) and `accent` (`cyan`/`magenta`/`lime`/`amber`/`violet`). Invalid
types and payloads come back as an error string naming the valid options, so the model can fix
itself in the same turn.

### Schedules

The dashboard has a first-class view of `state/reminders.db` — the same rows the
`remind` tool writes — so nothing on a timer is invisible or unstoppable from the
UI. The `⏱ schedules` button lists every item with its rule, action, channel,
`next` (relative, e.g. `in 3h`), how many times it fired, and **pause / resume**
plus **cancel** buttons. `+ new` opens a form (what · say-or-agent · once / daily /
weekly / every N min · channel id) that POSTs to the same API the tools use, so a
schedule added from the browser and one added from chat are the same object.

| endpoint | body |
| --- | --- |
| `GET /api/dash/schedules` | — |
| `POST /api/dash/schedule/add` | `{text, channel_id, kind, due?, rule?, action?}` |
| `POST /api/dash/schedule/toggle` | `{id, enabled}` |
| `POST /api/dash/schedule/cancel` | `{id}` |

`/api/dash/state` carries `schedules` and `schedules_max` (0 when reminders are
disabled, and `add` answers 400 with "reminders are disabled"). Every mutation is
broadcast over the WebSocket as a `schedules` event, so multiple open dashboards
stay in sync without polling. Fields: `id`, `channel_id`, `text`, `due` (unix),
`kind`, `rule`, `action`, `enabled`, `fires`, `last_fired`.

### Widget library

Building a widget no longer paints it on the grid: `dash_put` returns it with `placed=false`
(it lives in the **widget library**), and the user decides what the dashboard shows. The library
button in the header lists every widget with its key, a width slider (1-12) and **show / hide**;
the grid only renders widgets with `placed=1`. `place=true` on `dash_put` skips the wait, and
`dash_place(key, placed)` moves an existing card on or off the grid without touching its
definition. Widgets created before the library existed keep `placed=1`, so an upgrade does not
empty anyone's dashboard.

Every card carries the key the user can quote back ("fix the `cpu-load` widget"), and
`dash_get(key)` returns the full definition — type, title, payload, width, accent, feed — so an
edit starts from what is actually stored instead of a guess. `dash_preview(key)` returns
`/dash?preview=<key>`: the card alone, full width, still updating over the WebSocket, for
eyeballing before it goes on the wall.

A widget payload is static unless the card names a **live feed** — `dash_put(..., live="resources")`
leaves `payload` out entirely:

| feed | type | what it shows |
| --- | --- | --- |
| `uptime` | `metric` | how long the gateway has been running |
| `tokens` | `stats` | in/out tokens, LLM calls, messages |
| `resources` | `progress` | disk, process RAM share, load average |
| `activity` | `bars` | user messages per day, last 7 days |

The bot recomputes those every `live_refresh_s` and broadcasts only the cards whose numbers
actually moved, so they animate without anyone calling `dash_put` again (the page flashes the
card and marks it with a live dot). The browser also keeps a slow HTTP poll as a safety net for
half-dead WebSockets. Feeds are computed in-process from `bot/livedata.py`
(`feeds(started_at, stats, history_db, root)`) — add your own by registering a builder with
`dashboard.set_live_sources({...})`.

`dash_notify` pushes a toast **and** keeps a notification in the alerts panel (`notify_keep`
ring buffer), so "tell me when it finishes" works without leaving a browser open on the tab.
Opening the panel acknowledges them server-side (`read_at`), so the unread badge stays gone
across polls and reloads instead of being resurrected by the next `/api/dash/state`; entries
stay readable (dimmed, "seen") until **clear** deletes them. The panel closes on `Esc`, on
the bell again, or on any click outside it.

The page itself is static markup plus a stylesheet and a script: `web/dash.html`,
`web/dash.js` and the compiled `web/dash.css`, served by the bot at `GET /dash`,
`GET /dash/app.js` and `GET /dash/app.css`. Asset URLs carry the file's mtime as `?v=`,
so a rebuild is picked up on the next load; `/dash` itself is `no-store`.

### Frontend

Styling is **Tailwind CSS v4** (`web/src.css`), but only at build time — the compiled
`web/dash.css` is committed, so running the bot never needs node or npm. After editing
`src.css`, `dash.html` or `dash.js`:

```
cd web && npm install && npm run build     # tailwindcss -i src.css -o dash.css --minify
```

`src.css` starts with `@source "./dash.html"` / `@source "./dash.js"` so the class scanner
sees the markup and the strings inside the script; classes assembled at runtime
(`` `lg:col-span-${w}` ``) get purged, which is why widget widths come from the literal
`WSPAN` map in `dash.js`. The neon chrome Tailwind can't express compactly (scanlines,
glitch title, corner brackets, accent via `currentColor`) lives in `@layer components`.

Endpoints (all under the same `webui.token` auth as the admin page, WebSocket via
`?token=`): `GET /dash`, `GET /dash/app.css`, `GET /dash/app.js`, `GET /api/dash/state`, `GET /api/dash/ws`,
`POST /api/dash/widget`, `POST /api/dash/place`, `POST /api/dash/size`,
`POST /api/dash/delete`, `POST /api/dash/clear`, `POST /api/dash/notify`,
`POST /api/dash/notes/read`, `POST /api/dash/notes/clear`,
`GET /api/dash/schedules`, `POST /api/dash/schedule/add|toggle|cancel`. The store is `state/dashboard.db` (SQLite, WAL-free, single
connection in-process) — back it up with the rest of `state/`.

## Images

Image attachments (png/jpg/gif/webp) are downloaded and sent to the model as base64 image parts,
so vision-capable models can see them. Oversized images (> `discord.max_image_mb`) and images
beyond `discord.max_images` per message degrade to `[attachment: name]` notes. When someone uses
Discord's reply feature, the referenced message is prefixed as `[replying to <author>: <text>]`
so the agent knows what is being responded to.

MCP tools can return images too (e.g. the agent-browser `screenshot` tool): the bridge saves each
image block into `workspace/mcp_images/` and the agent loop re-injects the files as base64 parts on
the next turn (up to 3 per tool result, 8 MB each), so the model actually sees what it captured.
The `send_file` tool (config `tools.send_file`, on by default) posts any workspace file back to the
channel as a Discord attachment — screenshots, generated documents, anything.

## Web UI

Optional local config editor (`webui.enabled: true` in config.yaml, default off):

- Served by the bot process itself (aiohttp, no new dependency) on `webui.host:port` (default `http://127.0.0.1:8321`).
- **React Admin** (`/admin/`) contains Overview, Skills, Knowledge, Identity & Memory,
  Config, and Raw YAML. `/` opens React Admin when the build is present and serves the
  original UI without a build. Existing tab links keep their hash. `/dash` is unchanged.
  Build with `npm --prefix admin ci && npm --prefix admin run build` (Node 22.12+
  recommended). aiohttp serves `admin/dist/`; Node is not needed at runtime. On a running
  installation, stage the build separately and publish it with the matching backend restart.
- **Overview** shows live runtime and usage totals, loaded skills, and knowledge counts.
  Refresh reads the running bot without reloading it.
- **Config** tab edits scalar keys (LLM, tools toggles, memory/sessions/stats, limits) with
  comments and ordering in config.yaml preserved.
- **Raw** tab edits the whole YAML file; both paths validate the YAML (and load it into
  the config dataclasses) before writing anything.
- **Skills** lists and searches installed skills, creates or edits `SKILL.md`, and
  enables or disables skills without deleting their files or attachments. Changes
  refresh the running bot’s skill catalog for its next prompt. This tab requires
  `webui.token`; use the WebUI token prompt to authenticate.
- **Identity & Memory** edits the configured `SYSTEM.md`, `SOUL.md` and memory file
  in place. Saved changes apply on the next bot turn (memory must be enabled).
  If the file changed since opening it, the editor preserves the draft and rejects the save.
- **Knowledge** lets you create, upload, search, edit and delete documents. Type a
  category to create it, or pick a suggested one. Each document has one category;
  use tags for additional labels. Filter by category to browse. Imported documents
  keep their source files; deleting one also removes its file from the import directory.
- **Reload bot** button applies config/skills/MCP changes without a restart
  (some keys — e.g. `webui.*`, `discord.token_env` — still need a restart).
- Set `webui.token` to require an `X-Auth` token on every API call (the page prompts
  for it in the browser). Keep `host` on `127.0.0.1` unless you set a token.

## Concurrent conversations

DMs, threads, and channels have separate conversation histories. Each runs one
turn at a time; other conversations can proceed in parallel. The bot runs up to
`agent.max_concurrent_turns` turns across all conversations (default: 8); excess
turns wait. Restart to apply a limit change. This is a configured limit, not a
throughput benchmark. Tool progress and secret prompts are scoped to each turn.
Workspace files, persistent memory, and stateful tools such as the browser remain
shared, and MCP calls to the same server are serialized.

## Slash commands

Which commands need an admin is configurable via `discord.admin_commands` (default
`[stats, search, compact, plugins, reload]`); anything in that list requires the caller's
id in `discord.admin_users`, everything else is open to whoever may talk to the bot.
The Discord command descriptions pick up the `(admin)` marker when the list changes
(the list itself applies live on `/reload`, descriptions refresh on restart), and the
**Config → Discord** card renders the list as checkboxes.

- `/skills` — list installed skills
- `/tools` — list available tools (🔒 = admin-only)
- `/stats` — usage since startup: messages, replies, tokens, tool calls
- `/search <text>` — full-text search across all channels' history
- `/compact` — compress this channel's history into a summary now
- `/reset` — clear this channel's conversation memory (RAM + `state/` file)
- `/reload` — re-read config.yaml, skills and MCP servers
- `/plugins action:<list|inspect|reload|approve> [name] [revision] [path]` — manage plugins

## Endpoint quirks: tool calls in the text

Some models (DeepSeek family especially, usually behind an OpenAI-compatible proxy that
does not re-encode their tool template) occasionally put the call in the message *content*
instead of `tool_calls`:

```
<｜｜DSML｜｜ tool_calls>
<｜｜DSML｜｜ invoke name="redmine_status">
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>
```

The loop no longer treats that as a final answer. `bot/tooltext.py` extracts the invoke
blocks (names are checked against the registry, so an invented tool is never executed),
executes them as real tool calls and keeps the surrounding prose; if the markup names no
known tool the turn gets one system nudge and then falls through to a plain reply. Markup
is stripped from every message that leaves the agent, so a raw tag can never reach Discord.
Qwen-style `<tool_call>{"name": …}</tool_call>` blocks are recovered the same way.

## Security notes

- Set `discord.allow_users` to lock the bot to specific people; `allow_guilds` limits servers.
- `run_shell` is disabled by default; when enabled it is admin-only and jailed to `workspace/`.
- MCP servers can execute arbitrary code — only add servers you trust.
- Plugins are arbitrary Python in your own process — only approve plugins you
  trust (bot-authored revisions require explicit admin approval).
- File tools are path-jailed to `workspace/` and cannot escape it.

## Tests

```bash
uv run pytest -q
```

Covers: skills parsing/hot-reload, identity (SYSTEM.md/SOUL.md injection + live re-sync),
memory (tools round-trip, prompt injection, truncation, disable),
sessions (disk round-trip, restore, reset, disable),
vision payloads (base64 parts, size/count caps, non-image notes),
reply-to context prefixes, stats counters,
agent loop (tool calls, history trim, iteration cap, text-emitted tool calls
recovered and unknown-tool markup never leaked),
tool dispatch (file jail, admin gate), sqlite stats/reminders stores with legacy
json migration, schedule recurrence (daily/weekly/interval in a fixed timezone,
reschedule-after-fire, no backlog replay, agent-action dispatch, pause/resume),
dashboard (widget validation, new widget types, schedule API + WS fan-out),
plugin lifecycle (load/reload/teardown, approval gate, caps,
failure isolation, draft-then-swap: a broken rewrite never replaces a working
version and its files are rolled back), and a real MCP stdio round-trip
(spawn → list → call → reload → call).
