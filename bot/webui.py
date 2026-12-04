"""Admin dashboard for discord-agent-bot — edit config.yaml (form + raw), view status.

Runs on aiohttp (already a discord.py dependency) inside the bot's event loop.
The page is a single inline HTML file with hand-rolled dark dashboard CSS —
no CDN, no build step, works offline. Enable via `webui.enabled: true` in
config.yaml. If `webui.token` is set, every /api call must send it as the
`X-Auth` header (the page asks for it in-browser).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml
from aiohttp import web

from .config import SLASH_COMMANDS, load_config
from .dashboard import register_routes

log = logging.getLogger("webui")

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
    ("discord", "admin_commands", "list", "Admin-only slash commands"),
    ("llm", "base_url", "str", "LLM base URL"),
    ("llm", "model", "str", "Model"),
    ("llm", "temperature", "float?", "Temperature (empty = null)"),
    ("llm", "max_tokens", "int?", "Max tokens (empty = null)"),
    ("agent", "max_history", "int", "Max history messages"),
    ("agent", "max_tool_iterations", "int", "Max tool iterations"),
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
<title>discord-agent-bot — admin dashboard</title>
<style>
* { box-sizing: border-box; }
:root {
  --bg:#0b0e14; --panel:#141822; --panel2:#1a2030; --border:#242b3d;
  --text:#e8ecf4; --muted:#8a94aa; --accent:#6d8dff; --accent2:#8b5cf6;
  --radius:14px;
}
body { margin:0; font:14px/1.5 "Segoe UI",system-ui,-apple-system,sans-serif;
  background:var(--bg); color:var(--text); display:flex; min-height:100vh; }
aside { width:232px; flex:0 0 232px; background:var(--panel); border-right:1px solid var(--border);
  padding:20px 14px; position:sticky; top:0; height:100vh; display:flex; flex-direction:column; gap:4px; }
.brand { display:flex; align-items:center; gap:10px; padding:4px 10px 18px; }
.brand .logo { width:34px; height:34px; border-radius:10px; flex:0 0 34px;
  background:linear-gradient(135deg,var(--accent),var(--accent2)); display:grid; place-items:center;
  font-size:16px; color:#fff; }
.brand b { font-size:14px; display:block; }
.brand small { color:var(--muted); font-size:11px; }
aside a { display:flex; align-items:center; gap:10px; padding:9px 12px; border-radius:10px;
  color:var(--muted); text-decoration:none; cursor:pointer; font-weight:500; }
aside a:hover { background:var(--panel2); color:var(--text); }
aside a.active { background:linear-gradient(135deg, rgba(109,141,255,.18), rgba(139,92,246,.14));
  color:var(--text); box-shadow:inset 0 0 0 1px rgba(109,141,255,.35); }
aside .foot { margin-top:auto; color:var(--muted); font-size:11px; padding:10px; line-height:1.6; }
aside .foot code { color:var(--text); word-break:break-all; }
main { flex:1; padding:22px 28px 44px; max-width:1080px; }
header { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:6px; }
header h1 { font-size:20px; margin:0 8px 0 0; }
.chip { border:1px solid var(--border); background:var(--panel); border-radius:999px;
  padding:4px 12px; font-size:12px; color:var(--muted); }
.chip b { color:var(--text); font-weight:600; }
.spacer { flex:1; }
.sub { color:var(--muted); margin:0 0 18px; }
.btn { border:0; border-radius:10px; padding:9px 16px; font-weight:600; font-size:13px;
  cursor:pointer; color:#fff; background:linear-gradient(135deg,var(--accent),var(--accent2)); }
.btn:hover { filter:brightness(1.12); }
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
#info { display:grid; grid-template-columns:repeat(auto-fill,minmax(200px,1fr)); gap:14px; }
.stat { background:var(--panel); border:1px solid var(--border); border-radius:var(--radius); padding:14px 16px; }
.stat small { color:var(--muted); display:block; font-size:11px; text-transform:uppercase;
  letter-spacing:.5px; margin-bottom:4px; }
.stat b { font-size:15px; overflow-wrap:break-word; }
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
  .brand { padding:0 10px 0 0; } aside .foot { display:none; }
  main { padding:16px; } .cards { grid-template-columns:1fr; }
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
</style>
</head>
<body>
<aside>
  <div class="brand">
    <div class="logo">&#9670;</div>
    <div><b>discord-agent-bot</b><small>admin dashboard</small></div>
  </div>
  <a data-tab="form" class="active">&#128736;&#65039; Config</a>
  <a data-tab="raw">&#128196; Raw YAML</a>
  <a data-tab="info">&#128202; Status</a>
  <a data-tab="kb">&#128218; Knowledge</a>
  <a href="/dash">&#9889; Agent dashboard</a>
  <div class="foot">config file<br><code id="cfgpath">?</code></div>
</aside>
<main>
  <header>
    <h1 id="tabtitle">Config</h1>
    <span class="chip">&#9201;&#65039; <b id="chip-uptime">&mdash;</b></span>
    <span class="chip">&#129504; <b id="chip-model">&mdash;</b></span>
    <span class="chip">&#128295; <b id="chip-tools">&mdash;</b></span>
    <span class="spacer"></span>
    <button id="reload" class="btn ghost">&#10227; Reload bot</button>
  </header>
  <p class="sub" id="tabdesc">Edit config.yaml below &mdash; save, then <b>Reload bot</b> to apply (webui settings need a restart).</p>

  <section data-tab="form" class="active">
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

  <section data-tab="info">
    <div id="info"><div class="stat"><small>loading&hellip;</small></div></div>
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
        <h3>Browse</h3><p>Recent docs by default, or full-text search &mdash; trigram index, so Thai and English both work</p></div></div>
      <div class="kb-bar">
        <input type="text" id="kbq" placeholder="words to look for">
        <button class="btn" id="kbgo">Search</button>
        <button class="btn ghost" id="kblist">Recent</button>
      </div>
      <div id="kbres" class="kb-res"></div>
    </div>
    <div class="card" id="kbview-card" style="display:none;margin-top:14px;">
      <div class="card-head"><span class="ico">&#128196;</span><div>
        <h3 id="kbtitle">doc</h3><p id="kbmeta"></p></div>
        <span class="spacer"></span>
        <button class="btn ghost" id="kbdel">Delete</button></div>
      <pre id="kbbody" class="kb-body"></pre>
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
  info: ['Status', 'Live counters from the running bot.'],
  kb:   ['Knowledge', 'Upload, search and delete the docs the agent reads from &mdash; files land in <code>knowledge/</code> and are indexed immediately.'],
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
    return api(path, Object.assign({}, opts, {_retried: true}));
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

document.querySelectorAll('aside a').forEach(a => a.addEventListener('click', () => {
  document.querySelectorAll('aside a').forEach(x => x.classList.toggle('active', x === a));
  document.querySelectorAll('section[data-tab]').forEach(s =>
    s.classList.toggle('active', s.dataset.tab === a.dataset.tab));
  const [title, desc] = TABS[a.dataset.tab] || [a.dataset.tab, ''];
  $('#tabtitle').textContent = title;
  $('#tabdesc').innerHTML = desc;
  if (a.dataset.tab === 'info') loadInfo();
  if (a.dataset.tab === 'kb') kbList();
}));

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
    loadStatus().catch(() => {});
  } catch (e) { toast('reload failed: ' + e.message, false); }
}

async function loadConfig() {
  const j = await api('/api/config');
  VALUES = j.values;
  $('#raw').value = j.raw;
  $('#cfgpath').textContent = j.path || '?';
  renderForm();
}

async function loadStatus() {
  const j = await api('/api/status');
  $('#chip-model').textContent = j.model || '?';
  $('#chip-uptime').textContent = j.uptime || '\\u2014';
  $('#chip-tools').textContent = (j.tools !== undefined ? j.tools : '?') + ' tools';
  const order = ['uptime', 'model', 'llm', 'tools', 'mcp servers', 'knowledge docs', 'webui',
                 'messages', 'replies', 'llm calls', 'compactions', 'compaction',
                 'tokens in', 'tokens out', 'history messages'];
  const keys = Object.keys(j).sort((a, b) => {
    const ia = order.indexOf(a), ib = order.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
  $('#info').innerHTML = keys.map(k =>
    `<div class="stat"><small>${esc(k)}</small><b>${esc(String(j[k]))}</b></div>`).join('');
}
const loadInfo = loadStatus;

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
function kbRow(d, extra) {
  const bits = [`#${d.id}`, d.source ? esc(d.source) : 'manual'];
  if (d.updated_at) bits.push('updated ' + d.updated_at);
  return `<div class="kb-row"><div class="kb-hit" data-id="${d.id}"><b>${esc(d.title)}</b>` +
    `<small>${bits.join(' &mdash; ')}</small><div>${esc(extra || '')}</div></div>` +
    `<button class="kb-x" data-del="${d.id}">Delete</button></div>`;
}
function kbRender(el, docs, empty) {
  el.innerHTML = docs.length ? docs.map(d => kbRow(d, d.snippet || '')).join('')
    : `<div class="kb-hit"><small>${empty}</small></div>`;
}
async function kbList() {
  try {
    const j = await api('/api/kb/list?limit=50');
    kbRender($('#kbres'), j.docs, 'knowledge base is empty &mdash; upload a file above');
  } catch (e) { toast('list failed: ' + e.message, false); }
}
async function kbSearch() {
  const q = $('#kbq').value.trim();
  if (!q) return kbList();
  try {
    const j = await api('/api/kb/search?q=' + encodeURIComponent(q));
    kbRender($('#kbres'), j.results, 'no matches');
  } catch (e) { toast('search failed: ' + e.message, false); }
}
async function kbOpen(id) {
  try {
    const d = await api('/api/kb/doc?id=' + encodeURIComponent(id));
    KBOPEN = d.id;
    $('#kbtitle').textContent = d.title;
    const bits = [`#${d.id}`, `${d.content.length} chars`, `updated ${d.updated_at}`];
    if (d.source) bits.push(d.source);
    if (d.tags) bits.push('tags: ' + d.tags);
    $('#kbmeta').textContent = bits.join(' — ');
    $('#kbbody').textContent = d.content;
    $('#kbview-card').style.display = 'block';
    $('#kbview-card').scrollIntoView({behavior: 'smooth', block: 'nearest'});
  } catch (e) { toast('open failed: ' + e.message, false); }
}
function kbRefresh() {
  if ($('#kbq').value.trim()) kbSearch(); else kbList();
  loadStatus().catch(() => {});
}
async function kbDelete(id) {
  if (!confirm('Delete doc #' + id + '?')) return;
  try {
    const j = await api('/api/kb/delete', {method: 'POST', body: JSON.stringify({id: Number(id)})});
    toast(j.deleted ? 'deleted doc #' + id : 'not found', !!j.deleted);
    if (KBOPEN === Number(id)) { KBOPEN = null; $('#kbview-card').style.display = 'none'; }
    kbRefresh();
  } catch (e) { toast('delete failed: ' + e.message, false); }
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
    if (j.saved.length) { kbList(); loadStatus().catch(() => {}); kbOpen(j.saved[0].id); }
  } catch (e) { toast('upload failed: ' + e.message, false); }
  finally { $('#kbup').disabled = false; }
}
$('#kbgo').addEventListener('click', kbSearch);
$('#kblist').addEventListener('click', () => { $('#kbq').value = ''; kbList(); });
$('#kbq').addEventListener('keydown', e => { if (e.key === 'Enter') kbSearch(); });
$('#kbres').addEventListener('click', e => {
  const x = e.target.closest('.kb-x');
  if (x) { kbDelete(x.dataset.del); return; }
  const hit = e.target.closest('.kb-hit');
  if (hit && hit.dataset.id) kbOpen(hit.dataset.id);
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

loadConfig().catch(e => toast('load failed: ' + e.message, false));
loadStatus().catch(() => {});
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


def validate_and_write(cfg_path: Path, new_text: str) -> None:
    """Validate new YAML fully (parse + load into dataclasses) before replacing the file."""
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
    cfg_path.write_text(new_text, encoding="utf-8")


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
            if token and request.path not in open_paths:
                given = request.headers.get("X-Auth") or request.query.get("token")
                if given != token:
                    return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)

        app = web.Application(middlewares=[auth], client_max_size=self._upload_cap() * 2)
        app.router.add_get("/", self._page)
        app.router.add_get("/api/config", self._get_config)
        app.router.add_post("/api/config", self._save_raw)
        app.router.add_post("/api/config/form", self._save_form)
        app.router.add_post("/api/reload", self._reload)
        app.router.add_get("/api/status", self._status)
        app.router.add_get("/api/kb/search", self._kb_search)
        app.router.add_get("/api/kb/list", self._kb_list)
        app.router.add_post("/api/kb/upload", self._kb_upload)
        app.router.add_get("/api/kb/doc", self._kb_doc)
        app.router.add_post("/api/kb/delete", self._kb_delete)
        dash = getattr(self.gateway, "dashboard", None)
        if dash is not None:
            register_routes(app, dash)
        return app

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

    async def _page(self, request: web.Request) -> web.Response:
        html = PAGE.replace("__FORM_FIELDS__", str([list(f) for f in FORM_FIELDS]))
        html = html.replace("__SLASH_COMMANDS__", str(list(SLASH_COMMANDS)))
        return web.Response(text=html, content_type="text/html")

    async def _get_config(self, request: web.Request) -> web.Response:
        cfg_path = Path(self.gateway.cfg_path)
        raw = cfg_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw) or {}
        values: dict[str, dict] = {}
        for s, k, _, _ in FORM_FIELDS:
            values.setdefault(s, {})[k] = (data.get(s) or {}).get(k)
        return web.json_response({"raw": raw, "values": values, "path": str(cfg_path)})

    async def _save_raw(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            validate_and_write(Path(self.gateway.cfg_path), str(body.get("raw", "")))
        except Exception as e:
            return self._json_error(e)
        log.info("webui: config rewritten via raw editor")
        return web.json_response({"ok": True})

    async def _save_form(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            cfg_path = Path(self.gateway.cfg_path)
            new_text = apply_form(cfg_path.read_text(encoding="utf-8"), body.get("values") or {})
            validate_and_write(cfg_path, new_text)
        except Exception as e:
            return self._json_error(e)
        log.info("webui: config updated via form")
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
        return web.json_response(info)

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
