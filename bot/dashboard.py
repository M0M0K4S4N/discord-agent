"""Agent dashboard — a live, self-hosted page the agent can build for the user.

The admin webui edits config.yaml; this is the *other* surface: a cyber-styled
wall of widgets the model fills in from chat ("put a card with today's weather",
"graph the last 7 reminders", "ping me when the build finishes"). Widgets live in
SQLite, every change is broadcast over a WebSocket so open browsers update
without polling, and ``dash_notify`` pushes toast notifications.

No new dependencies: sqlite3 from the stdlib, the WebSocket support that already
ships inside aiohttp (a discord.py dependency), and inline CSS/JS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

log = logging.getLogger("dashboard")

WIDGET_TYPES: tuple[str, ...] = (
    "metric",    # one big number:    {"value": 42, "unit": "%", "delta": "+3", "trend": "up"}
    "stats",     # label/value grid:  {"items": [{"label": "CPU", "value": "12%"}]}
    "bars",      # bar chart:         {"items": [{"label": "Mon", "value": 3}]}
    "line",      # sparkline:         {"series": [1, 4, 2, 8], "labels": ["a", "b"]}
    "table",     # rows of text:      {"columns": ["a", "b"], "rows": [["1", "2"]]}
    "list",      # checklist/feed:    {"items": [{"title": "x", "meta": "10:00", "badge": "new"}]}
    "progress",  # progress bars:     {"items": [{"label": "disk", "value": 62, "max": 100}]}
    "markdown",  # small text block:  {"text": "## heading\\n- point"}
)
ACCENTS: tuple[str, ...] = ("cyan", "magenta", "lime", "amber", "violet")
LEVELS: tuple[str, ...] = ("info", "success", "warn", "error")
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
MAX_TEXT = 400
MAX_ROWS = 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS widgets (
    key TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    subtitle TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    w INTEGER NOT NULL DEFAULT 4,
    pos INTEGER NOT NULL DEFAULT 0,
    accent TEXT NOT NULL DEFAULT 'cyan',
    live TEXT NOT NULL DEFAULT '',
    placed INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    read_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clip(text: Any, limit: int = MAX_TEXT) -> str:
    s = str(text if text is not None else "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _flag(value: Any) -> bool | None:
    """Tri-state boolean for optional flags: None means "the caller said nothing"."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("", "0", "false", "no", "off"):
        return False
    if text in ("1", "true", "yes", "on"):
        return True
    raise ValueError(f"expected a boolean, got {value!r}")


def _num(value: Any, field: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a number")
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number, got {value!r}") from None


def _items(payload: dict, limit: int = MAX_ROWS) -> list:
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError('payload.items must be a non-empty list')
    if len(items) > limit:
        raise ValueError(f"payload.items supports at most {limit} entries")
    return items


def _normalize_payload(kind: str, payload: Any) -> dict:
    """Validate + trim a widget payload; raises ValueError with a fix-it hint."""
    if payload is None:
        payload = {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as e:
            raise ValueError(f"payload is not valid JSON: {e}") from None
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    if kind == "metric":
        return {
            "value": _clip(payload.get("value", "—"), 40),
            "unit": _clip(payload.get("unit", ""), 16),
            "delta": _clip(payload.get("delta", ""), 24),
            "trend": payload.get("trend") if payload.get("trend") in ("up", "down", "flat") else "",
        }

    if kind == "stats":
        out = []
        for i, it in enumerate(_items(payload)):
            if not isinstance(it, dict):
                raise ValueError(f"payload.items[{i}] must be an object")
            out.append({"label": _clip(it.get("label", f"item {i + 1}"), 40),
                        "value": _clip(it.get("value", "—"), 40),
                        "hint": _clip(it.get("hint", ""), 60)})
        return {"items": out}

    if kind == "bars":
        out = []
        for i, it in enumerate(_items(payload)):
            if not isinstance(it, dict):
                raise ValueError(f"payload.items[{i}] must be an object")
            out.append({"label": _clip(it.get("label", str(i + 1)), 24),
                        "value": _num(it.get("value"), f"payload.items[{i}].value")})
        return {"items": out, "max": _num(payload["max"], "payload.max") if payload.get("max") else None}

    if kind == "line":
        series = payload.get("series")
        if not isinstance(series, list) or len(series) < 2:
            raise ValueError("payload.series must be a list of at least 2 numbers")
        if len(series) > 240:
            raise ValueError("payload.series supports at most 240 points")
        clean = [_num(v, f"payload.series[{i}]") for i, v in enumerate(series)]
        labels = payload.get("labels") or []
        if not isinstance(labels, list):
            raise ValueError("payload.labels must be a list of strings")
        return {"series": clean, "labels": [_clip(x, 12) for x in labels[: len(clean)]]}

    if kind == "table":
        cols = payload.get("columns")
        rows = payload.get("rows")
        if not isinstance(cols, list) or not cols:
            raise ValueError("payload.columns must be a non-empty list")
        if len(cols) > 8:
            raise ValueError("payload.columns supports at most 8 columns")
        if not isinstance(rows, list) or not rows:
            raise ValueError("payload.rows must be a non-empty list of lists")
        if len(rows) > MAX_ROWS:
            raise ValueError(f"payload.rows supports at most {MAX_ROWS} rows")
        clean_rows = []
        for i, row in enumerate(rows):
            if not isinstance(row, list):
                raise ValueError(f"payload.rows[{i}] must be a list")
            clean_rows.append([_clip(c, 80) for c in row[: len(cols)]])
        return {"columns": [_clip(c, 40) for c in cols], "rows": clean_rows}

    if kind == "list":
        out = []
        for i, it in enumerate(_items(payload)):
            if isinstance(it, dict):
                out.append({"title": _clip(it.get("title", f"item {i + 1}"), 120),
                            "meta": _clip(it.get("meta", ""), 40),
                            "badge": _clip(it.get("badge", ""), 16)})
            else:
                out.append({"title": _clip(it, 120), "meta": "", "badge": ""})
        return {"items": out}

    if kind == "progress":
        out = []
        for i, it in enumerate(_items(payload)):
            if not isinstance(it, dict):
                raise ValueError(f"payload.items[{i}] must be an object")
            value = _num(it.get("value"), f"payload.items[{i}].value")
            max_v = _num(it.get("max", 100), f"payload.items[{i}].max") or 100.0
            out.append({"label": _clip(it.get("label", f"item {i + 1}"), 40),
                        "value": value, "max": max_v})
        return {"items": out}

    if kind == "markdown":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("payload.text must be a non-empty string")
        return {"text": text[:4000]}

    raise ValueError(f"unknown widget type {kind!r}; valid: {', '.join(WIDGET_TYPES)}")


def normalize_widget(data: dict, *, existing: dict | None = None) -> dict:
    """Merge + validate a widget definition. Unknown keys are ignored."""
    src = {**(existing or {}), **(data or {})}
    kind = str(src.get("type") or (existing or {}).get("type") or "").strip().lower()
    if kind not in WIDGET_TYPES:
        raise ValueError(
            f"unknown widget type {kind!r} — valid: {', '.join(WIDGET_TYPES)} "
            f"(example: type='metric', payload={{'value': 42, 'unit': '%'}})")
    key = str(src.get("key") or "").strip().lower().replace(" ", "-")
    if not KEY_RE.match(key):
        raise ValueError("key must be 1-48 chars of a-z, 0-9, '-' or '_' (example: 'cpu-load')")
    title = _clip(src.get("title") or key.replace("-", " ").title(), 80)
    if not title:
        raise ValueError("title must not be empty")
    w_raw = src.get("w")
    w = 4 if w_raw in (None, "") else int(w_raw)
    if not 1 <= w <= 12:
        raise ValueError("w must be an integer between 1 and 12 (grid columns out of 12)")
    accent = str(src.get("accent") or (existing or {}).get("accent") or "cyan").lower()
    if accent not in ACCENTS:
        raise ValueError(f"accent must be one of: {', '.join(ACCENTS)}")
    pos = int(src.get("pos") or (existing or {}).get("pos") or 0)
    live = str(src.get("live") or (existing or {}).get("live") or "").strip().lower()
    if live and not KEY_RE.match(live):
        raise ValueError("live must be a feed name like 'resources' or 'uptime'")
    return {
        "key": key,
        "type": kind,
        "title": title,
        "subtitle": _clip(src.get("subtitle", ""), 120),
        "payload": _normalize_payload(kind, src.get("payload")),
        "w": w,
        "pos": pos,
        "accent": accent,
        "live": live,
    }


def _row_to_widget(row: sqlite3.Row) -> dict:
    return {
        "key": row["key"],
        "type": row["type"],
        "title": row["title"],
        "subtitle": row["subtitle"],
        "payload": json.loads(row["payload"] or "{}"),
        "w": row["w"],
        "pos": row["pos"],
        "accent": row["accent"],
        "live": row["live"] or None,
        "placed": bool(row["placed"]),
        "updated_at": row["updated_at"],
    }


class DashboardStore:
    """SQLite persistence for widgets + the notification ring buffer."""

    def __init__(self, db_path: str | Path, max_widgets: int = 40,
                 notify_keep: int = 100) -> None:
        self.db_path = Path(db_path)
        self.max_widgets = max_widgets
        self.notify_keep = notify_keep
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first release (idempotent)."""
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(widgets)")}
        if "live" not in have:
            self.conn.execute("ALTER TABLE widgets ADD COLUMN live TEXT NOT NULL DEFAULT ''")
        if "placed" not in have:
            # Everything that existed before the library keeps showing on the grid.
            self.conn.execute(
                "ALTER TABLE widgets ADD COLUMN placed INTEGER NOT NULL DEFAULT 1")
        note_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(notifications)")}
        if "read_at" not in note_cols:
            self.conn.execute(
                "ALTER TABLE notifications ADD COLUMN read_at TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        self.conn.close()

    # ---------- widgets ----------

    def widgets(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM widgets ORDER BY pos ASC, key ASC").fetchall()
        return [_row_to_widget(r) for r in rows]

    def get(self, key: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM widgets WHERE key = ?", (key,)).fetchone()
        return _row_to_widget(row) if row else None

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM widgets").fetchone()[0])

    def save(self, data: dict) -> dict:
        """Insert or update one widget (upsert by key). Returns the stored row."""
        existing = self.get(str(data.get("key") or ""))
        if existing is None and self.count() >= self.max_widgets:
            raise ValueError(
                f"dashboard is full ({self.max_widgets} widgets) — remove one with dash_delete first")
        merged = normalize_widget(data, existing=existing)
        placed = _flag(data.get("placed"))
        if placed is None:
            placed = bool(existing["placed"]) if existing else False  # new = library
        merged["placed"] = placed
        ts = _now()
        if existing is None:
            pos = merged["pos"] or (max((w["pos"] for w in self.widgets()), default=0) + 1)
            merged["pos"] = pos
            self.conn.execute(
                "INSERT INTO widgets (key, type, title, subtitle, payload, w, pos, accent, live,"
                " placed, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (merged["key"], merged["type"], merged["title"], merged["subtitle"],
                 json.dumps(merged["payload"], ensure_ascii=False), merged["w"], pos,
                 merged["accent"], merged["live"], int(placed), ts, ts))
        else:
            self.conn.execute(
                "UPDATE widgets SET type=?, title=?, subtitle=?, payload=?, w=?, pos=?,"
                " accent=?, live=?, placed=?, updated_at=? WHERE key=?",
                (merged["type"], merged["title"], merged["subtitle"],
                 json.dumps(merged["payload"], ensure_ascii=False), merged["w"],
                 merged["pos"], merged["accent"], merged["live"], int(placed), ts,
                 merged["key"]))
        self.conn.commit()
        return self.get(merged["key"]) or {}

    def set_placed(self, key: str, placed: bool) -> dict | None:
        """Show/hide a widget on the grid without touching its definition."""
        self.conn.execute(
            "UPDATE widgets SET placed = ?, updated_at = updated_at WHERE key = ?",
            (1 if placed else 0, str(key).lower()))
        self.conn.commit()
        return self.get(str(key).lower())

    def set_payload(self, key: str, payload: dict) -> dict | None:
        """Replace one widget's payload (used by live feeds). No restyle, no revalidate."""
        self.conn.execute(
            "UPDATE widgets SET payload = ?, updated_at = ? WHERE key = ?",
            (json.dumps(payload, ensure_ascii=False), _now(), str(key).lower()))
        self.conn.commit()
        return self.get(str(key).lower())

    def remove(self, key: str) -> bool:
        cur = self.conn.execute("DELETE FROM widgets WHERE key = ?", (key,))
        self.conn.commit()
        return cur.rowcount > 0

    def clear(self) -> int:
        cur = self.conn.execute("DELETE FROM widgets")
        self.conn.commit()
        return cur.rowcount

    # ---------- notifications ----------

    def notify(self, title: str, body: str = "", level: str = "info") -> dict:
        lvl = str(level or "info").lower()
        if lvl not in LEVELS:
            raise ValueError(f"level must be one of: {', '.join(LEVELS)}")
        if not str(title or "").strip():
            raise ValueError("title is required")
        ts = _now()
        cur = self.conn.execute(
            "INSERT INTO notifications (level, title, body, created_at) VALUES (?, ?, ?, ?)",
            (lvl, _clip(title, 120), _clip(body, 400), ts))
        self.conn.execute(
            "DELETE FROM notifications WHERE id <= (SELECT MAX(id) - ? FROM notifications)",
            (max(1, self.notify_keep),))
        self.conn.commit()
        return {"id": cur.lastrowid, "level": lvl, "title": _clip(title, 120),
                "body": _clip(body, 400), "read_at": "", "created_at": ts}

    def notifications(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def unread(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE read_at = ''").fetchone()
        return int(row[0] if row else 0)

    def mark_read(self) -> int:
        """Mark every unread notification as seen; returns how many changed."""
        cur = self.conn.execute(
            "UPDATE notifications SET read_at = ? WHERE read_at = ''", (_now(),))
        self.conn.commit()
        return cur.rowcount

    def clear_notes(self) -> int:
        cur = self.conn.execute("DELETE FROM notifications")
        self.conn.commit()
        return cur.rowcount


class DashboardHub:
    """Fan-out to every open /dash tab; dead sockets are dropped on failure."""

    def __init__(self) -> None:
        self.clients: set[web.WebSocketResponse] = set()
        self._lock = asyncio.Lock()

    async def add(self, ws: web.WebSocketResponse) -> None:
        async with self._lock:
            self.clients.add(ws)

    async def drop(self, ws: web.WebSocketResponse) -> None:
        async with self._lock:
            self.clients.discard(ws)

    async def broadcast(self, event: dict) -> int:
        if not self.clients:
            return 0
        text = json.dumps(event, ensure_ascii=False)
        dead: list[web.WebSocketResponse] = []
        sent = 0
        for ws in list(self.clients):
            if ws.closed:
                dead.append(ws)
                continue
            try:
                await ws.send_str(text)
                sent += 1
            except Exception:  # connection died between the check and the send
                dead.append(ws)
        for ws in dead:
            await self.drop(ws)
        return sent


@dataclass
class Dashboard:
    """Store + hub + the small mutations the tools and webui both need."""

    cfg: Any
    store: DashboardStore
    hub: DashboardHub
    live_sources: dict[str, Any] = field(default_factory=dict)
    _task: Any = None

    @classmethod
    def open(cls, cfg: Any, db_path: str | Path) -> "Dashboard":
        store = DashboardStore(db_path, cfg.max_widgets, cfg.notify_keep)
        return cls(cfg=cfg, store=store, hub=DashboardHub())

    def close(self) -> None:
        self.stop()
        self.store.close()

    # ---------- live feeds ----------

    def set_live_sources(self, sources: dict[str, Any] | None) -> None:
        """Register the payload builders a widget may name in `live`."""
        self.live_sources = dict(sources or {})

    def feed_names(self) -> list[str]:
        return sorted(self.live_sources)

    def tick(self) -> list[dict]:
        """Recompute every live widget; return the ones whose payload changed."""
        changed = []
        if not self.live_sources:
            return changed
        for w in self.store.widgets():
            feed = self.live_sources.get(w.get("live") or "")
            if feed is None:
                continue
            try:
                payload = feed()
            except Exception as e:  # a broken feed must not kill the loop
                log.warning("dashboard: live feed %s failed: %s", w.get("live"), e)
                continue
            if not isinstance(payload, dict) or payload == w["payload"]:
                continue
            fresh = self.store.set_payload(w["key"], payload)
            if fresh:
                changed.append(fresh)
        return changed

    async def start(self) -> None:
        """Background loop: every live_refresh_s, push changed live widgets."""
        if self._task is not None or not self.live_sources:
            return
        self._task = asyncio.create_task(self._loop())
        log.info("dashboard: live feeds %s every %ss", ", ".join(self.feed_names()),
                 self._interval())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def _interval(self) -> int:
        return max(1, int(getattr(self.cfg, "live_refresh_s", 15) or 15))

    async def _loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval())
                for widget in self.tick():
                    await self.hub.broadcast({"type": "widget", "widget": widget})
        except asyncio.CancelledError:
            return

    # ---------- mutations ----------

    def state(self, notify_limit: int = 20) -> dict:
        return {
            "widgets": self.store.widgets(),
            "notifications": self.store.notifications(notify_limit),
            "unread": self.store.unread(),
            "live_refresh_s": int(getattr(self.cfg, "live_refresh_s", 15) or 15),
            "max_widgets": int(getattr(self.cfg, "max_widgets", 40) or 40),
            "live_feeds": self.feed_names(),
        }

    async def mark_read(self) -> int:
        """Opening the alerts panel acknowledges everything server-side, so a poll
        or a page reload cannot resurrect the badge."""
        n = self.store.mark_read()
        await self.hub.broadcast({"type": "notes", "unread": 0})
        return n

    async def clear_notes(self) -> int:
        n = self.store.clear_notes()
        await self.hub.broadcast({"type": "notes", "unread": 0, "cleared": True})
        return n

    async def save(self, data: dict) -> dict:
        live = str((data or {}).get("live") or "").strip().lower()
        if live and live not in self.live_sources:
            raise ValueError(
                f"unknown live feed {live!r} — available: "
                f"{', '.join(self.feed_names()) or 'none'}")
        widget = self.store.save(data)
        await self.hub.broadcast({"type": "widget", "widget": widget})
        return widget

    async def place(self, key: str, placed: bool) -> dict:
        """Show/hide one widget on the central grid (the library keeps it)."""
        widget = self.store.set_placed(str(key).lower(), bool(placed))
        if widget is None:
            raise ValueError(f"no widget with key {key!r} (see dash_widgets)")
        await self.hub.broadcast({"type": "widget", "widget": widget})
        return widget

    async def resize(self, key: str, w: int) -> dict:
        """Change a widget's width in the 12-column grid, keeping everything else."""
        return await self.save({"key": str(key).lower(), "w": int(w)})

    def preview_url(self, key: str) -> str:
        """Relative URL that renders one widget alone, live, for eyeballing."""
        return f"/dash?preview={key}"

    async def remove(self, key: str) -> bool:
        ok = self.store.remove(str(key).lower())
        if ok:
            await self.hub.broadcast({"type": "remove", "key": str(key).lower()})
        return ok

    async def notify(self, title: str, body: str = "", level: str = "info") -> dict:
        note = self.store.notify(title, body, level)
        await self.hub.broadcast({"type": "notify", "notification": note})
        return note


# ---------- tool handlers (registered by ToolRegistry) ----------

def _as_json(payload: Any) -> dict:
    if payload is None:
        return {}
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError as e:
            raise ValueError(f"payload is not valid JSON: {e}") from None
    if isinstance(payload, dict):
        return payload
    raise ValueError("payload must be a JSON object")


async def _dash_widgets(ctx) -> str:
    dash = getattr(ctx, "dashboard", None)
    if dash is None:
        return "ERROR: dashboard is disabled (dashboard.enabled)"
    rows = dash.store.widgets()
    if not rows:
        return "(no widgets yet — create one with dash_put)"
    lines = []
    for w in rows:
        where = "on dashboard" if w["placed"] else "in library"
        lines.append(f"- {w['key']} [{w['type']}] {w['title']} "
                     f"(w={w['w']}, accent={w['accent']}, {where})")
    drafts = sum(0 if w["placed"] else 1 for w in rows)
    if drafts:
        lines.append(f"({drafts} of {len(rows)} widget(s) are waiting in the library — "
                     "the user picks which ones show on /dash)")
    return "\n".join(lines)


async def _dash_get(ctx, key: str) -> str:
    dash = getattr(ctx, "dashboard", None)
    if dash is None:
        return "ERROR: dashboard is disabled (dashboard.enabled)"
    widget = dash.store.get(str(key).strip().lower())
    if widget is None:
        return f"ERROR: no widget with key '{key}' (see dash_widgets)"
    return json.dumps(widget, ensure_ascii=False, indent=2)


async def _dash_put(ctx, key: str, type: str, title: str = "", payload: Any = None,
                    subtitle: str = "", w: int = 4, accent: str = "cyan",
                    live: str = "", place: Any = None) -> str:
    dash = getattr(ctx, "dashboard", None)
    if dash is None:
        return "ERROR: dashboard is disabled (dashboard.enabled)"
    data = {"key": key, "type": type, "title": title, "subtitle": subtitle,
            "payload": _as_json(payload), "w": w, "accent": accent, "live": live}
    try:
        want = _flag(place)
        if want is not None:
            data["placed"] = want
        widget = await dash.save(data)
    except ValueError as e:
        return f"ERROR: {e}"
    tail = (f", live feed '{widget['live']}' pushes changes every "
            f"{dash._interval()}s") if widget.get("live") else ""
    if widget["placed"]:
        where = "it is on the dashboard"
    else:
        where = ("it is in the widget library — the user adds it from /dash "
                 "(or pass place=true to put it on the dashboard right away)")
    return (f"saved '{widget['key']}' ({widget['type']}){tail} — {where}; "
            f"{len(dash.store.widgets())} widgets total")


async def _dash_place(ctx, key: str, placed: bool = True) -> str:
    dash = getattr(ctx, "dashboard", None)
    if dash is None:
        return "ERROR: dashboard is disabled (dashboard.enabled)"
    try:
        widget = await dash.place(key, _flag(placed) is not False)
    except ValueError as e:
        return f"ERROR: {e}"
    state = "on the dashboard" if widget["placed"] else "hidden from the dashboard (library)"
    return f"'{widget['key']}' is now {state}"


async def _dash_preview(ctx, key: str) -> str:
    dash = getattr(ctx, "dashboard", None)
    if dash is None:
        return "ERROR: dashboard is disabled (dashboard.enabled)"
    widget = dash.store.get(str(key).strip().lower())
    if widget is None:
        return f"ERROR: no widget with key '{key}' (see dash_widgets)"
    host = str(getattr(getattr(ctx.cfg, "webui", None), "host", "127.0.0.1") or "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    port = int(getattr(getattr(ctx.cfg, "webui", None), "port", 8321) or 8321)
    return (f"preview '{widget['key']}' ({widget['type']}, w={widget['w']}): "
            f"http://{host}:{port}{dash.preview_url(widget['key'])} "
            "— it renders alone and keeps updating live")


async def _dash_delete(ctx, key: str) -> str:
    dash = getattr(ctx, "dashboard", None)
    if dash is None:
        return "ERROR: dashboard is disabled (dashboard.enabled)"
    ok = await dash.remove(key)
    return f"removed '{key}'" if ok else f"no widget with key '{key}' (see dash_widgets)"


async def _dash_notify(ctx, title: str, body: str = "", level: str = "info") -> str:
    dash = getattr(ctx, "dashboard", None)
    if dash is None:
        return "ERROR: dashboard is disabled (dashboard.enabled)"
    try:
        note = await dash.notify(title, body, level)
    except ValueError as e:
        return f"ERROR: {e}"
    return f"notified ({note['level']}): {note['title']}"


# ---------- HTTP routes ----------

def register_routes(app: web.Application, dash: Dashboard) -> None:
    async def page(request: web.Request) -> web.Response:
        token = request.query.get("token", "")
        html = PAGE.replace("__REFRESH_S__", str(int(getattr(dash.cfg, "live_refresh_s", 15) or 15)))
        html = html.replace("__TOKEN__", json.dumps(token))
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def state(request: web.Request) -> web.Response:
        return web.json_response(dash.state())

    async def ws_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        await dash.hub.add(ws)
        try:
            await ws.send_str(json.dumps({"type": "state", **dash.state()}, ensure_ascii=False))
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data.strip() == "ping":
                    await ws.send_str('{"type":"pong"}')
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            await dash.hub.drop(ws)
        return ws

    async def save_widget(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        try:
            widget = await dash.save(data)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True, "widget": widget})

    async def delete_widget(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        key = str(data.get("key") or "").strip().lower()
        if not key:
            return web.json_response({"error": "key is required"}, status=400)
        return web.json_response({"ok": await dash.remove(key)})

    async def place_widget(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        key = str(data.get("key") or "").strip().lower()
        if not key:
            return web.json_response({"error": "key is required"}, status=400)
        try:
            placed = _flag(data.get("placed", True))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        try:
            widget = await dash.place(key, bool(placed))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=404)
        return web.json_response({"ok": True, "widget": widget})

    async def size_widget(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        key = str(data.get("key") or "").strip().lower()
        try:
            w = int(data.get("w"))
        except (TypeError, ValueError):
            return web.json_response({"error": "w must be an integer 1-12"}, status=400)
        if not key:
            return web.json_response({"error": "key is required"}, status=400)
        if dash.store.get(key) is None:
            return web.json_response({"error": f"no widget with key '{key}'"}, status=404)
        try:
            widget = await dash.resize(key, w)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True, "widget": widget})

    async def clear_widgets(request: web.Request) -> web.Response:
        removed = dash.store.clear()
        await dash.hub.broadcast({"type": "state", **dash.state()})
        return web.json_response({"ok": True, "removed": removed})

    async def notify(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        title = str(data.get("title") or "").strip()
        if not title:
            return web.json_response({"error": "title is required"}, status=400)
        try:
            note = await dash.notify(title, str(data.get("body") or ""),
                                     str(data.get("level") or "info"))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True, "notification": note})

    async def read_notes(request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "read": await dash.mark_read(), "unread": 0})

    async def clear_notes(request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "removed": await dash.clear_notes()})

    app.router.add_get("/dash", page)
    app.router.add_get("/api/dash/state", state)
    app.router.add_get("/api/dash/ws", ws_handler)
    app.router.add_post("/api/dash/widget", save_widget)
    app.router.add_post("/api/dash/delete", delete_widget)
    app.router.add_post("/api/dash/clear", clear_widgets)
    app.router.add_post("/api/dash/place", place_widget)
    app.router.add_post("/api/dash/size", size_widget)
    app.router.add_post("/api/dash/notify", notify)
    app.router.add_post("/api/dash/notes/read", read_notes)
    app.router.add_post("/api/dash/notes/clear", clear_notes)


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AGENT // DASHBOARD</title>
<style>
:root{
  --bg:#04060c; --panel:#080d18; --panel2:#0b1220; --line:#152238;
  --text:#d7e6ff; --muted:#6d80a3;
  --cyan:#22e6ff; --magenta:#ff2bd6; --lime:#8bff5a; --amber:#ffc247; --violet:#a97bff;
  --red:#ff4d6d;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);min-height:100%}
body{
  font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
  background-image:
    radial-gradient(1200px 600px at 15% -10%,rgba(34,230,255,.10),transparent 60%),
    radial-gradient(900px 500px at 95% 0%,rgba(255,43,214,.10),transparent 55%),
    linear-gradient(rgba(34,230,255,.045) 1px,transparent 1px),
    linear-gradient(90deg,rgba(34,230,255,.045) 1px,transparent 1px);
  background-size:auto,auto,44px 44px,44px 44px;
  background-attachment:fixed;
  padding:0 22px 40px;
}
body::after{content:"";position:fixed;inset:0;pointer-events:none;z-index:60;
  background:repeating-linear-gradient(0deg,rgba(0,0,0,.24) 0 1px,transparent 1px 3px);
  opacity:.35;mix-blend-mode:overlay}
a{color:var(--cyan);text-decoration:none}
header{display:flex;align-items:center;gap:16px;flex-wrap:wrap;
  padding:22px 0 16px;border-bottom:1px solid var(--line)}
h1{margin:0;font-size:20px;letter-spacing:4px;text-transform:uppercase;position:relative;
  color:#eaf6ff;text-shadow:0 0 18px rgba(34,230,255,.55)}
h1 span{color:var(--magenta);text-shadow:0 0 18px rgba(255,43,214,.6)}
h1::before,h1::after{content:attr(data-t);position:absolute;left:0;top:0;opacity:.6;
  clip-path:inset(0 0 55% 0)}
h1::before{color:var(--cyan);transform:translateX(2px);animation:gl1 6s infinite steps(2)}
h1::after{color:var(--magenta);clip-path:inset(52% 0 0 0);transform:translateX(-2px);
  animation:gl2 7s infinite steps(2)}
@keyframes gl1{0%,92%,100%{opacity:0}93%{opacity:.7;transform:translateX(-3px)}96%{opacity:.4;transform:translateX(3px)}}
@keyframes gl2{0%,88%,100%{opacity:0}89%{opacity:.6;transform:translateX(3px)}94%{opacity:.5;transform:translateX(-3px)}}
.spacer{flex:1}
.chip{display:flex;align-items:center;gap:8px;font-size:11px;letter-spacing:1.5px;
  color:var(--muted);border:1px solid var(--line);background:rgba(8,13,24,.7);
  padding:7px 11px;border-radius:4px;text-transform:uppercase}
.chip b{color:var(--text);font-weight:600}
.dot{width:8px;height:8px;border-radius:50%;background:var(--lime);
  box-shadow:0 0 10px var(--lime);animation:pulse 1.8s infinite}
.dot.off{background:var(--red);box-shadow:0 0 10px var(--red);animation:none}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.25}}
button{font:inherit;font-size:11px;letter-spacing:1.5px;text-transform:uppercase;
  background:transparent;color:var(--text);border:1px solid var(--line);
  padding:7px 12px;border-radius:4px;cursor:pointer;transition:.15s}
button:hover{border-color:var(--cyan);color:var(--cyan);box-shadow:0 0 14px rgba(34,230,255,.25)}
.bell{position:relative}
.bell .n{position:absolute;top:-6px;right:-6px;min-width:17px;height:17px;border-radius:9px;
  background:var(--magenta);color:#08000a;font-size:10px;display:none;
  align-items:center;justify-content:center;padding:0 4px;box-shadow:0 0 12px var(--magenta)}
.bell .n.on{display:flex}
#grid{display:grid;grid-template-columns:repeat(12,1fr);gap:14px;margin-top:20px;
  grid-auto-flow:row dense}
.card{grid-column:span var(--w,4);position:relative;background:linear-gradient(160deg,rgba(11,18,32,.96),rgba(6,10,18,.96));
  border:1px solid var(--line);border-radius:6px;padding:15px 16px 17px;overflow:hidden;
  transition:border-color .2s,box-shadow .2s,transform .2s}
.card:hover{transform:translateY(-2px);box-shadow:0 12px 34px rgba(0,0,0,.55)}
.card::before,.card::after{content:"";position:absolute;width:12px;height:12px;border:1px solid currentColor;opacity:.55}
.card::before{top:6px;left:6px;border-right:0;border-bottom:0}
.card::after{bottom:6px;right:6px;border-left:0;border-top:0}
.card.cyan{color:var(--cyan)} .card.magenta{color:var(--magenta)}
.card.lime{color:var(--lime)} .card.amber{color:var(--amber)} .card.violet{color:var(--violet)}
.card .lv{display:inline-block;width:6px;height:6px;margin-left:8px;border-radius:50%;
  background:currentColor;box-shadow:0 0 8px currentColor;animation:pulse 2s infinite;
  vertical-align:middle}
.card.flash{animation:flash .8s ease-out}
@keyframes flash{0%{box-shadow:inset 0 0 0 1px currentColor,0 0 22px -6px currentColor}
  100%{box-shadow:none}}
.card:hover{border-color:currentColor}
.card .bar{position:absolute;left:0;top:0;bottom:0;width:2px;background:currentColor;
  box-shadow:0 0 16px currentColor}
.card h2{margin:0 0 2px;font-size:12px;letter-spacing:2px;text-transform:uppercase;color:currentColor}
.card .sub{font-size:10.5px;color:var(--muted);letter-spacing:.6px;margin-bottom:12px;min-height:13px}
.card .body{color:var(--text);font-size:12.5px}
.card .badge-time{position:absolute;right:12px;top:12px;font-size:9.5px;color:var(--muted);letter-spacing:.5px}
.metric{font-size:38px;line-height:1;letter-spacing:-1px;color:#fff;
  text-shadow:0 0 22px currentColor;font-weight:600}
.metric .u{font-size:15px;color:var(--muted);margin-left:4px;letter-spacing:0}
.delta{font-size:11.5px;margin-top:8px;letter-spacing:1px}
.delta.up{color:var(--lime)} .delta.down{color:var(--red)}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:9px 14px}
.stats .it{border-left:2px solid currentColor;padding-left:8px}
.stats .l{font-size:9.5px;color:var(--muted);letter-spacing:1.2px;text-transform:uppercase}
.stats .v{font-size:16px;color:#fff}
.bars{display:flex;align-items:flex-end;gap:8px;height:96px;margin-top:4px}
.bars .b{flex:1;display:flex;flex-direction:column;justify-content:flex-end;gap:5px;height:100%}
.bars .fill{background:currentColor;opacity:.85;border-radius:2px 2px 0 0;
  box-shadow:0 0 12px currentColor;min-height:2px;transition:height .45s}
.bars .bl{font-size:9px;color:var(--muted);text-align:center;letter-spacing:.5px}
.bars .bv{font-size:9px;color:var(--text);text-align:center}
table{width:100%;border-collapse:collapse;font-size:11.5px}
th{text-align:left;color:var(--muted);font-weight:500;font-size:9.5px;letter-spacing:1.2px;
  text-transform:uppercase;padding:4px 6px;border-bottom:1px solid var(--line)}
td{padding:5px 6px;border-bottom:1px solid rgba(21,34,56,.55)}
tr:last-child td{border-bottom:0}
ul.li{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:7px}
ul.li li{display:flex;gap:8px;align-items:baseline;font-size:12px}
ul.li .t{flex:1}
ul.li .m{color:var(--muted);font-size:10px;letter-spacing:.5px}
ul.li .bg{font-size:9px;padding:1px 6px;border-radius:9px;border:1px solid currentColor}
.prog{margin-bottom:9px}
.prog .lab{display:flex;justify-content:space-between;font-size:10px;color:var(--muted);
  letter-spacing:1px;margin-bottom:4px}
.prog .lab b{color:var(--text);font-weight:500}
.prog .track{height:6px;background:rgba(21,34,56,.9);border-radius:3px;overflow:hidden}
.prog .fill{height:100%;background:currentColor;box-shadow:0 0 12px currentColor;
  transition:width .5s}
.md{font-size:12px;line-height:1.6;color:#c8d8f0}
.md h1,.md h2,.md h3{font-size:13px;letter-spacing:1px;color:currentColor;margin:0 0 6px}
.md p{margin:0 0 6px} .md code{color:var(--amber)}
.md ul{margin:0;padding-left:16px}
svg.spark{width:100%;height:96px;display:block;overflow:visible}
#empty{grid-column:span 12;text-align:center;padding:60px 20px;color:var(--muted);
  border:1px dashed var(--line);border-radius:6px;font-size:12px;letter-spacing:1.5px}
#empty b{display:block;color:var(--text);font-size:13px;margin-bottom:8px;letter-spacing:2px}
aside{position:fixed;right:18px;top:18px;width:330px;max-height:70vh;overflow:auto;
  background:rgba(6,10,18,.97);border:1px solid var(--line);border-radius:6px;padding:14px 15px;
  box-shadow:0 20px 60px rgba(0,0,0,.7);z-index:70;display:none}
aside.open{display:block}
aside h3{margin:0 0 10px;font-size:11px;letter-spacing:2px;text-transform:uppercase;color:var(--cyan)}
aside .nt{border-left:2px solid var(--cyan);padding:0 0 0 9px;margin-bottom:11px}
aside .nt.success{border-color:var(--lime)} aside .nt.warn{border-color:var(--amber)}
aside .nt.error{border-color:var(--red)}
aside .nt .t{font-size:12px;color:#fff} aside .nt .b{font-size:11px;color:var(--muted);margin-top:2px}
aside .nt .ts{font-size:9px;color:#40507a;margin-top:3px;letter-spacing:.5px}
aside .nt.read{opacity:.45}
aside .nt.read .t{color:#9fb0d0}
#nact{float:right;display:none;gap:6px}
#nact.on{display:inline-flex}
#nact button{background:none;border:1px solid #2a3a5c;color:#7d8fb5;font:inherit;
  font-size:9px;letter-spacing:.8px;padding:2px 6px;cursor:pointer;border-radius:2px}
#nact button:hover{border-color:var(--cyan);color:var(--cyan)}
#lib{width:380px;top:66px;max-height:76vh}
body.preview #libbtn,body.preview #bellbtn{display:none}
#lib h3{color:var(--amber)}
.lr{border:1px solid var(--line);border-radius:4px;padding:9px 10px;margin-bottom:9px;
  background:rgba(11,18,32,.6)}
.lr.draft{border-style:dashed}
.lrt{display:flex;align-items:baseline;gap:8px;margin-bottom:7px}
.lrt b{font-size:12px;color:#fff;font-weight:600}
.lrt code{font-size:9.5px;color:var(--muted);letter-spacing:.4px}
.lrc{display:flex;align-items:center;gap:8px;margin-bottom:7px}
.lrc .st{font-size:9px;letter-spacing:1px;text-transform:uppercase;color:var(--muted);
  min-width:74px}
.lr:not(.draft) .lrc .st{color:var(--lime)}
.lrc input[type=range]{flex:1;height:3px;accent-color:var(--cyan);cursor:pointer}
.lrc .wv{font-size:10px;color:var(--cyan);min-width:16px;text-align:right}
.lrb{display:flex;align-items:center;gap:10px}
.lrb button{font-size:9px;padding:3px 8px;letter-spacing:1px}
.lrb a{font-size:9.5px;letter-spacing:.8px;text-transform:uppercase}
#grid.solo{max-width:960px;margin-left:auto;margin-right:auto}
#grid.solo .card{grid-column:span 12}
#pbar{display:none;margin-top:14px;padding:9px 12px;border:1px dashed var(--line);
  border-radius:5px;font-size:10.5px;letter-spacing:1px;color:var(--muted);
  text-transform:uppercase}
#pbar.on{display:block}
#toasts{position:fixed;right:18px;bottom:18px;display:flex;flex-direction:column;gap:9px;
  z-index:80;width:min(360px,calc(100vw - 36px))}
.toast{background:rgba(6,10,18,.98);border:1px solid var(--cyan);border-radius:5px;padding:11px 13px;
  box-shadow:0 0 26px rgba(34,230,255,.28);animation:in .25s ease-out}
.toast.success{border-color:var(--lime);box-shadow:0 0 26px rgba(139,255,90,.25)}
.toast.warn{border-color:var(--amber);box-shadow:0 0 26px rgba(255,194,71,.25)}
.toast.error{border-color:var(--red);box-shadow:0 0 26px rgba(255,77,109,.3)}
.toast .t{font-size:12px;color:#fff;letter-spacing:.6px}
.toast .b{font-size:11px;color:var(--muted);margin-top:3px;line-height:1.5}
@keyframes in{from{opacity:0;transform:translateX(24px)}to{opacity:1;transform:none}}
footer{margin-top:26px;font-size:10px;color:#3f4d6b;letter-spacing:1.5px;text-transform:uppercase}
@media (max-width:1080px){.card{grid-column:span 6}}
@media (max-width:700px){
  body{padding:0 12px 30px}
  #grid{grid-template-columns:repeat(2,1fr)}
  .card{grid-column:span 2}
  aside{left:12px;right:12px;width:auto}
}
</style></head>
<body>
<header>
  <h1 data-t="AGENT // DASHBOARD">AGENT <span>//</span> DASHBOARD</h1>
  <div class="spacer"></div>
  <div class="chip"><span class="dot" id="live"></span><span id="livetxt">connecting</span></div>
  <div class="chip">widgets <b id="wcount">0</b></div>
  <button class="bell" id="libbtn">▤ library <span class="n" id="libn">0</span></button>
  <button class="bell" id="bellbtn">◈ alerts <span class="n" id="belln">0</span></button>
  <button onclick="location.href='/'">admin</button>
</header>
<div id="pbar"></div>
<div id="grid"></div>
<footer id="foot">—</footer>
<aside id="panel"><h3>// notifications <span id="nact">
  <button id="nread">mark read</button><button id="nclear">clear</button></span></h3>
  <div id="nlist"></div></aside>
<aside id="lib"><h3>// widget library</h3><div id="liblist"></div></aside>
<div id="toasts"></div>
<script>
let TOKEN = (() => {
  const fromUrl = __TOKEN__;
  const saved = localStorage.getItem('dash_token') || '';
  if (fromUrl) localStorage.setItem('dash_token', fromUrl);
  return fromUrl || saved;
})();
const REFRESH_S = __REFRESH_S__;
let widgets = new Map(), notes = [], unread = 0, ws = null, retry = 0;

const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({
  '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const hhmm = iso => { try { return new Date(iso).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}); }
                     catch(e) { return ''; } };

async function api(path, opt, retried){
  const r = await fetch(path, {...(opt||{}),
    headers: {'Content-Type':'application/json', ...(TOKEN ? {'X-Auth':TOKEN} : {}),
              ...((opt||{}).headers||{})}});
  if (r.status === 401 && !retried){
    const t = window.prompt('Dashboard token (webui.token):');
    if (t && t.trim()){
      TOKEN = t.trim();
      localStorage.setItem('dash_token', TOKEN);
      try { if (ws) ws.close(); } catch(e){}
      return api(path, opt, true);
    }
  }
  return r;
}

function md(text){
  const lines = esc(text).split('\n'); let out = '', list = false;
  for (const raw of lines){
    let l = raw;
    if (/^\s*[-*]\s+/.test(l)) { if(!list){out+='<ul>';list=true;} out += '<li>'+l.replace(/^\s*[-*]\s+/,'')+'</li>'; continue; }
    if (list){ out += '</ul>'; list = false; }
    if (/^###\s+/.test(l)) out += '<h3>'+l.replace(/^###\s+/,'')+'</h3>';
    else if (/^##\s+/.test(l)) out += '<h2>'+l.replace(/^##\s+/,'')+'</h2>';
    else if (/^#\s+/.test(l)) out += '<h2>'+l.replace(/^#\s+/,'')+'</h2>';
    else if (l.trim()) out += '<p>'+l+'</p>';
  }
  if (list) out += '</ul>';
  return out.replace(/`([^`]+)`/g,'<code>$1</code>');
}

function body(w){
  const p = w.payload || {};
  switch (w.type){
    case 'metric':
      return `<div class="metric">${esc(p.value)}${p.unit?`<span class="u">${esc(p.unit)}</span>`:''}</div>`
        + (p.delta ? `<div class="delta ${p.trend||''}">${p.trend==='up'?'▲':p.trend==='down'?'▼':'◆'} ${esc(p.delta)}</div>` : '');
    case 'stats':
      return `<div class="stats">${(p.items||[]).map(i=>
        `<div class="it"><div class="l">${esc(i.label)}</div><div class="v">${esc(i.value)}</div>`
        + (i.hint?`<div class="l">${esc(i.hint)}</div>`:'') + '</div>').join('')}</div>`;
    case 'bars': {
      const max = p.max || Math.max(...(p.items||[]).map(i=>i.value), 1);
      return `<div class="bars">${(p.items||[]).map(i=>{
        const h = Math.max(2, Math.round(100*i.value/max));
        return `<div class="b"><div class="bv">${esc(i.value)}</div>`
          + `<div class="fill" style="height:${h}%"></div>`
          + `<div class="bl">${esc(i.label)}</div></div>`;}).join('')}</div>`;
    }
    case 'line': {
      const s = p.series || [], W = 300, H = 90, pad = 4;
      const min = Math.min(...s), max = Math.max(...s), rng = (max-min)||1;
      const pts = s.map((v,i)=>[pad + i*(W-2*pad)/((s.length-1)||1), H-pad - (v-min)*(H-2*pad)/rng]);
      const poly = pts.map(([x,y])=>`${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
      const area = `${pad},${H} ` + poly + ` ${W-pad},${H}`;
      return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
        <defs><linearGradient id="g${esc(w.key)}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="currentColor" stop-opacity=".45"/>
          <stop offset="100%" stop-color="currentColor" stop-opacity="0"/>
        </linearGradient></defs>
        <polygon points="${area}" fill="url(#g${esc(w.key)})"></polygon>
        <polyline points="${poly}" fill="none" stroke="currentColor" stroke-width="1.8"
          style="filter:drop-shadow(0 0 6px currentColor)"></polyline>
        <circle cx="${pts[pts.length-1][0]}" cy="${pts[pts.length-1][1]}" r="2.6" fill="currentColor"></circle>
      </svg>`;
    }
    case 'table':
      return `<table><thead><tr>${(p.columns||[]).map(c=>`<th>${esc(c)}</th>`).join('')}</tr></thead>
        <tbody>${(p.rows||[]).map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    case 'list':
      return `<ul class="li">${(p.items||[]).map(i=>
        `<li><span class="t">${esc(i.title)}</span>`
        + (i.meta?`<span class="m">${esc(i.meta)}</span>`:'')
        + (i.badge?`<span class="bg">${esc(i.badge)}</span>`:'') + '</li>').join('')}</ul>`;
    case 'progress':
      return (p.items||[]).map(i=>{
        const pct = Math.max(0, Math.min(100, 100*i.value/(i.max||100)));
        return `<div class="prog"><div class="lab"><span>${esc(i.label)}</span>
          <b>${esc(i.value)} / ${esc(i.max)}</b></div>
          <div class="track"><div class="fill" style="width:${pct}%"></div></div></div>`;}).join('');
    case 'markdown':
      return `<div class="md">${md(p.text||'')}</div>`;
    default:
      return `<div class="md">unknown widget type ${esc(w.type)}</div>`;
  }
}

const PREVIEW = new URLSearchParams(location.search).get('preview');
if (PREVIEW) document.body.classList.add('preview');

function cardHTML(w, solo){
  const ww = solo ? 12 : w.w;
  return `<div class="card ${esc(w.accent)}" data-key="${esc(w.key)}" data-w="${ww}" style="--w:${ww}">
      <div class="bar"></div>
      <div class="badge-time">${hhmm(w.updated_at)}</div>
      <h2>${esc(w.title)}${w.live?`<i class="lv" title="live feed: ${esc(w.live)}"></i>`:''}</h2>
      <div class="sub">${esc(w.subtitle||w.key)}</div>
      <div class="body">${body(w)}</div></div>`;
}

function render(){
  const grid = document.getElementById('grid');
  const all = [...widgets.values()].sort((a,b)=>a.pos-b.pos || a.key.localeCompare(b.key));
  // A lone widget previewed from the library: same card, full width, still live.
  const list = PREVIEW ? all.filter(w=>w.key===PREVIEW) : all.filter(w=>w.placed);
  document.getElementById('wcount').textContent = list.length;
  grid.classList.toggle('solo', !!PREVIEW);
  const bar = document.getElementById('pbar');
  if (PREVIEW){
    const found = widgets.get(PREVIEW);
    bar.classList.add('on');
    bar.innerHTML = found
      ? `preview · <b style="color:var(--cyan)">${esc(found.key)}</b> · ${esc(found.type)} · w=${found.w}`
        + ` · updates live — <a href="/dash">back to dashboard</a>`
      : `preview · <b>${esc(PREVIEW)}</b> · no widget with that key — <a href="/dash">back to dashboard</a>`;
  }
  updateFoot();
  if (!list.length){
    grid.innerHTML = PREVIEW
      ? `<div id="empty"><b>// NO SUCH WIDGET</b>nothing with key “${esc(PREVIEW)}” — check dash_widgets</div>`
      : all.length
        ? `<div id="empty"><b>// EMPTY GRID</b>${all.length} widget(s) are waiting in the library`
          + ` — open ▤ library and press show</div>`
        : `<div id="empty"><b>// NO SIGNAL</b>dashboard is empty — ask the agent to add a widget<br>`
          + `e.g. “add a metric widget for uptime”</div>`;
    return;
  }
  grid.innerHTML = list.map(w=>cardHTML(w, !!PREVIEW)).join('');
}

function updateFoot(){
  const shown = [...widgets.values()].filter(w=>w.placed).length;
  document.getElementById('foot').textContent =
    `// ${new Date().toLocaleTimeString()} · ${shown}/${widgets.size} widgets shown · `
    + `ws ${ws && !ws.__closed ? 'link' : 'poll'}`;
}

function renderLib(){
  const all = [...widgets.values()].sort((a,b)=>
    (a.title||a.key).localeCompare(b.title||b.key));
  const drafts = all.filter(w=>!w.placed).length;
  const n = document.getElementById('libn');
  n.textContent = drafts;
  n.classList.toggle('on', drafts > 0);
  document.getElementById('liblist').innerHTML = all.length ? all.map(w=>`
    <div class="lr${w.placed?'':' draft'}" data-key="${esc(w.key)}">
      <div class="lrt"><b>${esc(w.title)}</b><code>${esc(w.key)}</code></div>
      <div class="lrc"><span class="st">${w.placed?'on dashboard':'library'}</span>
        <input type="range" min="1" max="12" step="1" value="${w.w}" data-act="size"
               title="width out of 12 columns">
        <span class="wv">${w.w}</span></div>
      <div class="lrb"><button data-act="toggle">${w.placed?'hide':'show'}</button>
        <a href="/dash?preview=${encodeURIComponent(w.key)}" target="_blank"
           rel="noopener">preview ↗</a></div>
    </div>`).join('')
    : '<div class="b" style="color:#4d5c7d">nothing built yet — ask the agent for a widget</div>';
}

async function setPlaced(key, placed){
  const w = widgets.get(key);
  if (!w) return;
  w.placed = placed; render(); renderLib();
  try {
    const r = await api('/api/dash/place',
      {method:'POST', body: JSON.stringify({key, placed})});
    if (!r.ok) throw new Error(((await r.json())||{}).error || r.status);
  } catch(e){
    toast({level:'warn', title:`could not ${placed?'show':'hide'} ${key}`,
           body:String(e.message||e)});
    poll();
  }
}

let sizeTimer = null;
async function setSize(key, w){
  const wid = widgets.get(key);
  if (!wid) return;
  wid.w = w; render();     // the grid follows the slider immediately
  clearTimeout(sizeTimer);
  sizeTimer = setTimeout(async () => {
    try {
      const r = await api('/api/dash/size',
        {method:'POST', body: JSON.stringify({key, w})});
      if (!r.ok) throw new Error(((await r.json())||{}).error || r.status);
      const j = await r.json().catch(()=>null);
      if (j && j.widget){ widgets.set(j.widget.key, j.widget); }
      render(); renderLib();
    } catch(e){
      toast({level:'warn', title:`could not resize ${key}`, body:String(e.message||e)});
      poll();
    }
  }, 220);
}

function renderNotes(){
  const n = document.getElementById('belln'), list = document.getElementById('nlist');
  n.textContent = unread; n.classList.toggle('on', unread > 0);
  document.getElementById('nact').classList.toggle('on', notes.length > 0);
  list.innerHTML = notes.length ? notes.map(x=>
    `<div class="nt ${esc(x.level)}${x.read_at?' read':''}"><div class="t">${esc(x.title)}</div>`
    + (x.body?`<div class="b">${esc(x.body)}</div>`:'')
    + `<div class="ts">${esc(hhmm(x.created_at))}${x.read_at?' · seen':''}</div></div>`).join('')
    : '<div class="b" style="color:#4d5c7d">no notifications yet</div>';
}

async function markRead(){
  const dirty = unread > 0 || notes.some(x=>!x.read_at);
  unread = 0; notes.forEach(x=>x.read_at = x.read_at || new Date().toISOString());
  renderNotes();
  if (dirty){ try { await api('/api/dash/notes/read', {method:'POST', body:'{}'}); } catch(e){} }
}

async function clearNotes(){
  notes = []; unread = 0; renderNotes();
  try { await api('/api/dash/notes/clear', {method:'POST', body:'{}'}); } catch(e){}
}

function toast(x){
  const el = document.createElement('div');
  el.className = 'toast ' + (x.level || 'info');
  el.innerHTML = `<div class="t">${esc(x.title)}</div>` + (x.body?`<div class="b">${esc(x.body)}</div>`:'');
  document.getElementById('toasts').appendChild(el);
  setTimeout(()=>{ el.style.transition='opacity .4s'; el.style.opacity='0';
                   setTimeout(()=>el.remove(), 420); }, 6500);
}

function pushNote(x, withToast){
  notes.unshift(x);
  notes = notes.slice(0, 50);
  const open = document.getElementById('panel').classList.contains('open');
  if (open) markRead(); else { unread++; renderNotes(); }
  if (withToast) toast(x);
}

function applyState(s){
  widgets = new Map((s.widgets||[]).map(w=>[w.key, w]));
  notes = (s.notifications||[]).slice();
  unread = (s.unread !== undefined) ? s.unread : notes.filter(x=>!x.read_at).length;
  render(); renderNotes(); renderLib();
}

function upsert(w){
  const prev = widgets.get(w.key);
  widgets.set(w.key, w);
  render(); renderLib();
  if (prev && prev.updated_at !== w.updated_at){
    const el = document.querySelector('.card[data-key="'+w.key+'"]');
    if (el){ el.classList.add('flash'); setTimeout(()=>el.classList.remove('flash'), 800); }
  }
}

function setLive(on, txt){
  document.getElementById('live').classList.toggle('off', !on);
  document.getElementById('livetxt').textContent = txt;
}

function connect(){
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const q = TOKEN ? '?token=' + encodeURIComponent(TOKEN) : '';
  try { ws = new WebSocket(`${proto}://${location.host}/api/dash/ws${q}`); } catch(e){ return fallback(); }
  ws.onopen = () => { retry = 0; setLive(true, 'live'); };
  ws.onmessage = ev => {
    let m; try { m = JSON.parse(ev.data); } catch(e){ return; }
    if (m.type === 'state') applyState(m);
    else if (m.type === 'widget') upsert(m.widget);
    else if (m.type === 'remove'){ widgets.delete(m.key); render(); renderLib(); }
    else if (m.type === 'notify') pushNote(m.notification, true);
    else if (m.type === 'notes'){
      if (m.cleared) notes = [];
      else notes.forEach(x=>x.read_at = x.read_at || new Date().toISOString());
      unread = m.unread || 0; renderNotes();
    }
  };
  ws.onclose = () => { ws.__closed = true; setLive(false, 'reconnecting'); retry++;
    setTimeout(connect, Math.min(15000, 700 * retry)); };
  ws.onerror = () => { try { ws.close(); } catch(e){} };
}

async function poll(){
  try {
    const r = await api('/api/dash/state');
    if (!r.ok) throw new Error(r.status);
    applyState(await r.json());
    setLive(true, ws && !ws.__closed ? 'live' : 'poll');
  } catch(e){ setLive(false, 'offline'); }
}

document.getElementById('bellbtn').onclick = () => {
  const panel = document.getElementById('panel');
  document.getElementById('lib').classList.remove('open');
  panel.classList.toggle('open');
  if (panel.classList.contains('open')) markRead();  // seen persists server-side
};
document.getElementById('libbtn').onclick = () => {
  const lib = document.getElementById('lib');
  document.getElementById('panel').classList.remove('open');
  lib.classList.toggle('open');
};
// Library interactions are delegated: rows are rebuilt on every state push.
document.getElementById('liblist').addEventListener('click', e => {
  const btn = e.target.closest('button[data-act="toggle"]');
  if (!btn) return;
  const key = btn.closest('.lr').dataset.key, w = widgets.get(key);
  if (w) setPlaced(key, !w.placed);
});
document.getElementById('liblist').addEventListener('input', e => {
  if (e.target.dataset.act !== 'size') return;
  const row = e.target.closest('.lr');
  row.querySelector('.wv').textContent = e.target.value;
  setSize(row.dataset.key, +e.target.value);
});
document.getElementById('nread').onclick = markRead;
document.getElementById('nclear').onclick = clearNotes;
// Clicking anywhere outside the alert panel dismisses it (the bell keeps its toggle:
// the handler above must still be able to open it, so clicks on the button are ignored).
document.addEventListener('click', e => {
  const panel = document.getElementById('panel'), bell = document.getElementById('bellbtn');
  if (panel.classList.contains('open') && !panel.contains(e.target) && !bell.contains(e.target)){
    panel.classList.remove('open');
  }
  const lib = document.getElementById('lib'), libbtn = document.getElementById('libbtn');
  if (lib.classList.contains('open') && !lib.contains(e.target) && !libbtn.contains(e.target)){
    lib.classList.remove('open');
  }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape'){
    document.getElementById('panel').classList.remove('open');
    document.getElementById('lib').classList.remove('open');
  }
  if (e.key === 'r' && (e.metaKey || e.ctrlKey)) location.reload();
});

poll(); connect();
// Always keep a slow HTTP poll running: a WebSocket can go half-dead (sleep, proxy)
// without firing onclose, and then the page would look frozen while claiming "live".
setInterval(poll, Math.max(10, REFRESH_S) * 1000);
</script>
</body></html>
"""
