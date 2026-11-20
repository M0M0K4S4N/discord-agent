"""Lightweight web UI for editing config.yaml — raw text or form (oat.css), zero deps.

Runs on aiohttp (already a discord.py dependency) inside the bot's event loop.
Enable via `webui.enabled: true` in config.yaml. If `webui.token` is set, every
/api call must send it as the `X-Auth` header (the page asks for it in-browser).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml
from aiohttp import web

from .config import load_config

log = logging.getLogger("webui")

# Sections/keys the form tab shows: (section, key, kind, label)
FORM_FIELDS: list[tuple[str, str, str, str]] = [
    ("discord", "require_mention", "bool", "Require @mention in guild channels"),
    ("discord", "auto_thread", "bool", "Auto-create thread on mention"),
    ("discord", "message_content_intent", "bool", "Message content intent"),
    ("discord", "max_image_mb", "int", "Max image size (MB)"),
    ("discord", "max_images", "int", "Max images per message"),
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
    ("identity", "system_file", "str", "SYSTEM.md path"),
    ("identity", "soul_file", "str", "SOUL.md path"),
    ("memory", "enabled", "bool", "Long-term memory"),
    ("memory", "file", "str", "Memory file (in workspace)"),
    ("memory", "max_prompt_chars", "int", "Memory prompt chars"),
    ("sessions", "enabled", "bool", "Session persistence"),
    ("sessions", "dir", "str", "Sessions dir"),
    ("stats", "enabled", "bool", "Usage stats"),
    ("stats", "dir", "str", "Stats dir"),
    ("history", "enabled", "bool", "History log (/search)"),
    ("history", "db", "str", "History SQLite path"),
    ("compression", "enabled", "bool", "Auto-compaction"),
    ("compression", "threshold", "float", "Compaction threshold (of context)"),
    ("compression", "context_length", "int", "Context window (tokens)"),
    ("compression", "protect_last_n", "int", "Messages kept verbatim"),
    ("compression", "max_summary_input_chars", "int", "Summarizer input cap (chars)"),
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
<title>discord-agent-bot — config</title>
<link rel="stylesheet" href="https://unpkg.com/@knadh/oat/oat.min.css">
<script src="https://unpkg.com/@knadh/oat/oat.min.js" defer></script>
<style>
  main { max-width: 860px; margin: 0 auto; padding: 1rem; }
  section[data-tab] { display: none; }
  section[data-tab].active { display: block; }
  nav button { margin-right: .25rem; }
  form.grid label { display: block; margin-bottom: .6rem; }
  #raw { min-height: 55vh; font-family: ui-monospace, monospace; }
  #msg { min-height: 1.5rem; }
  details { margin-bottom: 1rem; }
</style>
</head>
<body>
<main>
  <hgroup>
    <h2>discord-agent-bot</h2>
    <p>config editor — form &amp; raw. Most changes need <b>Reload</b> (or restart) to apply.</p>
  </hgroup>
  <nav>
    <button data-tab="form" class="active">Form</button>
    <button data-tab="raw">Raw</button>
    <button data-tab="info">Info</button>
  </nav>
  <p id="msg" role="alert"></p>

  <section data-tab="form" class="active">
    <form id="frm" class="grid"></form>
    <button id="save-form">Save form</button>
    <button id="reload" class="outline">Reload bot (config/skills/MCP)</button>
  </section>

  <section data-tab="raw">
    <textarea id="raw" spellcheck="false"></textarea>
    <button id="save-raw">Save raw</button>
    <button id="reload2" class="outline">Reload bot</button>
    <p><small>Raw saves replace the whole file; YAML is validated before writing.</small></p>
  </section>

  <section data-tab="info">
    <dl id="info"><dt>loading…</dt></dl>
  </section>
</main>
<script>
const $ = q => document.querySelector(q);
let TOKEN = localStorage.getItem('webui_token') || '';
const SCHEMA = __FORM_FIELDS__;
let VALUES = {};

function setMsg(text, ok) {
  const el = $('#msg');
  el.textContent = text;
  el.className = ok ? 'success' : 'error';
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

function inputFor(sec, key, kind, val) {
  const name = sec + '.' + key;
  if (kind === 'bool') {
    return `<label><input type="checkbox" name="${name}" ${val ? 'checked' : ''}> ${key} <small>(${sec})</small></label>`;
  }
  if (kind === 'int') return `<label>${key} <small>(${sec})</small> <input type="number" step="1" name="${name}" value="${val === null || val === undefined ? '' : val}"></label>`;
  if (kind === 'float' || kind === 'int?') return `<label>${key} <small>(${sec})</small> <input type="number" step="any" name="${name}" value="${val === null || val === undefined ? '' : val}"></label>`;
  if (kind === 'float?') return `<label>${key} <small>(${sec})</small> <input type="number" step="any" name="${name}" value="${val === null || val === undefined ? '' : val}"></label>`;
  return `<label>${key} <small>(${sec})</small> <input type="text" name="${name}" value="${val === null || val === undefined ? '' : String(val).replaceAll('"', '&quot;')}"></label>`;
}

function renderForm() {
  $('#frm').innerHTML = SCHEMA.map(([sec, key, kind, label]) => {
    const val = (VALUES[sec] || {})[key];
    return inputFor(sec, key, kind, val);
  }).join('');
}

function collectForm() {
  const values = {};
  for (const [sec, key, kind] of SCHEMA) {
    const name = sec + '.' + key;
    const el = document.querySelector(`[name="${CSS.escape(name)}"]`);
    let v;
    if (kind === 'bool') v = el.checked;
    else if (kind === 'int') v = parseInt(el.value, 10);
    else if (kind === 'float' || kind === 'float?') v = el.value === '' ? null : parseFloat(el.value);
    else if (kind === 'int?') v = el.value === '' ? null : parseInt(el.value, 10);
    else v = el.value;
    (values[sec] = values[sec] || {})[key] = v;
  }
  return values;
}

document.querySelectorAll('nav button').forEach(b => b.addEventListener('click', () => {
  document.querySelectorAll('nav button').forEach(x => x.classList.toggle('active', x === b));
  document.querySelectorAll('section[data-tab]').forEach(s =>
    s.classList.toggle('active', s.dataset.tab === b.dataset.tab));
  if (b.dataset.tab === 'info') loadInfo();
}));

$('#save-form').addEventListener('click', async () => {
  try {
    await api('/api/config/form', {method: 'POST', body: JSON.stringify({values: collectForm()})});
    setMsg('saved ✅ — use Reload bot to apply', true);
  } catch (e) { setMsg('save failed: ' + e.message, false); }
});
$('#save-raw').addEventListener('click', async () => {
  try {
    await api('/api/config', {method: 'POST', body: JSON.stringify({raw: $('#raw').value})});
    setMsg('saved ✅ — use Reload bot to apply', true);
    await loadConfig();
  } catch (e) { setMsg('save failed: ' + e.message, false); }
});
$('#reload').addEventListener('click', doReload);
$('#reload2').addEventListener('click', doReload);
async function doReload() {
  try {
    const j = await api('/api/reload', {method: 'POST'});
    setMsg(j.summary, true);
  } catch (e) { setMsg('reload failed: ' + e.message, false); }
}

async function loadConfig() {
  const j = await api('/api/config');
  VALUES = j.values;
  $('#raw').value = j.raw;
  renderForm();
}
async function loadInfo() {
  const j = await api('/api/status');
  $('#info').innerHTML = Object.entries(j).map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('');
}
loadConfig().catch(e => setMsg('load failed: ' + e.message, false));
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
            # the page itself stays open so the browser can prompt for the token;
            # every /api call must present it
            if token and request.path != "/" and request.headers.get("X-Auth") != token:
                return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)

        app = web.Application(middlewares=[auth])
        app.router.add_get("/", self._page)
        app.router.add_get("/api/config", self._get_config)
        app.router.add_post("/api/config", self._save_raw)
        app.router.add_post("/api/config/form", self._save_form)
        app.router.add_post("/api/reload", self._reload)
        app.router.add_get("/api/status", self._status)
        return app

    async def _page(self, request: web.Request) -> web.Response:
        fields = [[s, k, kind] for s, k, kind, _ in FORM_FIELDS]
        html = PAGE.replace("__FORM_FIELDS__", str(fields))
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
        stats = g.agent.stats
        info = {
            "model": cfg.llm.model,
            "llm": cfg.llm.base_url,
            "tools": len(g.registry.tools),
            "mcp servers": len(cfg.mcp_servers),
            "webui": f"http://{cfg.webui.host}:{cfg.webui.port}",
        }
        if stats is not None:
            info["uptime"] = stats.uptime()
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
