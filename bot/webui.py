"""Admin dashboard for discord-agent-bot — edit config.yaml (form + raw), view status.

Runs on aiohttp (already a discord.py dependency) inside the bot's event loop.
Serves the React Admin bundle at `/admin/` and redirects `/` there when built.
Without the bundle, `/` serves the inline offline fallback.
Enable via `webui.enabled: true` in
config.yaml. If `webui.token` is set, every /api call must send it as the
`X-Auth` header (the page asks for it in-browser).
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Literal

import yaml
from aiohttp import web

from .config import SLASH_COMMANDS, load_config
from .dashboard import register_routes
from .skill_admin import Conflict, SkillAdmin
from .text_files import replace_text

log = logging.getLogger("webui")
ADMIN_DIST = Path(__file__).resolve().parent.parent / "admin" / "dist"
ADMIN_ASSET = re.compile(r"[A-Za-z0-9_-]+\.(?:js|css)")

# Sections/keys the form tab shows: (section, key, kind, label)
FORM_FIELDS: list[tuple[str, str, str, str]] = [
    ("discord", "require_mention", "bool", "Require @mention in guild channels"),
    ("discord", "auto_thread", "bool", "Auto-create thread on mention"),
    ("discord", "transparent", "bool", "Transparent response (live tool progress)"),
    ("discord", "reactions", "bool", "Reactions: 👀 working -> ✅ done / ⚠️ error"),
    ("discord", "react_working", "str", "Reaction while working"),
    ("discord", "react_done", "str", "Reaction when done"),
    ("discord", "react_error", "str", "Reaction on error"),
    ("discord", "message_content_intent", "bool", "Message content intent"),
    ("discord", "max_image_mb", "int", "Max image size (MB)"),
    ("discord", "max_images", "int", "Max images per message"),
    ("discord", "change_notice_channel_id", "str", "Admin save notifications (Discord channel or thread ID)"),
    ("discord", "admin_commands", "list", "Admin-only slash commands"),
    ("llm", "base_url", "str", "LLM base URL"),
    ("llm", "model", "str", "Model"),
    ("llm", "temperature", "float?", "Temperature (empty = null)"),
    ("llm", "max_tokens", "int?", "Max tokens (empty = null)"),
    ("agent", "max_history", "int", "Max history messages"),
    ("agent", "max_tool_iterations", "int", "Max tool iterations"),
    ("agent", "max_concurrent_turns", "int", "Max concurrent turns (restart required)"),
    ("agent", "tool_timeout_s", "float", "Tool timeout (s)"),
    ("agent", "max_tool_output_chars", "int", "Max tool output chars"),
    ("tools", "web_fetch", "bool", "Tool: web_fetch"),
    ("tools", "web_search", "bool", "Tool: web_search"),
    ("tools", "files", "bool", "Tool: files"),
    ("tools", "shell", "bool", "Tool: run_shell (admin)"),
    ("tools", "send_file", "bool", "Tool: send_file (attachments)"),
    ("tools", "ask_secret", "bool", "Tool: ask_secret (private secret popup)"),
    ("tools", "ask_secret_timeout", "int", "Secret popup timeout (seconds)"),
    ("tools", "ask_user", "bool", "Tool: ask_user (buttons/modal question mid-task)"),
    ("tools", "ask_user_timeout", "int", "ask_user timeout (seconds)"),
    ("tools", "approve_timeout", "int", "Tool approval timeout (seconds; list in tools.approve_tools via raw YAML)"),
    ("tools", "secret_ttl", "int", "Secret validity after submit (seconds, restart)"),
    ("identity", "system_file", "str", "SYSTEM.md path"),
    ("identity", "soul_file", "str", "SOUL.md path"),
    ("memory", "enabled", "bool", "Long-term memory"),
    ("memory", "file", "str", "Memory file (in workspace)"),
    ("memory", "max_prompt_chars", "int", "Memory prompt chars"),
    ("sessions", "enabled", "bool", "Session persistence"),
    ("sessions", "dir", "str", "Sessions dir"),
    ("stats", "enabled", "bool", "Usage stats"),
    ("stats", "db", "str", "Stats db (SQLite)"),
    ("history", "enabled", "bool", "History log (/search)"),
    ("history", "db", "str", "History SQLite path"),
    ("compression", "enabled", "bool", "Auto-compaction"),
    ("compression", "threshold", "float", "Compaction threshold (of context)"),
    ("compression", "context_length", "int", "Context window (tokens)"),
    ("compression", "protect_last_n", "int", "Messages kept verbatim"),
    ("compression", "max_summary_input_chars", "int", "Summarizer input cap (chars)"),
    ("catchup", "enabled", "bool", "Catch-up digest (needs history + restart)"),
    ("catchup", "max_per_channel", "int", "Catch-up max missed msgs/channel"),
    ("reminders", "enabled", "bool", "Reminders (needs restart)"),
    ("reminders", "tz", "str", "Reminder timezone (bare times)"),
    ("reminders", "max_pending", "int", "Max pending reminders"),
    ("plugins", "enabled", "bool", "Plugins (restart to apply)"),
    ("plugins", "auto_approve", "bool", "Auto-approve agent-created plugins"),
    ("knowledge", "enabled", "bool", "Knowledge base (restart to apply)"),
    ("knowledge", "db", "str", "SQLite file (restart to apply)"),
    ("knowledge", "search_limit", "int", "Default results per kb_search"),
    ("knowledge", "max_doc_chars", "int", "Max chars stored per doc"),
    ("knowledge", "max_upload_mb", "int", "Upload size cap (MB)"),
    ("webui", "enabled", "bool", "Web UI (restart to apply)"),
    ("webui", "host", "str", "Web UI host (restart to apply)"),
    ("webui", "port", "int", "Web UI port (restart to apply)"),
    ("webui", "token", "str", "Web UI token (restart to apply)"),
]

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Yume Admin</title>
<style>
* { box-sizing: border-box; }
:root {
  --bg:#fff; --panel:#f7f7f6; --panel2:#eef0ef; --border:#dedfdf;
  --text:#232527; --muted:#555b60; --accent:#39636e; --radius:6px;
}
body { margin:0; font:14px/1.5 "Segoe UI",system-ui,-apple-system,sans-serif;
  background:var(--bg); color:var(--text); display:flex; min-height:100vh; }
aside { width:192px; flex:0 0 192px; background:var(--panel); border-right:1px solid var(--border);
  padding:22px 14px; position:sticky; top:0; height:100vh; display:flex; flex-direction:column; gap:3px; }
.brand { font-size:16px; font-weight:700; padding:0 10px 20px; white-space:nowrap; }
aside a { display:block; padding:7px 10px; border-radius:4px; color:var(--muted);
  text-decoration:none; white-space:nowrap; }
aside a:hover, aside a.active { background:var(--panel2); color:var(--text); }
aside a.active { font-weight:650; }
main { flex:1; min-width:0; padding:26px 36px 40px; max-width:1120px; }
header { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:16px; }
header h1 { font-size:24px; margin:0; letter-spacing:-.025em; }
.spacer { flex:1; }
.sub { color:var(--muted); margin:0 0 18px; }
.btn { border:0; border-radius:5px; padding:7px 12px; font-weight:600; font-size:13px;
  cursor:pointer; color:#fff; background:#272c2d; }
.btn:hover { filter:brightness(.94); }
.btn:not(.ghost):hover { filter:brightness(1.2); }
.btn:disabled { cursor:default; opacity:.65; }
:where(a, button):focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.btn.ghost { background:var(--panel2); color:var(--text); border:1px solid var(--border); font-weight:500; }
section[data-tab] { display:none; }
section[data-tab].active { display:block; }
.cards { display:grid; grid-template-columns:repeat(auto-fill,minmax(460px,1fr)); gap:14px; }
.card { background:var(--panel); border:1px solid var(--border); border-radius:var(--radius); padding:16px 18px; }
.card-head { display:flex; gap:12px; align-items:center; margin-bottom:10px; }
.card-head .ico { width:38px; height:38px; border-radius:10px; background:var(--panel2);
  display:grid; place-items:center; font-size:18px; flex:0 0 38px; }
.card-head h3 { margin:0; font-size:15px; }
.card-head p { margin:0; color:var(--muted); font-size:12px; }
.row { display:flex; align-items:center; justify-content:space-between; gap:14px;
  padding:9px 0; border-top:1px solid var(--border); }
.row:first-child { border-top:0; }
.lbl span { display:block; font-weight:500; }
.lbl small { color:var(--muted); font-size:11px; }
input[type=text], input[type=number], textarea {
  background:var(--panel2); color:var(--text); border:1px solid var(--border); border-radius:10px;
  padding:8px 12px; font-size:13px; width:250px; max-width:52%;
}
input:focus, textarea:focus { outline:none; border-color:var(--accent);
  box-shadow:0 0 0 3px rgba(109,141,255,.18); }
.switch { position:relative; width:44px; height:24px; flex:0 0 44px; }
.switch input { position:absolute; opacity:0; inset:0; margin:0; cursor:pointer; }
.knob { position:absolute; inset:0; background:var(--panel2); border:1px solid var(--border);
  border-radius:999px; transition:.15s; }
.knob::before { content:""; position:absolute; width:18px; height:18px; border-radius:50%;
  background:var(--muted); top:2px; left:2px; transition:.15s; }
.switch input:checked + .knob { background:rgba(109,141,255,.35); border-color:var(--accent); }
.switch input:checked + .knob::before { left:22px; background:var(--accent); }
.row.col { flex-direction:column; align-items:flex-start; gap:8px; }
.chks { display:flex; flex-wrap:wrap; gap:6px; }
.chk { display:flex; align-items:center; gap:6px; padding:5px 10px; border-radius:999px;
  border:1px solid var(--border); background:var(--panel2); cursor:pointer;
  font:12px/1.2 ui-monospace,"SF Mono",Menlo,Consolas,monospace; color:var(--muted); }
.chk:hover { border-color:var(--accent); }
.chk input { margin:0; accent-color:var(--accent); cursor:pointer; }
.chk:has(input:checked) { border-color:var(--accent); color:var(--text);
  background:rgba(109,141,255,.14); }
.actions { display:flex; gap:12px; margin-top:16px; align-items:center; flex-wrap:wrap; }
.actions small { color:var(--muted); }
textarea#raw { width:100%; max-width:none; min-height:58vh;
  font:13px/1.55 ui-monospace,"SF Mono",Menlo,Consolas,monospace; resize:vertical; }
body[data-view="overview"] main { max-width:942px; }
body:not([data-view="overview"]) #overview-refresh, body:not(:is([data-view="form"], [data-view="raw"])) #reload,
body[data-view="overview"] #tabdesc, #overview-note:empty { display:none; }
.overview-group { display:grid; grid-template-columns:minmax(130px,1fr) minmax(0,2.4fr);
  gap:20px; padding:18px 0; border-top:1px solid var(--border); }
.overview-group h2 { font-size:14px; margin:6px 0 0; }
.overview-group dl { margin:0; }
.overview-details dd { margin-inline-start:0; overflow-wrap:anywhere; }
.overview-group dl div, .overview-link { display:flex; justify-content:space-between;
  gap:12px; padding:8px 0; border-bottom:1px solid var(--panel2); }
.overview-group dl div:last-child, .overview-link:last-child { border-bottom:0; }
.overview-group dt, .overview-link span:last-child { color:var(--muted); }
.overview-group dd { margin:0; text-align:right; overflow-wrap:anywhere;
  min-width:0; font-variant-numeric:tabular-nums; }
.overview-link { text-decoration:none; color:var(--text); }
.overview-link:hover { background:var(--panel); }
.overview-details { border-top:1px solid var(--border); padding-top:12px; color:var(--muted); }
.overview-details summary { cursor:pointer; }
#overview-note { color:var(--muted); margin:0 0 12px; }
@media (max-width:560px) { .overview-group { grid-template-columns:1fr; gap:5px; } }
#toast { position:fixed; right:20px; bottom:20px; background:var(--panel2);
  border:1px solid var(--border); color:var(--text); border-radius:12px; padding:12px 18px;
  opacity:0; transform:translateY(8px); transition:.2s; pointer-events:none; max-width:440px;
  box-shadow:0 8px 30px rgba(0,0,0,.45); z-index:9; }
#toast.show { opacity:1; transform:none; }
#toast.ok { border-color:rgba(52,201,138,.55); }
#toast.err { border-color:rgba(255,92,108,.55); }
@media (max-width:840px) {
  body { flex-direction:column; }
  aside { position:static; width:auto; height:auto; flex:none; flex-direction:row;
    align-items:center; overflow-x:auto; padding:10px 14px; }
  .brand { padding:0 10px 0 0; }
  main { padding:16px; } .cards { grid-template-columns:minmax(0,1fr); }
  .kb-bar { flex-wrap:wrap; }
}
.kb-bar { display:flex; gap:10px; }
.kb-bar input { width:100%; max-width:none; }
.kb-res { margin-top:12px; }
.kb-hit { padding:10px 12px; border-radius:10px; background:var(--panel2); margin-top:8px; cursor:pointer; }
.kb-hit:hover { box-shadow:inset 0 0 0 1px rgba(109,141,255,.45); }
.kb-hit b { display:block; }
.kb-hit small { color:var(--muted); font-size:11px; word-break:break-all; }
.kb-hit div { color:var(--muted); font-size:12px; margin-top:4px; }
.kb-row { display:flex; gap:10px; align-items:flex-start; }
.kb-row .kb-hit { flex:1; }
.kb-x { flex:0 0 auto; align-self:center; padding:6px 12px; border-radius:8px; background:transparent;
  box-shadow:inset 0 0 0 1px var(--border); color:var(--muted); font:inherit; font-size:12px; cursor:pointer; }
.kb-x:hover { color:#ff8f8f; box-shadow:inset 0 0 0 1px rgba(255,143,143,.55); }
.kb-drop { border:1px dashed var(--border); border-radius:12px; padding:20px; text-align:center;
  color:var(--muted); cursor:pointer; transition:box-shadow .15s, color .15s; }
.kb-drop:hover, .kb-drop.over { color:var(--text); box-shadow:inset 0 0 0 1px rgba(109,141,255,.55); }
.kb-drop b { color:var(--text); }
.kb-body { white-space:pre-wrap; word-break:break-word; background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:10px; padding:14px; margin:0; font-size:12.5px;
  max-height:60vh; overflow:auto; }
.md-editor { display:block; width:100%; max-width:none; min-height:42vh; resize:vertical; font-family:monospace; }
.doc-fields { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr)); gap:12px; margin-bottom:12px; }
.doc-fields input { display:block; width:100%; max-width:none; }
#kb-category-filter { background:var(--panel2); color:var(--text); border:1px solid var(--border); padding:8px; border-radius:8px; max-width:100%; }
button.kb-hit { width:100%; border:0; text-align:left; color:var(--text); }
</style>
</head>
<body data-view="overview">
<aside aria-label="Admin navigation">
  <div class="brand">Yume</div>
  <a href="#overview" data-tab="overview" class="active" aria-current="page">Overview</a>
  <a href="#skills" data-tab="skills">Skills</a>
  <a href="#kb" data-tab="kb">Knowledge</a>
  <a href="#editors" data-tab="editors">Identity &amp; Memory</a>
  <a href="#form" data-tab="form">Config</a>
  <a href="#raw" data-tab="raw">Raw YAML</a>
  <a href="/dash">Agent dashboard</a>
  __REACT_ADMIN_LINK__
</aside>
<main>
  <header>
    <h1 id="tabtitle">Overview</h1>
    <span class="spacer"></span>
    <button id="overview-refresh" class="btn ghost">Refresh</button>
    <button id="reload" class="btn ghost">Reload bot</button>
  </header>
  <p class="sub" id="tabdesc"></p>

  <section data-tab="overview" class="active">
    <p id="overview-note" role="status">Loading status&hellip;</p>
    <div class="overview-group"><h2>Runtime</h2><dl>
      <div><dt>Model</dt><dd data-metric="model">&mdash;</dd></div>
      <div><dt>Uptime</dt><dd data-metric="uptime">&mdash;</dd></div>
      <div><dt>Tools</dt><dd data-metric="tools">&mdash;</dd></div>
      <div><dt>MCP servers</dt><dd data-metric="mcp servers">&mdash;</dd></div>
    </dl></div>
    <div class="overview-group"><h2>Usage totals</h2><dl>
      <div><dt>Messages</dt><dd data-metric="messages">&mdash;</dd></div>
      <div><dt>LLM calls</dt><dd data-metric="llm calls">&mdash;</dd></div>
      <div><dt>Input tokens</dt><dd data-metric="tokens in">&mdash;</dd></div>
      <div><dt>Output tokens</dt><dd data-metric="tokens out">&mdash;</dd></div>
    </dl></div>
    <div class="overview-group"><h2>Manage</h2><div>
      <a class="overview-link" href="#skills"><span>Skills</span><span id="overview-skills">&rsaquo;</span></a>
      <a class="overview-link" href="#kb"><span>Knowledge</span><span id="overview-kb">&rsaquo;</span></a>
      <a class="overview-link" href="#editors"><span>Identity &amp; Memory</span><span aria-hidden="true">&rsaquo;</span></a>
    </div></div>
    <details class="overview-details"><summary>System details</summary><dl>
      <div><dt>LLM endpoint</dt><dd data-metric="llm">&mdash;</dd></div>
      <div><dt>Web UI</dt><dd data-metric="webui">&mdash;</dd></div>
      <div><dt>Replies</dt><dd data-metric="replies">&mdash;</dd></div>
      <div><dt>Compactions</dt><dd data-metric="compactions">&mdash;</dd></div>
      <div><dt>Compaction</dt><dd data-metric="compaction">&mdash;</dd></div>
      <div><dt>History messages</dt><dd data-metric="history messages">&mdash;</dd></div>
    </dl></details>
  </section>

  <section data-tab="form">
    <p class="sub">Config file: <code id="cfgpath">&mdash;</code></p>
    <div class="cards" id="frm"></div>
    <div class="actions">
      <button id="save-form" class="btn">&#128190; Save form</button>
      <small>Saves only the fields shown; comments and unknown keys are preserved.</small>
    </div>
  </section>

  <section data-tab="raw">
    <textarea id="raw" spellcheck="false"></textarea>
    <div class="actions">
      <button id="save-raw" class="btn">&#128190; Save raw</button>
      <small>Raw saves replace the whole file &mdash; YAML is validated before writing.</small>
    </div>
  </section>

  <section data-tab="editors">
    <div class="card">
      <div class="kb-bar">
        <button class="btn ghost" data-editor="system">System</button>
        <button class="btn ghost" data-editor="soul">Soul</button>
        <button class="btn ghost" data-editor="memory">Memory</button>
      </div>
      <h3 id="editor-name">Identity &amp; Memory</h3>
      <p id="editor-help"></p>
      <textarea id="editor-content" class="md-editor" aria-labelledby="editor-name" spellcheck="false" disabled></textarea>
      <div class="actions">
        <button class="btn" id="editor-save" disabled>Save</button>
        <button class="btn ghost" id="editor-refresh">Reload file</button>
      </div>
    </div>
  </section>
  <section data-tab="skills">
    <div class="card">
      <h3>Installed skills</h3>
      <p>Create and edit <code>SKILL.md</code> files. Disabling keeps the file and its attachments.</p>
      <div class="kb-bar">
        <button type="button" class="btn" id="skill-new" disabled>+ New skill</button>
        <button type="button" class="btn ghost" id="skill-refresh">Refresh list</button>
        <label>Find a skill <input id="skill-search" type="search"></label>
      </div>
      <div id="skill-list" class="kb-res" aria-live="polite"></div>
    </div>
    <form class="card" id="skill-form" hidden>
      <h3 id="skill-title">Skill editor</h3>
      <label id="skill-folder-label">Folder name
        <input id="skill-folder" maxlength="64" placeholder="my-skill">
      </label>
      <p>Edit Markdown and YAML frontmatter. Name and description are required.</p>
      <textarea id="skill-content" class="md-editor" aria-label="SKILL.md content" spellcheck="false" required></textarea>
      <div class="actions">
        <button class="btn" type="submit">Save skill</button>
        <button class="btn ghost" type="button" id="skill-toggle">Disable</button>
        <button class="btn ghost" type="button" id="skill-close">Close</button>
      </div>
    </form>
  </section>
  <section data-tab="kb">
    <div class="card">
      <div class="card-head"><span class="ico">&#128228;</span><div>
        <h3>Upload</h3><p>Drop <code>.md</code> or <code>.txt</code> files &mdash; each one is saved into <code>knowledge/</code> and indexed immediately</p></div></div>
      <input type="file" id="kbfile" accept=".md,.txt,text/markdown,text/plain" multiple hidden>
      <div class="kb-drop" id="kbdrop">
        <b>Click to choose files</b><br><small id="kbpick">or drag them here</small>
      </div>
      <div class="kb-bar" style="margin-top:10px;">
        <button class="btn" id="kbup">Upload</button>
        <button class="btn ghost" id="kbclear">Clear</button>
      </div>
      <div id="kbupres" class="kb-res"></div>
    </div>
    <div class="card" style="margin-top:14px;">
      <div class="card-head"><span class="ico">&#128269;</span><div>
        <h3>Manage documents</h3><p>Search, create and organize the docs your agent uses.</p></div></div>
      <div class="kb-bar">
        <input type="text" id="kbq" aria-label="Search documents" placeholder="Search title, tags or content">
        <select id="kb-category-filter" aria-label="Filter by category"></select>
        <button class="btn" id="kbgo">Search</button>
        <button class="btn ghost" id="kbnew">New document</button>
      </div>
      <div id="kbres" class="kb-res"></div>
      <div class="actions">
        <button class="btn ghost" id="kb-prev" disabled>Previous</button>
        <button class="btn ghost" id="kb-next" disabled>Next</button>
        <small id="kb-count" aria-live="polite"></small>
      </div>
    </div>
    <div class="card" id="kbview-card" hidden style="margin-top:14px;">
      <h3 id="kbtitle">Document editor</h3><p id="kbmeta"></p>
      <div class="doc-fields">
        <label>Title<input type="text" id="doc-title" maxlength="200"></label>
        <label>Category<input type="text" id="doc-category" list="kb-categories" maxlength="120" placeholder="Uncategorized"></label>
        <label>Tags<input type="text" id="doc-tags" maxlength="500" placeholder="e.g. onboarding, API"></label>
      </div>
      <datalist id="kb-categories"></datalist>
      <textarea id="doc-content" class="md-editor" aria-label="Document content" spellcheck="false"></textarea>
      <div class="actions">
        <button class="btn" id="kb-save">Save document</button>
        <button class="btn ghost" id="kb-close">Close</button>
        <button class="btn ghost" id="kbdel">Delete</button>
      </div>
    </div>
  </section>
</main>
<div id="toast"></div>
<script>
const $ = q => document.querySelector(q);
let TOKEN = localStorage.getItem('webui_token') || '';
const SCHEMA = __FORM_FIELDS__;
const SLASH_COMMANDS = __SLASH_COMMANDS__;
let VALUES = {};

const SECTIONS = {
  discord:     {icon:'\\u{1F4AC}', title:'Discord',      desc:'Gateway behaviour'},
  llm:         {icon:'\\u{1F9E0}', title:'LLM',          desc:'Model endpoint'},
  agent:       {icon:'\\u{1F916}', title:'Agent',        desc:'Conversation loop limits'},
  tools:       {icon:'\\u{1F527}', title:'Tools',        desc:'Built-in tools'},
  identity:    {icon:'\\u{1F3AD}', title:'Identity',     desc:'SYSTEM.md + SOUL.md'},
  memory:      {icon:'\\u{1F4DD}', title:'Memory',       desc:'Long-term memory file'},
  sessions:    {icon:'\\u{1F4BE}', title:'Sessions',     desc:'Per-channel persistence'},
  stats:       {icon:'\\u{1F4CA}', title:'Stats',        desc:'Usage counters'},
  history:     {icon:'\\u{1F5C2}\\u{FE0F}', title:'History',  desc:'Permanent log + /search'},
  compression: {icon:'\\u{1F4E6}', title:'Compression',  desc:'Auto context compaction'},
  catchup:     {icon:'📬', title:'Catch-up',     desc:'Digest messages sent while offline'},
  reminders:   {icon:'⏰', title:'Reminders',    desc:'Chat-set scheduled nudges'},
  plugins:     {icon:'🧩', title:'Plugins',      desc:'Agent-written in-process extensions'},
  knowledge:   {icon:'📚', title:'Knowledge',    desc:'Agent-searchable reference docs'},
  webui:       {icon:'\\u{1F310}', title:'Web UI',       desc:'This dashboard (restart to apply)'},
};
const TABS = {
  form: ['Config', 'Edit config.yaml below \\u2014 save, then <b>Reload bot</b> to apply (webui settings need a restart).'],
  raw:  ['Raw YAML', 'Edit the whole file \\u2014 validated before writing.'],
  overview: ['Overview', ''],
  editors: ['Identity & Memory', 'Edit the bot’s system prompt, persona and shared memory.'],
  skills: ['Manage Skills', 'Create, edit, enable or disable bot skills.'],
  kb: ['Manage Knowledge', 'Create or upload documents, edit content, and organize by category.'],
};

let toastTimer;
function toast(text, ok) {
  const t = $('#toast');
  t.textContent = text;
  t.className = 'show ' + (ok ? 'ok' : 'err');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = ''; }, 3500);
}

async function api(path, opts = {}) {
  opts.headers = Object.assign({'Content-Type': 'application/json', 'X-Auth': TOKEN}, opts.headers || {});
  const r = await fetch(path, opts);
  if (r.status === 401 && !opts._retried) {
    TOKEN = prompt('Web UI token (webui.token in config.yaml):') || '';
    localStorage.setItem('webui_token', TOKEN);
    return api(path, {...opts, headers: {...opts.headers, 'X-Auth': TOKEN}, _retried: true});
  }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}

const esc = s => s.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function rowFor(sec, key, kind, val, label) {
  const name = sec + '.' + key;
  const lbl = `<div class="lbl"><span>${esc(label)}</span><small>${esc(name)}</small></div>`;
  if (kind === 'bool') {
    return `<div class="row">${lbl}<label class="switch"><input type="checkbox" name="${name}" ${val ? 'checked' : ''}><span class="knob"></span></label></div>`;
  }
  if (kind === 'list') {
    const cur = (Array.isArray(val) ? val : []).map(String);
    const boxes = SLASH_COMMANDS.map(c =>
      `<label class="chk"><input type="checkbox" data-list="${name}" value="${c}"` +
      `${cur.includes(c) ? ' checked' : ''}><span>/${esc(c)}</span></label>`).join('');
    return `<div class="row col">${lbl}<div class="chks">${boxes}</div></div>`;
  }
  const type = kind === 'int' || kind === 'int?' || kind === 'float' || kind === 'float?' ? 'number' : 'text';
  const step = (kind === 'float' || kind === 'float?') ? ' step="any"' : (type === 'number' ? ' step="1"' : '');
  const v = val === null || val === undefined ? '' : (type === 'text' ? esc(String(val)) : val);
  return `<div class="row">${lbl}<input type="${type}"${step} name="${name}" value="${v}"></div>`;
}

function renderForm() {
  const groups = {};
  for (const [sec, key, kind, label] of SCHEMA) (groups[sec] = groups[sec] || []).push([key, kind, label]);
  $('#frm').innerHTML = Object.entries(groups).map(([sec, fields]) => {
    const meta = SECTIONS[sec] || {icon:'\\u{2699}\\u{FE0F}', title:sec, desc:''};
    const rows = fields.map(([key, kind, label]) =>
      rowFor(sec, key, kind, (VALUES[sec] || {})[key], label)).join('');
    return `<div class="card"><div class="card-head"><span class="ico">${meta.icon}</span>` +
      `<div><h3>${esc(meta.title)}</h3><p>${esc(meta.desc)}</p></div></div>${rows}</div>`;
  }).join('');
}

function collectForm() {
  const values = {};
  for (const [sec, key, kind] of SCHEMA) {
    const name = sec + '.' + key;
    if (kind === 'list') {
      const picked = Array.from(document.querySelectorAll(`[data-list="${CSS.escape(name)}"]`))
        .filter(x => x.checked).map(x => x.value);
      (values[sec] = values[sec] || {})[key] = picked;
      continue;
    }
    const el = document.querySelector(`[name="${CSS.escape(name)}"]`);
    if (kind === 'bool') { (values[sec] = values[sec] || {})[key] = el.checked; continue; }
    if ((kind === 'int' || kind === 'float') && el.value.trim() === '') continue; // empty = leave key untouched
    let v;
    if (kind === 'int') v = parseInt(el.value, 10);
    else if (kind === 'float' || kind === 'float?') v = el.value === '' ? null : parseFloat(el.value);
    else if (kind === 'int?') v = el.value === '' ? null : parseInt(el.value, 10);
    else v = el.value;
    (values[sec] = values[sec] || {})[key] = v;
  }
  return values;
}

const navLinks = [...document.querySelectorAll('aside a[data-tab]')];
let configLoaded = false, configRequest;
function openPage(tab) {
  for (const link of navLinks) {
    const active = link.dataset.tab === tab;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  document.body.dataset.view = tab;
  document.querySelectorAll('section[data-tab]').forEach(s => s.classList.toggle('active', s.dataset.tab === tab));
  const [title, desc] = TABS[tab];
  $('#tabtitle').textContent = title;
  $('#tabdesc').innerHTML = desc;
  if (tab === 'overview') loadStatus();
  if ((tab === 'form' || tab === 'raw') && !configLoaded && !configRequest) {
    configRequest = loadConfig().then(() => { configLoaded = true; })
      .catch(e => toast('load failed: ' + e.message, false))
      .finally(() => { configRequest = null; });
  }
  if (tab === 'kb') kbList();
  if (tab === 'skills') skillList();
  if (tab === 'editors' && !editorState) editorOpen('system');
}
function openLocation() {
  const tab = location.hash.slice(1);
  openPage(Object.hasOwn(TABS, tab) ? tab : 'overview');
}
window.addEventListener('hashchange', openLocation);

let skillRows = [], skillState = null, skillBusy = false;
function skillRender() {
  const q = $('#skill-search').value.trim().toLowerCase();
  const rows = skillRows.filter(s => (s.name + ' ' + s.description).toLowerCase().includes(q));
  $('#skill-list').replaceChildren(...rows.map(s => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn ghost';
    button.textContent = s.name + (s.enabled ? ' — Enabled' : ' — Disabled');
    button.title = s.description;
    button.onclick = () => skillOpen(s.id);
    return button;
  }));
  if (!rows.length) $('#skill-list').textContent = 'No matching skills.';
}
async function skillList() {
  try {
    skillRows = (await api('/api/skills')).skills;
    $('#skill-new').disabled = false;
    skillRender();
  } catch (e) {
    $('#skill-list').textContent = e.message;
    $('#skill-new').disabled = true;
  }
}
function skillDirty() {
  return skillState && (skillState.content.replace(/\\r\\n?/g, '\\n') !== $('#skill-content').value ||
    (!skillState.id && $('#skill-folder').value !== ''));
}
function skillShow(s) {
  skillState = s;
  $('#skill-title').textContent = s.name || 'New skill';
  $('#skill-folder-label').hidden = Boolean(s.id);
  $('#skill-folder').required = !s.id;
  $('#skill-folder').disabled = Boolean(s.id);
  $('#skill-folder').value = '';
  $('#skill-content').value = s.content;
  $('#skill-toggle').hidden = !s.id;
  $('#skill-toggle').textContent = s.enabled ? 'Disable' : 'Enable';
  $('#skill-form').hidden = false;
  $('#skill-form').scrollIntoView({block: 'nearest'});
}
async function skillOpen(id) {
  if (skillBusy || (skillDirty() && !confirm('Discard unsaved skill changes?'))) return;
  skillBusy = true;
  try {
    skillShow(id ? await api('/api/skills/' + id) : {
      content: '---\\nname: my-skill\\ndescription: Describe when to use this skill.\\n---\\n\\n# Instructions\\n'
    });
  } catch (e) { toast(e.message, false); }
  finally { skillBusy = false; }
}
async function skillSave(toggle) {
  if (!skillState || skillBusy) return;
  if (toggle && skillDirty()) { toast('Save or discard edits before changing status.', false); return; }
  const {id, revision, enabled} = skillState;
  const content = $('#skill-content').value;
  const body = toggle ? {revision, enabled: !enabled} :
    id ? {revision, content} : {folder: $('#skill-folder').value, content};
  const inputs = $('#skill-form').querySelectorAll('input, textarea, button');
  const previouslyDisabled = Array.from(inputs, el => el.disabled);
  inputs.forEach(el => { el.disabled = true; });
  skillBusy = true;
  let saved;
  try {
    saved = await api('/api/skills' + (id ? '/' + id : ''), {
      method: id ? 'PUT' : 'POST', body: JSON.stringify(body)
    });
  } catch (e) { toast(e.message, false); }
  finally {
    inputs.forEach((el, i) => { el.disabled = previouslyDisabled[i]; });
    skillBusy = false;
  }
  if (saved) {
    skillShow(saved);
    toast(toggle ? (saved.enabled ? 'Skill enabled.' : 'Skill disabled.') : 'Skill saved.', true);
    await skillList();
  }
}
$('#skill-search').oninput = skillRender;
$('#skill-new').onclick = () => skillOpen();
$('#skill-refresh').onclick = skillList;
$('#skill-form').onsubmit = e => { e.preventDefault(); skillSave(false); };
$('#skill-toggle').onclick = () => skillSave(true);
$('#skill-close').onclick = () => {
  if (skillBusy || (skillDirty() && !confirm('Discard unsaved skill changes?'))) return;
  skillState = null;
  $('#skill-form').hidden = true;
};

$('#save-form').addEventListener('click', async () => {
  try {
    await api('/api/config/form', {method: 'POST', body: JSON.stringify({values: collectForm()})});
    toast('saved \\u2705 \\u2014 use Reload bot to apply', true);
  } catch (e) { toast('save failed: ' + e.message, false); }
});
$('#save-raw').addEventListener('click', async () => {
  try {
    await api('/api/config', {method: 'POST', body: JSON.stringify({raw: $('#raw').value})});
    toast('saved \\u2705 \\u2014 use Reload bot to apply', true);
    await loadConfig();
  } catch (e) { toast('save failed: ' + e.message, false); }
});
$('#reload').addEventListener('click', doReload);
async function doReload() {
  try {
    const j = await api('/api/reload', {method: 'POST'});
    toast(j.summary, true);
    loadStatus();
  } catch (e) { toast('reload failed: ' + e.message, false); }
}

async function loadConfig() {
  const j = await api('/api/config');
  VALUES = j.values;
  $('#raw').value = j.raw;
  $('#cfgpath').textContent = j.path || '?';
  renderForm();
}

function formatMetric(value) {
  if (typeof value === 'number') return value.toLocaleString();
  return value == null || value === '' ? '—' : String(value);
}
async function loadStatus() {
  const refresh = $('#overview-refresh');
  const note = $('#overview-note');
  if (refresh.disabled) return;
  refresh.disabled = true;
  note.textContent = 'Loading status…';
  try {
    const status = await api('/api/status', {cache: 'no-store'});
    document.querySelectorAll('[data-metric]').forEach(el => {
      el.textContent = formatMetric(status[el.dataset.metric]);
    });
    const skills = status['loaded skills'], docs = status['knowledge docs'];
    $('#overview-skills').textContent = skills == null ? '›' : formatMetric(skills) + ' loaded';
    $('#overview-kb').textContent = docs == null ? 'Disabled' : formatMetric(docs) + (docs === 1 ? ' document' : ' documents');
    note.textContent = '';
  } catch (e) {
    note.textContent = 'Could not refresh status: ' + e.message;
  } finally {
    refresh.disabled = false;
  }
}
$('#overview-refresh').addEventListener('click', loadStatus);

let KBOPEN = null;
async function apiRaw(path, opts = {}) {
  opts.headers = Object.assign({'X-Auth': TOKEN}, opts.headers || {});
  const r = await fetch(path, opts);
  if (r.status === 401) {
    TOKEN = prompt('Web UI token (webui.token in config.yaml):') || '';
    localStorage.setItem('webui_token', TOKEN);
    opts.headers['X-Auth'] = TOKEN;
    return apiRaw(path, opts);
  }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}
let editorKind = 'system', editorState = null, editorBusy = false;
function editorDirty() {
  return editorState && $('#editor-content').value !== editorState.content.replace(/\\r\\n?/g, '\\n');
}
async function editorOpen(kind) {
  if (editorBusy || (editorDirty() && !confirm('Discard your unsaved file changes?'))) return;
  editorBusy = true;
  $('#editor-content').disabled = $('#editor-save').disabled = true;
  try {
    editorState = await api('/api/editor/' + kind);
    editorKind = kind;
    $('#editor-content').value = editorState.content;
    $('#editor-name').textContent = editorState.filename;
    $('#editor-help').textContent = {
      system: 'Replaces the default system prompt. Clear to use the configured default.',
      soul: 'Adds persona and writing style. Clear to remove this section.',
      memory: 'Shared across conversations when memory is enabled. Prompt limits still apply.'
    }[kind];
  } catch (e) { toast(e.message, false); }
  finally {
    editorBusy = false;
    $('#editor-content').disabled = $('#editor-save').disabled = !editorState;
  }
}
document.querySelectorAll('[data-editor]').forEach(b => b.addEventListener('click', () => editorOpen(b.dataset.editor)));
$('#editor-refresh').addEventListener('click', () => editorOpen(editorKind));
$('#editor-save').addEventListener('click', async () => {
  if (!editorDirty() || editorBusy) return;
  editorBusy = true;
  $('#editor-content').disabled = $('#editor-save').disabled = true;
  try {
    editorState = await api('/api/editor/' + editorKind, {method:'PUT', body:JSON.stringify({
      content:$('#editor-content').value, revision:editorState.revision
    })});
    toast('Saved. Applies on the next bot prompt.', true);
  } catch (e) { toast(e.message, false); }
  finally { editorBusy = false; $('#editor-content').disabled = $('#editor-save').disabled = false; }
});

let kbOffset = 0, kbLimit = 0, kbRequest = 0, kbDocRequest = 0, kbBusy = false, kbOriginal = null;
const docKeys = ['title', 'category', 'tags', 'content'];
function docValues() { return Object.fromEntries(docKeys.map(k => [k, $('#doc-' + k).value])); }
function docDirty() {
  return !$('#kbview-card').hidden && docKeys.some(k => docValues()[k] !== (kbOriginal?.[k] || '').replace(/\\r\\n?/g, '\\n'));
}
window.addEventListener('beforeunload', e => {
  if (editorDirty() || docDirty()) { e.preventDefault(); e.returnValue = ''; }
});
async function kbList() {
  const request = ++kbRequest;
  const filter = $('#kb-category-filter').value || '*';
  const params = new URLSearchParams({q:$('#kbq').value.trim(), offset:String(kbOffset)});
  if (filter.startsWith(':')) params.set('category', filter.slice(1));
  try {
    const j = await api('/api/kb/manage?' + params);
    if (request !== kbRequest) return;
    kbLimit = j.limit;
    const select = $('#kb-category-filter');
    select.replaceChildren(new Option('All categories', '*'));
    const choices = $('#kb-categories'); choices.replaceChildren();
    for (const {category, count} of j.categories) {
      select.add(new Option(`${category || 'Uncategorized'} (${count})`, ':' + category));
      if (category) choices.append(new Option(category, category));
    }
    select.value = [...select.options].some(o => o.value === filter) ? filter : '*';
    if (select.value !== filter || (kbOffset > 0 && kbOffset >= j.total)) {
      kbOffset = 0; return kbList();
    }
    $('#kbres').innerHTML = j.docs.map(d => `<button type="button" class="kb-hit" data-id="${d.id}">` +
      `<b>${esc(d.title)}</b><small>${esc(d.category || 'Uncategorized')}${d.tags ? ' · ' + esc(d.tags) : ''}</small></button>`).join('');
    $('#kb-count').textContent = j.total ? `${kbOffset + 1}–${kbOffset + j.docs.length} of ${j.total}` : 'No matching documents';
    $('#kb-prev').disabled = kbOffset <= 0;
    $('#kb-next').disabled = kbOffset + j.docs.length >= j.total;
  } catch (e) { if (request === kbRequest) toast('Browse failed: ' + e.message, false); }
}
function kbShow(d) {
  KBOPEN = d?.id ?? null;
  kbOriginal = d ? Object.fromEntries(docKeys.map(k => [k, d[k]])) : null;
  for (const k of docKeys) $('#doc-' + k).value = d?.[k] || '';
  $('#kbtitle').textContent = d ? 'Edit document' : 'New document';
  $('#kbmeta').textContent = d?.source || 'Managed in the knowledge database';
  $('#kbdel').hidden = !d;
  $('#kbview-card').hidden = false;
  if (document.activeElement !== $('#kb-save')) {
    $('#kbview-card').scrollIntoView({block:'start'});
  }
}
async function kbOpen(id) {
  if (kbBusy || (docDirty() && !confirm('Discard your unsaved document changes?'))) return;
  const request = ++kbDocRequest;
  try {
    const d = id === null ? null : await api('/api/kb/doc?id=' + encodeURIComponent(id));
    if (request === kbDocRequest && !kbBusy) kbShow(d);
  } catch (e) { toast('Open failed: ' + e.message, false); }
}
function kbRefresh() {
  kbList(); loadStatus();
}
function kbLock(locked) {
  kbBusy = locked;
  for (const k of docKeys) $('#doc-' + k).disabled = locked;
  for (const id of ['kb-save','kb-close','kbdel']) $('#' + id).disabled = locked;
}
async function kbSave() {
  if (kbBusy) return;
  kbLock(true);
  try {
    const d = await api('/api/kb/manage', {method:'PUT', body:JSON.stringify({
      id:KBOPEN, original:kbOriginal, ...docValues()
    })});
    kbShow(d); kbRefresh(); toast('Document saved', true);
  } catch (e) { toast(e.message, false); }
  finally { kbLock(false); }
}
async function kbDelete(id) {
  if (kbBusy || !confirm('Delete this document? Its source file in the import folder will also be removed.')) return;
  kbLock(true);
  try {
    const j = await api('/api/kb/delete', {method:'POST', body:JSON.stringify({id})});
    if (j.deleted) { ++kbDocRequest; KBOPEN = null; $('#kbview-card').hidden = true; }
    kbRefresh(); toast(j.deleted ? 'Document deleted' : 'Document not found', !!j.deleted);
  } catch (e) { toast(e.message, false); }
  finally { kbLock(false); }
}
function kbPickLabel() {
  const files = [...$('#kbfile').files];
  $('#kbpick').textContent = files.length ? files.map(f => f.name).join(', ') : 'or drag them here';
}
async function kbUpload() {
  const files = [...$('#kbfile').files];
  if (!files.length) { toast('pick at least one .md or .txt file', false); return; }
  const fd = new FormData();
  files.forEach(f => fd.append('file', f, f.name));
  $('#kbup').disabled = true;
  try {
    const j = await apiRaw('/api/kb/upload', {method: 'POST', body: fd});
    const ok = j.saved.map(d => `#${d.id} &mdash; ${esc(d.title)}`).join('<br>');
    const bad = j.errors.map(esc).join('<br>');
    $('#kbupres').innerHTML =
      (j.saved.length ? `<div class="kb-hit"><b>${j.saved.length} file(s) indexed</b><div>${ok}</div></div>` : '') +
      (j.errors.length ? `<div class="kb-hit"><b>${j.errors.length} rejected</b><div>${bad}</div></div>` : '');
    toast(j.saved.length ? `uploaded ${j.saved.length} file(s)` : 'nothing uploaded', !!j.saved.length);
    $('#kbfile').value = '';
    kbPickLabel();
    if (j.saved.length) { kbRefresh(); if ($('#kbview-card').hidden) kbOpen(j.saved[0].id); }
  } catch (e) { toast('upload failed: ' + e.message, false); }
  finally { $('#kbup').disabled = false; }
}
function kbFirst() { kbOffset = 0; kbList(); }
$('#kbgo').addEventListener('click', kbFirst);
$('#kb-category-filter').addEventListener('change', kbFirst);
$('#kbq').addEventListener('keydown', e => { if (e.key === 'Enter') kbFirst(); });
$('#kb-prev').addEventListener('click', () => { kbOffset = Math.max(0, kbOffset - kbLimit); kbList(); });
$('#kb-next').addEventListener('click', () => { kbOffset += kbLimit; kbList(); });
$('#kbnew').addEventListener('click', () => kbOpen(null));
$('#kbres').addEventListener('click', e => {
  const hit = e.target.closest('[data-id]');
  if (hit) kbOpen(hit.dataset.id);
});
$('#kb-save').addEventListener('click', kbSave);
$('#kb-close').addEventListener('click', () => {
  if (!docDirty() || confirm('Discard your unsaved document changes?')) {
    ++kbDocRequest; $('#kbview-card').hidden = true; KBOPEN = null;
  }
});
$('#kbdel').addEventListener('click', () => { if (KBOPEN !== null) kbDelete(KBOPEN); });
$('#kbdrop').addEventListener('click', () => $('#kbfile').click());
$('#kbfile').addEventListener('change', kbPickLabel);
['dragenter', 'dragover'].forEach(ev => $('#kbdrop').addEventListener(ev, e => {
  e.preventDefault(); $('#kbdrop').classList.add('over');
}));
['dragleave', 'drop'].forEach(ev => $('#kbdrop').addEventListener(ev, e => {
  e.preventDefault(); $('#kbdrop').classList.remove('over');
}));
$('#kbdrop').addEventListener('drop', e => {
  const files = [...(e.dataTransfer.files || [])];
  if (!files.length) return;
  const dt = new DataTransfer();
  files.forEach(f => dt.items.add(f));
  $('#kbfile').files = dt.files;
  kbPickLabel();
});
$('#kbup').addEventListener('click', kbUpload);
$('#kbclear').addEventListener('click', () => {
  $('#kbfile').value = ''; $('#kbupres').innerHTML = ''; kbPickLabel();
});

openLocation();
</script>
</body>
</html>
"""


def _yaml_scalar(value) -> str:
    if value is None:
        return "null"
    s = yaml.safe_dump(value, default_flow_style=True, width=100000).strip()
    if s.endswith("\n..."):  # pyyaml appends a document-end marker to scalar dumps
        s = s[:-4].rstrip()
    return s


def set_yaml_value(text: str, section: str, key: str, value) -> str:
    """Set `section.key` in YAML text, preserving order, indentation and comments."""
    lines = text.splitlines()
    sec_re = re.compile(rf"^{re.escape(section)}:\s*(?:#.*)?$")
    sec_idx = next((i for i, ln in enumerate(lines) if sec_re.match(ln)), None)
    if sec_idx is None:
        raise ValueError(f"section '{section}' not found in config")
    child_re = re.compile(r"^\s+\S")
    key_re = re.compile(rf"^(\s+){re.escape(key)}:(\s*.*)?$")
    indent, end = "  ", len(lines)
    for i in range(sec_idx + 1, len(lines)):
        if lines[i].strip() and not child_re.match(lines[i]):
            end = i  # next top-level section
            break
        m = key_re.match(lines[i])
        if m:
            indent = m.group(1)
            comment = ""
            if m.group(2) and "#" in m.group(2):
                comment = "  # " + m.group(2).split("#", 1)[1].strip()
            lines[i] = f"{indent}{key}: {_yaml_scalar(value)}{comment}"
            return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    lines.insert(end, f"{indent}{key}: {_yaml_scalar(value)}")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def apply_form(text: str, values: dict) -> str:
    for section, kvs in (values or {}).items():
        for key, v in kvs.items():
            text = set_yaml_value(text, section, key, v)
    return text


def validate_and_write(cfg_path: Path, new_text: str) -> bool:
    """Validate new YAML, then replace the file only if its bytes changed."""
    data = yaml.safe_load(new_text)
    if not isinstance(data, dict):
        raise ValueError("config must be a YAML mapping")
    tmp = cfg_path.parent / (cfg_path.stem + ".webui-tmp.yaml")
    tmp.write_text(new_text, encoding="utf-8")
    try:
        load_config(tmp)
    except SystemExit as e:  # load_config raises SystemExit on missing token
        raise ValueError(str(e)) from e
    finally:
        tmp.unlink(missing_ok=True)
    try:
        if cfg_path.read_bytes() == new_text.encode("utf-8"):
            return False
    except FileNotFoundError:
        pass
    replace_text(cfg_path, new_text)
    return True


class WebUI:
    """Tiny aiohttp app bound to the bot's config file."""

    def __init__(self, gateway):
        self.gateway = gateway
        self._runner: web.AppRunner | None = None

    def _json_error(self, e: Exception) -> web.Response:
        return web.json_response({"error": str(e)}, status=400)

    def _make_app(self) -> web.Application:
        token = self.gateway.cfg.webui.token

        @web.middleware
        async def auth(request: web.Request, handler):
            # the pages themselves stay open so the browser can prompt for the token;
            # every /api call must present it (WebSockets pass it as ?token= since
            # browser JS cannot set headers on a handshake)
            open_paths = ("/", "/dash")
            if request.path == "/api/skills" or request.path.startswith("/api/skills/"):
                if not token:
                    return web.json_response({"error": "Set webui.token and restart to manage skills."}, status=403)
                if request.headers.get("X-Auth") != token:
                    return web.json_response({"error": "unauthorized"}, status=401)
            # Only built UI handlers are public; API and dashboard auth stay unchanged.
            public_ui = request.method in {"GET", "HEAD"} and handler in (
                self._admin_page, self._admin_asset
            )
            if token and request.path not in open_paths and not public_ui:
                given = request.headers.get("X-Auth") or request.query.get("token")
                if given != token:
                    return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)

        app = web.Application(middlewares=[auth], client_max_size=self._upload_cap() * 2)
        app.router.add_get("/", self._page)
        app.router.add_get("/admin/", self._admin_page)
        app.router.add_get("/admin/assets/{name}", self._admin_asset)
        app.router.add_get("/api/config", self._get_config)
        app.router.add_get("/api/config/schema", self._get_config_schema)
        app.router.add_post("/api/config", self._save_raw)
        app.router.add_post("/api/config/form", self._save_form)
        app.router.add_post("/api/reload", self._reload)
        app.router.add_get("/api/status", self._status)
        app.router.add_get("/api/editor/{kind}", self._editor_get)
        app.router.add_put("/api/editor/{kind}", self._editor_save)
        app.router.add_get("/api/skills", self._skill_manage)
        app.router.add_post("/api/skills", self._skill_manage)
        app.router.add_get("/api/skills/{id}", self._skill_manage)
        app.router.add_put("/api/skills/{id}", self._skill_manage)
        app.router.add_get("/api/kb/manage", self._kb_manage)
        app.router.add_put("/api/kb/manage", self._kb_save)
        app.router.add_get("/api/kb/search", self._kb_search)
        app.router.add_get("/api/kb/list", self._kb_list)
        app.router.add_post("/api/kb/upload", self._kb_upload)
        app.router.add_get("/api/kb/doc", self._kb_doc)
        app.router.add_post("/api/kb/delete", self._kb_delete)
        dash = getattr(self.gateway, "dashboard", None)
        if dash is not None:
            register_routes(app, dash)
        return app

    def _editor_target(self, kind: str) -> Path:
        ident = getattr(self.gateway.agent, "identity", None)
        if ident is not None and kind in {"system", "soul"}:
            return Path(ident.system_path if kind == "system" else ident.soul_path)
        if kind == "memory":
            ctx = getattr(self.gateway.registry, "ctx", None)
            if ctx is not None:
                return Path(ctx.workspace) / ctx.cfg.memory.file
        raise web.HTTPNotFound()

    @staticmethod
    def _editor_state(path: Path) -> dict:
        try:
            content = path.read_bytes().decode("utf-8")
            exists = True
        except FileNotFoundError:
            content, exists = "", False
        revision = hashlib.sha256(repr((str(path.resolve()), exists, content)).encode()).hexdigest()
        return {"content": content, "revision": revision, "filename": path.name}

    async def _editor_get(self, request: web.Request) -> web.Response:
        path = self._editor_target(request.match_info["kind"])
        try:
            state = self._editor_state(path)
        except (OSError, UnicodeError):
            return web.json_response({"error": "Cannot read the configured UTF-8 file"}, status=400)
        return web.json_response(state, headers={"Cache-Control": "no-store"})

    async def _editor_save(self, request: web.Request) -> web.Response:
        kind = request.match_info["kind"]
        path = self._editor_target(kind)
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("content"), str):
                raise ValueError("Expected text content and a revision")
            state = self._editor_state(path)
            if body.get("revision") != state["revision"]:
                return web.json_response({"error": "File changed. Copy your draft before reloading."}, status=409)
            changed = body["content"] != state["content"]
            if changed:
                if kind != "memory":
                    other = self._editor_target("soul" if kind == "system" else "system")
                    self._editor_state(other)  # validate both files before saving and applying
                replace_text(path, body["content"])
                if kind != "memory":
                    self.gateway.agent.identity.reload()
            saved = self._editor_state(path)
            if changed and kind == "memory":
                await self._notify_change("memory")
            return web.json_response(saved, headers={"Cache-Control": "no-store"})
        except (OSError, UnicodeError):
            return web.json_response({"error": "Cannot save the configured UTF-8 file"}, status=400)
        except ValueError:
            return web.json_response({"error": "Invalid editor payload"}, status=400)

    async def _skill_manage(self, request: web.Request) -> web.Response:
        headers = {"Cache-Control": "no-store"}
        registry = getattr(self.gateway, "skills", None)
        if registry is None:
            raise web.HTTPNotFound()
        admin = SkillAdmin(registry)
        key = request.match_info.get("id")
        try:
            if request.method in {"POST", "PUT"}:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Send a JSON object.")
            else:
                body = {}
            if key is not None:
                path = admin.files().get(key)
                if path is None:
                    return web.json_response({"error": "Skill not found."}, status=404, headers=headers)
                data = admin.update(path, body) if request.method == "PUT" else admin.state(path)
            elif request.method == "POST":
                folder, content = body.get("folder"), body.get("content")
                if not isinstance(folder, str) or not isinstance(content, str):
                    raise ValueError("Send a folder name and Markdown content.")
                data = admin.create(folder, content)
            else:
                data = {"skills": admin.list()}
            return web.json_response(data, status=201 if request.method == "POST" else 200, headers=headers)
        except Conflict as e:
            return web.json_response({"error": str(e)}, status=409, headers=headers)
        except (OSError, UnicodeError):
            return web.json_response({"error": "Cannot access this UTF-8 skill file."}, status=400, headers=headers)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400, headers=headers)

    async def _kb_manage(self, request: web.Request) -> web.Response:
        kb = self._kb()
        if kb is None:
            return web.json_response({"error": "knowledge base is disabled"}, status=404)
        try:
            offset = max(0, min(1_000_000_000, int(request.query.get("offset", 0))))
            limit = max(1, min(100, int(request.query.get("limit", 25))))
        except ValueError:
            return web.json_response({"error": "Invalid pagination"}, status=400)
        return web.json_response(kb.browse(request.query.get("q", ""), request.query.get("category"), limit, offset))

    async def _kb_save(self, request: web.Request) -> web.Response:
        kb = self._kb()
        if kb is None:
            return web.json_response({"error": "knowledge base is disabled"}, status=404)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Expected a document object")
            doc_id = body.get("id")
            if doc_id is not None and (type(doc_id) is not int or not 1 <= doc_id < 2**63):
                raise ValueError("Invalid document ID")
            fields = tuple(body.get(key, "") for key in ("title", "content", "tags", "category"))
            if not all(isinstance(value, str) for value in fields):
                raise ValueError("Document fields must be text")
            if doc_id is not None:
                previous = kb.get(doc_id)
                if previous is None:
                    raise KeyError(doc_id)
                if body.get("original") != {key: previous[key] for key in ("title", "content", "tags", "category")}:
                    return web.json_response({"error": "Document changed. Copy your draft before reopening."}, status=409)
            return web.json_response(kb.save_managed(doc_id, *fields), status=201 if doc_id is None else 200)
        except KeyError:
            return web.json_response({"error": "no such doc"}, status=404)
        except ValueError as exc:
            return self._json_error(exc)
        except OSError:
            return web.json_response({"error": "Could not save the source file"}, status=400)

    def _upload_cap(self) -> int:
        know = getattr(self.gateway.cfg, "knowledge", None)
        mb = int(getattr(know, "max_upload_mb", 8) or 8)
        return max(1, mb) * 1024 * 1024

    async def _kb_list(self, request: web.Request) -> web.Response:
        kb = self._kb()
        if kb is None:
            return web.json_response({"error": "knowledge base is disabled"}, status=404)
        try:
            limit = int(request.query.get("limit") or 50)
        except ValueError:
            limit = 50
        return web.json_response(
            {"docs": kb.list(limit=limit), "count": kb.count()})

    async def _kb_upload(self, request: web.Request) -> web.Response:
        kb = self._kb()
        if kb is None:
            return web.json_response({"error": "knowledge base is disabled"}, status=404)
        if not request.content_type.startswith("multipart/"):
            return web.json_response({"error": "expected multipart/form-data"}, status=400)
        cap = self._upload_cap()
        saved: list[dict] = []
        errors: list[str] = []
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name != "file" or not part.filename:
                await part.release()
                continue
            data = await part.read(decode=False)
            try:
                saved.append(kb.save_upload(part.filename, data, cap))
            except ValueError as e:
                errors.append("%s: %s" % (part.filename, e))
        if saved:
            log.info("webui: knowledge upload %d file(s), %d rejected", len(saved), len(errors))
        return web.json_response({"saved": saved, "errors": errors, "count": kb.count()})

    def _kb(self):
        return self.gateway.registry.ctx.knowledge

    async def _kb_search(self, request: web.Request) -> web.Response:
        kb = self._kb()
        if kb is None:
            return web.json_response({"error": "knowledge base is disabled"}, status=404)
        limit = int(request.query.get("limit") or self.gateway.cfg.knowledge.search_limit)
        return web.json_response({"results": kb.search(request.query.get("q", ""), limit=limit)})

    async def _kb_doc(self, request: web.Request) -> web.Response:
        kb = self._kb()
        doc = kb.get(request.query.get("id", "")) if kb is not None else None
        if doc is None:
            return web.json_response({"error": "no such doc"}, status=404)
        return web.json_response(doc)

    async def _kb_delete(self, request: web.Request) -> web.Response:
        kb = self._kb()
        if kb is None:
            return web.json_response({"error": "knowledge base is disabled"}, status=404)
        body = await request.json()
        return web.json_response({"deleted": kb.delete(body.get("id", "")), "count": kb.count()})

    async def _admin_page(self, request: web.Request) -> web.StreamResponse:
        index = ADMIN_DIST / "index.html"
        if not index.is_file():
            raise web.HTTPFound("/")
        return web.FileResponse(index, headers={"Cache-Control": "no-cache"})

    async def _admin_asset(self, request: web.Request) -> web.FileResponse:
        name = request.match_info["name"]
        if not ADMIN_ASSET.fullmatch(name):
            raise web.HTTPNotFound()
        root = ADMIN_DIST / "assets"
        path = root / name
        if root.is_symlink() or path.is_symlink() or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"X-Content-Type-Options": "nosniff"})

    async def _page(self, request: web.Request) -> web.Response:
        if (ADMIN_DIST / "index.html").is_file():
            # With no destination fragment, browsers carry the existing tab hash.
            raise web.HTTPFound("/admin/", headers={"Cache-Control": "no-store"})
        html = PAGE.replace("__FORM_FIELDS__", str([list(f) for f in FORM_FIELDS]))
        html = html.replace("__SLASH_COMMANDS__", str(list(SLASH_COMMANDS)))
        return web.Response(text=html.replace("__REACT_ADMIN_LINK__", ""), content_type="text/html")

    async def _get_config_schema(self, request: web.Request) -> web.Response:
        return web.json_response({"fields": FORM_FIELDS, "slash_commands": SLASH_COMMANDS})

    async def _get_config(self, request: web.Request) -> web.Response:
        cfg_path = Path(self.gateway.cfg_path)
        raw = cfg_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw) or {}
        values: dict[str, dict] = {}
        for s, k, _, _ in FORM_FIELDS:
            values.setdefault(s, {})[k] = (data.get(s) or {}).get(k)
        return web.json_response({"raw": raw, "values": values, "path": str(cfg_path),
                                  "revision": hashlib.sha256(raw.encode("utf-8")).hexdigest()},
                                 headers={"Cache-Control": "no-store"})

    async def _notify_change(self, kind: Literal["memory", "config"]) -> None:
        notify = getattr(self.gateway, "notify_change", None)
        if notify is not None:
            await notify(kind)

    async def _save_raw(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            cfg_path = Path(self.gateway.cfg_path)
            if "revision" in body:
                current = cfg_path.read_text(encoding="utf-8")
                if body["revision"] != hashlib.sha256(current.encode("utf-8")).hexdigest():
                    return web.json_response({"error": "Configuration changed on disk. Copy your draft before reading from disk."}, status=409)
            changed = validate_and_write(cfg_path, str(body.get("raw", "")))
        except Exception as e:
            return self._json_error(e)
        if changed:
            log.info("webui: config rewritten via raw editor")
            await self._notify_change("config")
        return web.json_response({"ok": True})

    async def _save_form(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            cfg_path = Path(self.gateway.cfg_path)
            new_text = apply_form(cfg_path.read_text(encoding="utf-8"), body.get("values") or {})
            changed = validate_and_write(cfg_path, new_text)
        except Exception as e:
            return self._json_error(e)
        if changed:
            log.info("webui: config updated via form")
            await self._notify_change("config")
        return web.json_response({"ok": True})

    async def _reload(self, request: web.Request) -> web.Response:
        summary = await self.gateway._reload()
        return web.json_response({"ok": True, "summary": summary})

    async def _status(self, request: web.Request) -> web.Response:
        cfg = self.gateway.cfg
        g = self.gateway
        info = {
            "model": cfg.llm.model,
            "llm": cfg.llm.base_url,
            "tools": len(g.registry.tools),
            "mcp servers": len(cfg.mcp_servers),
            "webui": f"http://{cfg.webui.host}:{cfg.webui.port}",
        }
        skills = getattr(g, "skills", None)
        if skills is not None:
            info["loaded skills"] = len(skills.names())
        kb = getattr(getattr(g.registry, "ctx", None), "knowledge", None)
        if kb is not None:
            info["knowledge docs"] = kb.count()
        stats = getattr(g.agent, "stats", None)
        if stats is not None:
            info["uptime"] = stats.uptime()
            t = stats.totals()
            info["messages"] = t.messages
            info["replies"] = t.replies
            info["llm calls"] = t.llm_calls
            info["compactions"] = t.compactions
            info["tokens in"] = f"{t.prompt_tokens:,}"
            info["tokens out"] = f"{t.completion_tokens:,}"
        hist = getattr(g.agent, "history", None)
        if hist is not None:
            try:
                info["history messages"] = hist.count()
            except Exception:
                pass
        comp = getattr(g.agent, "compression", None)
        if comp is not None:
            info["compaction"] = (
                f"on @ {comp.threshold:.0%} of {comp.context_length:,} tokens"
                if comp.enabled else "off")
        return web.json_response(info, headers={"Cache-Control": "no-store"})

    async def start(self) -> None:
        cfg = self.gateway.cfg.webui
        self._runner = web.AppRunner(self._make_app())
        await self._runner.setup()
        await web.TCPSite(self._runner, cfg.host, cfg.port).start()
        log.info("webui: http://%s:%d", cfg.host, cfg.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None