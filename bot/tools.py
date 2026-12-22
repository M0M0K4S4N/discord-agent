"""Tool registry: built-in tools + skill loader + bridged MCP tools, all as OpenAI function schemas."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from contextvars import ContextVar
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable
from urllib.parse import unquote, urlparse

import httpx

from .config import Config
from .dashboard import (ACCENTS, WIDGET_TYPES, Dashboard, _dash_delete,
                        _dash_get, _dash_notify, _dash_place, _dash_preview,
                        _dash_put, _dash_widgets)
from .knowledge import KnowledgeStore
from .mcp_bridge import MCPManager
from .reminders import Reminders
from .secrets import SECRET_NAME_RE, SecretStore
from .skills import SkillRegistry
from .text_files import replace_text

if TYPE_CHECKING:
    from .plugins import PluginManager

UA = "Mozilla/5.0 (compatible; discord-agent-bot/0.1)"


@dataclass
class ToolContext:
    cfg: Config
    workspace: Path
    skills: SkillRegistry
    mcp: MCPManager
    reminders: Reminders | None = None  # None = reminders disabled
    plugins: PluginManager | None = None  # None = plugins disabled; manager drives add/remove
    knowledge: KnowledgeStore | None = None  # None = knowledge base disabled
    dashboard: "Dashboard | None" = None  # None = agent dashboard disabled
    # wired by main.py -> gateway.send_file_to_channel: (channel_id, path, caption) -> (ok, detail)
    send_files: Callable[[str, Path, str], Awaitable[tuple[bool, str]]] | None = None
    secrets: "SecretStore | None" = None  # template for isolated per-turn secret stores
    # wired by main.py -> gateway.ask_user_secret:
    # (channel_id, name, prompt, asker_id) -> (ok, detail); the value goes straight
    # into the SecretStore, never through here
    # wired by main.py -> gateway.request_approval when tools.approve_tools is
    # non-empty: (channel_id, tool_name, args_brief, asker_id) -> True if the
    # user pressed approve; the tool is NOT run before this returns True
    approve: Callable[[str, str, str, str | None], Awaitable[bool]] | None = None
    ask_secret: Callable[[str, str, str, str | None], Awaitable[tuple[bool, str]]] | None = None
    # wired by main.py -> gateway.ask_user_question:
    # (channel_id, question, choices, asker_id) -> (ok, detail); the answer is
    # PUBLIC to the agent (unlike ask_secret) and comes back in `detail`
    ask_user: Callable[[str, str, list[str], str | None], Awaitable[tuple[bool, str]]] | None = None
    memory_notice: Callable[[str], Awaitable[None]] | None = None
    plugin_notice: Callable[[str, str, str], Awaitable[bool]] | None = None


@dataclass(frozen=True)
class ToolSession:
    """Per-run channel context so tools can act on the current conversation."""
    session_key: str
    user_id: str | None = None
    secrets: SecretStore | None = None


_TOOL_SESSION: ContextVar[ToolSession | None] = ContextVar("tool_session", default=None)
log = logging.getLogger("tools")


def set_tool_session(session: ToolSession):
    """Scope the current async task's tool calls to a channel (returns a token)."""
    return _TOOL_SESSION.set(session)


def reset_tool_session(token) -> None:
    _TOOL_SESSION.reset(token)


def current_tool_session() -> ToolSession | None:
    return _TOOL_SESSION.get()


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[str]]
    admin_only: bool = False


# ---------- built-in implementations ----------

class _TextExtract(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
             "pre", "table", "title", "section", "article", "header", "footer"}
    SKIP = {"script", "style", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtract()
    try:
        p.feed(html)
    except Exception:
        return html
    text = "".join(p.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


async def _web_fetch(ctx: ToolContext, url: str, max_chars: int = 12000) -> str:
    if urlparse(url).scheme not in ("http", "https"):
        return "ERROR: only http(s) URLs are supported"
    async with httpx.AsyncClient(follow_redirects=True, timeout=20, headers={"User-Agent": UA}) as client:
        resp = await client.get(url)
        resp.raise_for_status()
    ctype = resp.headers.get("content-type", "")
    text = html_to_text(resp.text) if "html" in ctype else resp.text
    return text[:max_chars]


async def _web_search(ctx: ToolContext, query: str, max_results: int = 8) -> str:
    async with httpx.AsyncClient(follow_redirects=True, timeout=20, headers={"User-Agent": UA}) as client:
        resp = await client.get("https://lite.duckduckgo.com/lite/", params={"q": query})
        resp.raise_for_status()
    results: list[str] = []
    for m in re.finditer(r'<a[^>]+href="[^"]*uddg=([^&"]+)[^"]*"[^>]*>(.*?)</a>', resp.text):
        url = unquote(m.group(1))
        title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if url.startswith("http") and title:
            results.append(f"- {title} — {url}")
        if len(results) >= max_results:
            break
    return "\n".join(results) or "no results (the search engine may be rate-limiting)"


def _jailed(ctx: ToolContext, path: str) -> Path:
    root = ctx.workspace.resolve()
    p = (root / path).resolve()
    if not p.is_relative_to(root):
        raise ValueError(f"path escapes workspace: {path}")
    return p


async def _read_file(ctx: ToolContext, path: str, offset: int = 1, limit: int = 400) -> str:
    p = _jailed(ctx, path)
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(0, offset - 1)
    chunk = lines[start:start + limit]
    if not chunk:
        return "(empty range)"
    return "\n".join(f"{start + i + 1}|{line}" for i, line in enumerate(chunk))


async def _write_file(ctx: ToolContext, path: str, content: str) -> str:
    p = _jailed(ctx, path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {p.name}"


async def _list_files(ctx: ToolContext, path: str = ".") -> str:
    p = _jailed(ctx, path)
    if not p.exists():
        return f"no such path: {path}"
    entries = sorted(p.iterdir())
    if not entries:
        return "(empty)"
    return "\n".join(f"{e.name + '/' if e.is_dir() else e.name}" for e in entries)


async def _run_shell(ctx: ToolContext, command: str, timeout_s: int = 60, workdir: str = ".") -> str:
    cwd = _jailed(ctx, workdir)
    spawn = asyncio.create_task(asyncio.create_subprocess_shell(
        command, cwd=cwd, start_new_session=(os.name == "posix"),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    ))
    try:
        proc = await asyncio.shield(spawn)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            proc = await spawn  # acquire the process handle even if cancelled during spawn
        except OSError:
            raise exc from None
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        # Reap the direct child and drain pipes unless a detached process holds them.
        try:
            await asyncio.wait_for(proc.communicate(), 1.0)
        except TimeoutError:
            pass
        raise
    text = out.decode("utf-8", errors="replace")
    return f"exit={proc.returncode}\n{text[:12000]}"


async def _read_skill(ctx: ToolContext, name: str) -> str:
    body = ctx.skills.get(name)
    return body or f"no skill named '{name}' — pick one from the skill list in your system prompt"


async def _send_file(ctx: ToolContext, path: str, caption: str = "") -> str:
    if ctx.send_files is None:
        return "ERROR: file sending is not wired up (gateway offline or send_file disabled)"
    sess = current_tool_session()
    if sess is None:
        return "ERROR: cannot determine the current channel"
    try:
        p = _jailed(ctx, path)
    except ValueError as e:
        return f"ERROR: {e}"
    if not p.is_file():
        return f"ERROR: no such file: {path}"
    try:
        ok, detail = await ctx.send_files(sess.session_key, p, str(caption)[:1800])
    except TimeoutError:
        raise
    except Exception as e:
        return f"ERROR: send failed: {type(e).__name__}: {e}"
    if not ok:
        return f"ERROR: could not send {p.name} ({detail})"
    return f"sent {p.name} ({p.stat().st_size} bytes) to the channel"


def _brief_args(args: dict) -> str:
    """Short single-line rendering of tool args for the approval prompt."""
    try:
        text = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(args)
    return text[:200]


async def _ask_secret(ctx: ToolContext, name: str, prompt: str) -> str:
    """Ask the user for a secret via a private Discord popup (gateway hook)."""
    name = str(name).strip()
    if not SECRET_NAME_RE.fullmatch(name):
        return "ERROR: secret name must be 1-40 chars of letters/digits/._-"
    if ctx.ask_secret is None:
        return "ERROR: secret prompting is not wired up (gateway offline or ask_secret disabled)"
    sess = current_tool_session()
    if sess is None:
        return "ERROR: cannot determine the current channel"
    try:
        ok, detail = await ctx.ask_secret(sess.session_key, name, str(prompt)[:500], sess.user_id)
    except Exception as e:
        return f"ERROR: prompt failed: {type(e).__name__}: {e}"
    if not ok:
        return f"ERROR: {detail}"
    return (f'secret "{name}" received and stored (the value is hidden from you). '
            f"To use it, pass {{{{secret:{name}}}}} as the tool argument where the "
            "secret is needed — it is consumed by that one call. Never ask the "
            "user to type the value in chat.")


async def _ask_user(ctx: ToolContext, question: str, choices: list[str] | None = None) -> str:
    """Ask the user an open question mid-task via Discord buttons or a modal."""
    question = str(question).strip()
    if not question:
        return "ERROR: question must not be empty"
    choices = [str(c).strip() for c in (choices or []) if str(c).strip()]
    if len(choices) > 5:
        return "ERROR: at most 5 choices are supported"
    if ctx.ask_user is None:
        return "ERROR: ask_user is not wired up (gateway offline or ask_user disabled)"
    sess = current_tool_session()
    if sess is None:
        return "ERROR: cannot determine the current channel"
    try:
        ok, detail = await ctx.ask_user(sess.session_key, question, choices, sess.user_id)
    except Exception as e:
        return f"ERROR: ask_user failed: {type(e).__name__}: {e}"
    if not ok:
        return f"ERROR: {detail}"
    return f"user answered: {detail}"


# ---------- long-term memory ----------

def _memory_path(ctx: ToolContext) -> Path:
    return ctx.workspace / ctx.cfg.memory.file


async def _memory_read(ctx: ToolContext) -> str:
    p = _memory_path(ctx)
    if not p.exists():
        return "(memory is empty — nothing saved yet)"
    return p.read_text(encoding="utf-8", errors="replace")[:20000]


async def _memory_write(ctx: ToolContext, content: str) -> str:
    p = _memory_path(ctx)
    try:
        old = p.read_bytes()
    except FileNotFoundError:
        old = None
    if old == content.encode("utf-8"):
        return "memory unchanged"
    replace_text(p, content)
    sess = current_tool_session()
    if sess is not None and ctx.memory_notice is not None:
        await ctx.memory_notice(sess.session_key)
    return f"memory saved ({len(content)} chars)"


# ---------- reminders ----------

async def _remind(ctx: ToolContext, text: str, due=None, channel_id: str | None = None,
                  repeat: str = "once", at: str | None = None, days=None,
                  every_minutes: int | None = None, action: str = "say") -> str:
    store = ctx.reminders
    if store is None:
        return "ERROR: reminders are disabled (reminders.enabled)"
    sess = current_tool_session()
    raw = str(channel_id or "")
    digits = re.sub(r"\D", "", raw)  # tolerate "<#123>", "channel 123"; reject words like "this"
    ch = digits or (sess.session_key if sess else "")
    if not ch:
        return "ERROR: cannot determine the channel — pass the numeric channel id or omit channel_id"
    kind = (repeat or "once").strip().lower()
    due_ts = None
    if due not in (None, ""):
        try:
            due_ts = store.parse_due(due)
        except ValueError as e:
            return f"ERROR: bad 'due' ({e})"
    elif kind == "once":
        return "ERROR: 'due' is required unless repeat is daily/weekly/interval"
    rule: dict = {}
    if kind in ("daily", "weekly"):
        if not at:
            return f"ERROR: repeat '{kind}' needs 'at' = HH:MM (server timezone)"
        rule["at"] = str(at)
        if kind == "weekly":
            if days in (None, "", []):
                return "ERROR: repeat 'weekly' needs 'days' = [0..6], Mon=0"
            rule["days"] = days if isinstance(days, list) else [
                int(d) for d in re.findall(r"\d", str(days))]
    elif kind == "interval":
        if not every_minutes:
            return "ERROR: repeat 'interval' needs 'every_minutes'"
        rule["every_min"] = int(every_minutes)
    try:
        r = store.add(ch, str(text), due_ts, user_id=sess.user_id if sess else None,
                      kind=kind, rule=rule, action=str(action or "say"))
    except ValueError as e:
        return f"ERROR: {e}"
    every = "" if r.kind == "once" else f" ({_rule_text(r)})"
    dash = getattr(ctx, "dashboard", None)
    if dash is not None:
        await dash.push_schedules()  # the dashboard list is a live view
    return (f"scheduled reminder #{r.id} — next <t:{int(r.due)}:R> (unix {int(r.due)}){every} "
            f"in channel {r.channel_id} as {r.action}")


def _rule_text(r) -> str:
    import json
    try:
        rule = json.loads(r.rule or "{}")
    except Exception:
        rule = {}
    if r.kind == "interval":
        return f"every {rule.get('every_min')}m"
    if r.kind == "weekly":
        names = "Mon Tue Wed Thu Fri Sat Sun".split()
        return f"{','.join(names[d] for d in rule.get('days', []))} at {rule.get('at')}"
    if r.kind == "daily":
        return f"daily at {rule.get('at')}"
    return "once"


async def _remind_list(ctx: ToolContext) -> str:
    if ctx.reminders is None:
        return "ERROR: reminders are disabled (reminders.enabled)"
    items = ctx.reminders.pending()
    if not items:
        return "(no pending reminders)"
    lines = []
    for r in items:
        state = "" if r.enabled else " [paused]"
        extra = f" · {_rule_text(r)} · {r.action} · fired {r.fires}x" if r.kind != "once" else ""
        lines.append(f"#{r.id} — next <t:{int(r.due)}:R> (unix {int(r.due)}){extra}{state}: {r.text}")
    return "\n".join(lines)


async def _remind_cancel(ctx: ToolContext, id: str) -> str:
    if ctx.reminders is None:
        return "ERROR: reminders are disabled (reminders.enabled)"
    ok = ctx.reminders.cancel(str(id))
    dash = getattr(ctx, "dashboard", None)
    if ok and dash is not None:
        await dash.push_schedules()
    return (f"cancelled reminder #{id}" if ok else f"no pending reminder #{id} (use remind_list)")


# ---------- knowledge ----------

async def _kb_add(ctx: ToolContext, title: str, content: str, tags: str = "",
                  source: str = "") -> str:
    if ctx.knowledge is None:
        return "ERROR: knowledge base is disabled (knowledge.enabled)"
    doc_id = ctx.knowledge.add(str(title), str(content), source=str(source or ""), tags=str(tags or ""))
    return f"stored as doc {doc_id} ({ctx.knowledge.count()} docs total)"


async def _kb_search(ctx: ToolContext, query: str, limit: int | None = None) -> str:
    if ctx.knowledge is None:
        return "ERROR: knowledge base is disabled (knowledge.enabled)"
    n = int(limit or ctx.cfg.knowledge.search_limit)
    rows = ctx.knowledge.search(str(query), limit=n)
    if not rows:
        return f"no docs match '{query}' (try different words; kb_list shows recent docs)"
    out = []
    for r in rows:
        src = f" — {r['source']}" if r["source"] else ""
        out.append(f"[{r['id']}] {r['title']}{src}\n    {r['snippet']}")
    return "\n".join(out) + "\nUse kb_get(id) for the full text."


async def _kb_get(ctx: ToolContext, id: str) -> str:
    if ctx.knowledge is None:
        return "ERROR: knowledge base is disabled (knowledge.enabled)"
    doc = ctx.knowledge.get(id)
    if doc is None:
        return f"no doc with id {id} (use kb_search or kb_list)"
    head = f"#{doc['id']} {doc['title']}"
    if doc["source"]:
        head += f" (source: {doc['source']})"
    if doc["tags"]:
        head += f" [tags: {doc['tags']}]"
    return f"{head}\n\n{doc['content']}"


async def _kb_list(ctx: ToolContext, limit: int = 20) -> str:
    if ctx.knowledge is None:
        return "ERROR: knowledge base is disabled (knowledge.enabled)"
    rows = ctx.knowledge.list(limit=int(limit))
    if not rows:
        return "(knowledge base is empty)"
    return "\n".join(
        f"[{r['id']}] {r['title']} — {r['chars']} chars, updated {r['updated_at'][:10]}"
        + (f", tags: {r['tags']}" if r["tags"] else "")
        for r in rows)


async def _kb_delete(ctx: ToolContext, id: str) -> str:
    if ctx.knowledge is None:
        return "ERROR: knowledge base is disabled (knowledge.enabled)"
    return f"deleted doc {id}" if ctx.knowledge.delete(id) else f"no doc with id {id}"


# ---------- plugins ----------

async def _plugin_create(ctx: ToolContext, name: str, files: dict, notify_admin: bool = False) -> str:
    if ctx.plugins is None:
        return "ERROR: plugins are disabled (plugins.enabled)"
    result = ctx.plugins.create(str(name), files or {})
    if not result.startswith("plugin '") or notify_admin is not True:
        return result
    return result + "\n" + await _plugin_request_approval(ctx, name)


async def _plugin_request_approval(ctx: ToolContext, name: str) -> str:
    revision = ctx.plugins.pending_revision(str(name)) if ctx.plugins is not None else None
    if revision is None:
        return "ERROR: no pending plugin revision"
    sess = current_tool_session()
    try:
        if sess is not None and ctx.plugin_notice is not None:
            async with asyncio.timeout(3):
                if await ctx.plugin_notice(sess.session_key, name, revision):
                    return f"Admins tagged in this conversation for revision {revision}."
    except Exception:
        log.warning("Could not deliver plugin approval notice")
    return "Could not tag admins; ask an admin to review the saved revision."


async def _plugin_list(ctx: ToolContext) -> str:
    if ctx.plugins is None:
        return "ERROR: plugins are disabled (plugins.enabled)"
    return ctx.plugins.list()


async def _plugin_read(ctx: ToolContext, name: str, path: str = ".", revision: str = "") -> str:
    if ctx.plugins is None:
        return "ERROR: plugins are disabled (plugins.enabled)"
    return ctx.plugins.read(str(name), str(path), str(revision), draft=True)


async def _plugin_reload(ctx: ToolContext, name: str = "") -> str:
    if ctx.plugins is None:
        return "ERROR: plugins are disabled (plugins.enabled)"
    return ctx.plugins.reload(str(name)) if name else ctx.plugins.reload_all()


async def _plugin_delete(ctx: ToolContext, name: str) -> str:
    if ctx.plugins is None:
        return "ERROR: plugins are disabled (plugins.enabled)"
    return ctx.plugins.delete(str(name))


# ---------- registry ----------

_OBJ_SCHEMA = {"type": "object", "properties": {}}


class ToolRegistry:
    """Assembled from live objects (skills / mcp manager / config flags); rebuild() refreshes in place."""

    def __init__(self, ctx: ToolContext):
        self.ctx = ctx
        self.tools: list[Tool] = []

    def rebuild(self) -> None:
        self.tools = []
        t = self.ctx.cfg.tools
        m = self.ctx.cfg.memory
        if m.enabled:
            self._add(Tool("memory_read", "Read your long-term memory file (durable facts, shared across all conversations)",
                           {"type": "object", "properties": {}, "additionalProperties": False},
                           _memory_read))
            self._add(Tool("memory_write", "Overwrite your long-term memory file. Read it first, then write the FULL updated content.",
                           {"type": "object",
                            "properties": {"content": {"type": "string"}},
                            "required": ["content"], "additionalProperties": False},
                           _memory_write))
        self._add(Tool("read_skill", "Load the full instructions of an installed skill by name",
                       {"type": "object",
                        "properties": {"name": {"type": "string", "description": "skill name"}},
                        "required": ["name"], "additionalProperties": False},
                       _read_skill))
        if t.web_fetch:
            self._add(Tool("web_fetch", "Fetch an http(s) URL and return its text content",
                           {"type": "object",
                            "properties": {"url": {"type": "string"},
                                           "max_chars": {"type": "integer", "default": 12000}},
                            "required": ["url"], "additionalProperties": False},
                           _web_fetch))
        if t.web_search:
            self._add(Tool("web_search", "Search the web (DuckDuckGo) and return title+URL results",
                           {"type": "object",
                            "properties": {"query": {"type": "string"},
                                           "max_results": {"type": "integer", "default": 8}},
                            "required": ["query"], "additionalProperties": False},
                           _web_search))
        if t.files:
            self._add(Tool("read_file", "Read a text file inside the workspace (1-indexed lines)",
                           {"type": "object",
                            "properties": {"path": {"type": "string"},
                                           "offset": {"type": "integer", "default": 1},
                                           "limit": {"type": "integer", "default": 400}},
                            "required": ["path"], "additionalProperties": False},
                           _read_file))
            self._add(Tool("write_file", "Create/overwrite a text file inside the workspace",
                           {"type": "object",
                            "properties": {"path": {"type": "string"},
                                           "content": {"type": "string"}},
                            "required": ["path", "content"], "additionalProperties": False},
                           _write_file))
            self._add(Tool("list_files", "List files/folders inside the workspace",
                           {"type": "object",
                            "properties": {"path": {"type": "string", "default": "."}},
                            "additionalProperties": False},
                           _list_files))
        if t.shell:
            self._add(Tool("run_shell", "Run a shell command inside the workspace (admin only)",
                           {"type": "object",
                            "properties": {"command": {"type": "string"},
                                           "timeout_s": {"type": "integer", "default": 60},
                                           "workdir": {"type": "string", "default": "."}},
                            "required": ["command"], "additionalProperties": False},
                           _run_shell, admin_only=True))
        if t.send_file:
            self._add(Tool(
                "send_file",
                "Send a file from the workspace to the current channel as a Discord "
                "attachment — images render inline. Use it to show the user a screenshot "
                "(e.g. one you took with a browser tool) or a file you generated.",
                {"type": "object",
                 "properties": {
                     "path": {"type": "string",
                              "description": "file path inside the workspace (e.g. mcp_images/…png)"},
                     "caption": {"type": "string",
                                 "description": "optional text posted with the file"}},
                 "required": ["path"], "additionalProperties": False},
                _send_file))
        if t.ask_secret:
            self._add(Tool(
                "ask_secret",
                "Ask the user for a secret (password, API key, token) through a "
                "private Discord popup. The value is stored out-of-band: you never "
                "see it. Where a tool needs the secret, pass {{secret:<name>}} as "
                "the argument value — it is substituted at dispatch time and "
                "consumed by that single call.",
                {"type": "object",
                 "properties": {
                     "name": {"type": "string",
                              "description": "short key to reference it later (e.g. github_token)"},
                     "prompt": {"type": "string",
                                "description": "what you need, e.g. 'the GitHub API token'"}},
                 "required": ["name", "prompt"], "additionalProperties": False},
                _ask_secret))
        if t.ask_user:
            self._add(Tool(
                "ask_user",
                "Ask the user a question mid-task through Discord buttons or a popup "
                "form, then continue with their answer. Use it whenever a decision "
                "or missing detail blocks you. Give 2-5 short `choices` when the "
                "options are known; omit them for a free-text answer. The answer "
                "comes back as normal text in the tool result.",
                {"type": "object",
                 "properties": {
                     "question": {"type": "string",
                                  "description": "what you need to know"},
                     "choices": {"type": "array", "items": {"type": "string"},
                                 "maxItems": 5,
                                 "description": "2-5 button labels, e.g. ['approve', 'reject']; omit for free text"}},
                 "required": ["question"], "additionalProperties": False},
                _ask_user))
        if self.ctx.cfg.reminders.enabled and self.ctx.reminders is not None:
            self._add(Tool(
                "remind",
                "Schedule something that fires later in a channel: a one-off reminder, a "
                "recurring one (daily / weekly / every N minutes), or a scheduled agent "
                "task. 'due' = unix seconds or ISO 8601 datetime; omit it when repeat is "
                "daily/weekly/interval. Recurring items are rescheduled after each fire "
                "and never replay missed runs.",
                {"type": "object",
                 "properties": {
                     "text": {"type": "string",
                              "description": "message to post, or the prompt when action='agent'"},
                     "due": {"type": ["string", "number"],
                             "description": "ISO 8601 datetime or unix seconds (required for repeat='once')"},
                     "channel_id": {"type": "string",
                                    "description": "numeric Discord channel id; OMIT to use the current channel"},
                     "repeat": {"type": "string", "enum": ["once", "daily", "weekly", "interval"],
                                "default": "once", "description": "recurrence kind"},
                     "at": {"type": "string",
                            "description": "HH:MM (24h, server timezone) for repeat=daily/weekly"},
                     "days": {"type": "array", "items": {"type": "integer"},
                              "description": "for repeat=weekly: 0=Mon … 6=Sun"},
                     "every_minutes": {"type": "integer",
                                       "description": "for repeat=interval"},
                     "action": {"type": "string", "enum": ["say", "agent"], "default": "say",
                                "description": "'say' posts the text; 'agent' runs one agent turn "
                                               "with the text as prompt and posts the answer"}},
                 "required": ["text"], "additionalProperties": False},
                _remind))
            self._add(Tool(
                "remind_list",
                "List every scheduled item: one-off reminders, recurring schedules and "
                "scheduled agent tasks (id, next fire, rule, action, pause state)",
                {"type": "object", "properties": {}, "additionalProperties": False},
                _remind_list))
            self._add(Tool(
                "remind_cancel",
                "Cancel (delete) a scheduled item — one-off reminder or recurring schedule",
                {"type": "object",
                 "properties": {"id": {"type": "string", "description": "reminder id"}},
                 "required": ["id"], "additionalProperties": False},
                _remind_cancel))
        if self.ctx.cfg.knowledge.enabled and self.ctx.knowledge is not None:
            self._add(Tool(
                "kb_search",
                "Search the knowledge base (shared reference docs). Use it before "
                "answering factual questions about the server, project, or notes.",
                {"type": "object",
                 "properties": {"query": {"type": "string", "description": "words to look for"},
                                "limit": {"type": "integer",
                                          "description": "max results (default from config)"}},
                 "required": ["query"], "additionalProperties": False},
                _kb_search))
            self._add(Tool(
                "kb_get", "Read one knowledge doc in full by id",
                {"type": "object",
                 "properties": {"id": {"type": "string", "description": "doc id"}},
                 "required": ["id"], "additionalProperties": False},
                _kb_get))
            self._add(Tool(
                "kb_add",
                "Store a new knowledge doc (or update one with the same source). "
                "Use it when the user shares reference info worth keeping.",
                {"type": "object",
                 "properties": {"title": {"type": "string", "description": "short title"},
                                "content": {"type": "string",
                                            "description": "full text (markdown ok)"},
                                "tags": {"type": "string",
                                         "description": "space-separated tags"},
                                "source": {"type": "string",
                                           "description": "stable key (url or path); same key = update"}},
                 "required": ["title", "content"], "additionalProperties": False},
                _kb_add))
            self._add(Tool(
                "kb_list", "List recent knowledge docs (id, title, size)",
                {"type": "object",
                 "properties": {"limit": {"type": "integer", "default": 20}},
                 "additionalProperties": False},
                _kb_list))
            self._add(Tool(
                "kb_delete", "Delete a knowledge doc by id (admin only)",
                {"type": "object",
                 "properties": {"id": {"type": "string", "description": "doc id"}},
                 "required": ["id"], "additionalProperties": False},
                _kb_delete, admin_only=True))
        if self.ctx.cfg.plugins.enabled and self.ctx.plugins is not None:
            self._add(Tool(
                "plugin_create",
                "Save a new or edited plugin as a revision. No new code runs until "
                "a Discord admin approves its exact revision. The current approved "
                "version keeps running. Read the 'plugins' skill and hello template first. "
                "Set notify_admin only when asked to tag admins in this conversation.",
                {"type": "object",
                 "properties": {"name": {"type": "string",
                                         "description": "plugin name, [a-z][a-z0-9_]"},
                                "files": {"type": "object",
                                          "additionalProperties": {"type": "string"},
                                          "description": "relative path -> full content"},
                                "notify_admin": {"type": "boolean", "default": False}},
                 "required": ["name", "files"], "additionalProperties": False},
                _plugin_create))
            self._add(Tool(
                "plugin_request_approval",
                "Tag configured Discord admins in this conversation for a pending revision. "
                "Use only when the user asks to tag admins.",
                {"type": "object", "properties": {"name": {"type": "string"}},
                 "required": ["name"], "additionalProperties": False},
                _plugin_request_approval))
            self._add(Tool(
                "plugin_read",
                "Read a plugin revision (latest draft by default, otherwise active). "
                "Path '.' lists files; specify a path to read numbered source lines.",
                {"type": "object",
                 "properties": {"name": {"type": "string", "description": "plugin name"},
                                "path": {"type": "string", "default": "."},
                                "revision": {"type": "string", "default": ""}},
                 "required": ["name"], "additionalProperties": False},
                _plugin_read))
            self._add(Tool(
                "plugin_list",
                "List all plugins and their state (loaded / pending approval / error)",
                {"type": "object", "properties": {}, "additionalProperties": False},
                _plugin_list))
            self._add(Tool(
                "plugin_reload",
                "Reload only installed or approved versions, never pending revisions",
                {"type": "object",
                 "properties": {"name": {"type": "string"}},
                 "additionalProperties": False},
                _plugin_reload))
            self._add(Tool(
                "plugin_delete",
                "Unload a plugin and permanently delete its directory. Ask the user "
                "before deleting plugins you did not create.",
                {"type": "object",
                 "properties": {"name": {"type": "string", "description": "plugin name"}},
                 "required": ["name"], "additionalProperties": False},
                _plugin_delete, admin_only=True))
        if self.ctx.cfg.dashboard.enabled and self.ctx.dashboard is not None \
                and getattr(self.ctx.cfg.dashboard, "agent_edit", True):
            self._add(Tool(
                "dash_widgets",
                "List every widget you have built (on the dashboard and in the library) "
                "with its key. Use the key to edit that exact widget.",
                {"type": "object", "properties": {}, "additionalProperties": False},
                _dash_widgets))
            self._add(Tool(
                "dash_get",
                "Read one widget's full definition (type, title, payload, w, accent, live, "
                "placed) before editing it — pass the key the user gave you.",
                {"type": "object",
                 "properties": {"key": {"type": "string",
                                        "description": "widget key, e.g. cpu-load"}},
                 "required": ["key"], "additionalProperties": False},
                _dash_get))
            self._add(Tool(
                "dash_preview",
                "Get a URL that renders one widget alone and live, for the user to look at "
                "before it goes on their dashboard.",
                {"type": "object",
                 "properties": {"key": {"type": "string"}},
                 "required": ["key"], "additionalProperties": False},
                _dash_preview))
            self._add(Tool(
                "dash_place",
                "Show or hide an existing widget on the user's dashboard. Widgets you build "
                "stay in the library until the user (or this tool) puts them on the grid.",
                {"type": "object",
                 "properties": {"key": {"type": "string"},
                                "placed": {"type": "boolean",
                                           "description": "true = show on the dashboard, "
                                                          "false = hide (keep in library)"}},
                 "required": ["key"], "additionalProperties": False},
                _dash_place))
            self._add(Tool(
                "dash_put",
                "Create or update one dashboard widget (upsert by key — same key = update "
                "in place, which is how you refresh a value). Types and payloads: "
                "metric {value,unit,delta,trend}; stats {items:[{label,value,hint}]}; "
                "bars {items:[{label,value}],max?}; line {series:[numbers],labels?}; "
                "table {columns,rows}; list {items:[{title,meta,badge}]}; "
                "progress {items:[{label,value,max}]}; markdown {text}. "
                "Pass `live` (uptime/tokens/resources/activity) instead of a payload that "
                "goes stale: the bot recomputes it every few seconds and pushes changes. "
                "New widgets land in the widget library, not on the dashboard — the user "
                "picks what to show and how wide; pass place=true to put it on the grid now. "
                "Same key = edit in place: always pass the key the user named.",
                {"type": "object",
                 "properties": {
                     "key": {"type": "string",
                             "description": "stable slug, a-z0-9-_ (e.g. cpu-load)"},
                     "type": {"type": "string", "enum": list(WIDGET_TYPES)},
                     "title": {"type": "string"},
                     "subtitle": {"type": "string"},
                     "payload": {"type": "object",
                                 "description": "shape depends on type (see description)"},
                     "w": {"type": "integer", "minimum": 1, "maximum": 12,
                           "description": "width in a 12-column grid (default 4)"},
                     "accent": {"type": "string", "enum": list(ACCENTS)},
                     "live": {"type": "string",
                              "description": "server-computed feed: uptime, tokens, "
                                             "resources, activity — omits the need to "
                                             "refresh the payload yourself"},
                     "place": {"type": "boolean",
                               "description": "put it straight on the dashboard grid; "
                                              "omit to leave it in the library for the "
                                              "user to pick"},
                 },
                 "required": ["key", "type"], "additionalProperties": False},
                _dash_put))
            self._add(Tool(
                "dash_delete",
                "Remove a widget completely — from the dashboard and from the library — by key.",
                {"type": "object",
                 "properties": {"key": {"type": "string"}},
                 "required": ["key"], "additionalProperties": False},
                _dash_delete))
            self._add(Tool(
                "dash_notify",
                "Push a real-time notification to the user's dashboard (toast + alerts "
                "panel). Use it for things worth interrupting for: finished jobs, "
                "thresholds crossed, errors.",
                {"type": "object",
                 "properties": {"title": {"type": "string"},
                                "body": {"type": "string"},
                                "level": {"type": "string",
                                          "enum": ["info", "success", "warn", "error"]}},
                 "required": ["title"], "additionalProperties": False},
                _dash_notify))
        for schema, route in self.ctx.mcp.tool_defs():
            name = schema["function"]["name"]
            server, tool_name = route

            async def handler(ctx: ToolContext, _server=server, _tool=tool_name, **kwargs) -> str:
                return await ctx.mcp.call(_server, _tool, kwargs)

            self._add(Tool(name, schema["function"]["description"],
                           schema["function"]["parameters"], handler))
        if self.ctx.plugins is not None:
            for active in self.ctx.plugins.loaded.values():
                self.add_plugin_tools(active.tools)

    def _add(self, tool: Tool) -> None:
        if any(t.name == tool.name for t in self.tools):
            return
        self.tools.append(tool)

    def add_plugin_tools(self, tools: list[Tool]) -> None:
        """Register tools contributed by a plugin (name collisions refused upstream)."""
        for t in tools:
            self._add(t)

    def remove_plugin_tools(self, tools: list[Tool]) -> None:
        drop = {id(tool) for tool in tools}
        self.tools = [t for t in self.tools if id(t) not in drop]

    def openai_schema(self) -> list[dict]:
        return [{"type": "function",
                 "function": {"name": t.name, "description": t.description,
                              "parameters": t.parameters or _OBJ_SCHEMA}}
                for t in self.tools]

    async def dispatch(self, name: str, args: dict, is_admin: bool) -> str:
        tool = next((t for t in self.tools if t.name == name), None)
        if tool is None:
            return f"ERROR: unknown tool '{name}'"
        if tool.admin_only and not is_admin:
            return "ERROR: this tool is admin-only"
        if not await self._approved(name, args):
            return f"ERROR: user declined or timed out — {name} was NOT executed"
        try:
            return str(await tool.handler(self.ctx, **args))
        except TimeoutError:
            raise  # execution may have had side effects; stop the batch
        except TypeError as e:
            return f"ERROR: bad arguments for {name}: {e}"
        except Exception as e:
            return f"ERROR: {type(e).__name__}: {e}"

    async def _approved(self, name: str, args: dict) -> bool:
        """Per-call approval gate for tools listed in tools.approve_tools.

        No gateway hook or empty list -> always approve (feature off). A listed
        tool without a wired hook is a config mistake -> refuse with ERROR.
        """
        listed = getattr(self.ctx.cfg.tools, "approve_tools", None) or []
        if name not in listed:
            return True
        if self.ctx.approve is None:
            log.warning("tool %s needs approval but gateway hook is missing", name)
            return False
        sess = current_tool_session()
        brief = _brief_args(args)
        try:
            return bool(await self.ctx.approve(
                sess.session_key if sess else "", name, brief,
                sess.user_id if sess else None))
        except Exception as e:
            log.exception("approval hook failed for %s", name)
            return False
