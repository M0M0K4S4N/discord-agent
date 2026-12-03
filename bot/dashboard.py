"""Agent dashboard — a live, self-hosted page the agent can build for the user.

The admin webui edits config.yaml; this is the *other* surface: a cyber-styled
wall of widgets the model fills in from chat ("put a card with today's weather",
"graph the last 7 reminders", "ping me when the build finishes"). Widgets live in
SQLite, every change is broadcast over a WebSocket so open browsers update
without polling, and ``dash_notify`` pushes toast notifications.

No new dependencies: sqlite3 from the stdlib, the WebSocket support that already
ships inside aiohttp (a discord.py dependency), and a static page styled with
Tailwind (compiled to web/dash.css at build time, committed — nothing to install
at runtime).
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
    "gauge",     # radial dial:       {"value": 72, "max": 100, "unit": "%", "label": "load"}
    "heatmap",   # calendar grid:     {"values": [0,1,3,...], "cols": 7, "labels": ["Mon"]}
    "timeline",  # event rail:        {"items": [{"time": "09:12", "title": "deploy", "note": "ok"}]}
    "code",      # monospace block:   {"text": "GET /health 200", "lang": "http"}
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

    if kind == "gauge":
        value = _num(payload.get("value"), "payload.value")
        max_v = _num(payload.get("max", 100), "payload.max") or 100.0
        return {"value": value, "max": max_v,
                "unit": _clip(payload.get("unit", ""), 16),
                "label": _clip(payload.get("label", ""), 40)}

    if kind == "heatmap":
        values = payload.get("values")
        if not isinstance(values, list) or not values:
            raise ValueError("payload.values must be a non-empty list of numbers")
        if len(values) > 210:  # 7 cols x 30 rows is already more than a card shows
            raise ValueError("payload.values supports at most 210 cells")
        try:
            cells = [max(0.0, _num(v, f"payload.values[{i}]")) for i, v in enumerate(values)]
        except ValueError:
            raise
        cols = int(payload.get("cols") or 7)
        if not 2 <= cols <= 14:
            raise ValueError("payload.cols must be between 2 and 14")
        raw_labels = payload.get("labels")
        labels: list = raw_labels if isinstance(raw_labels, list) else []
        return {"values": cells, "cols": cols,
                "labels": [_clip(x, 8) for x in labels[:cols]]}

    if kind == "timeline":
        out = []
        for i, it in enumerate(_items(payload, limit=30)):
            if not isinstance(it, dict):
                raise ValueError(f"payload.items[{i}] must be an object")
            out.append({"time": _clip(it.get("time", ""), 20),
                        "title": _clip(it.get("title", f"event {i + 1}"), 90),
                        "note": _clip(it.get("note", ""), 160)})
        return {"items": out}

    if kind == "code":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("payload.text must be a non-empty string")
        return {"text": text[:2000], "lang": _clip(payload.get("lang", ""), 16)}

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
    schedules: Any = None  # Reminders store, attached by main.py when enabled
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
            "schedules": self.schedule_list(),
            "schedules_max": int(getattr(getattr(self.schedules, "cfg", None),
                                         "max_pending", 20) or 20) if self.schedules else 0,
        }

    # ---------- schedules ----------

    def attach_schedules(self, store: Any) -> None:
        """Wire the reminder/schedule store in and push every change to the page."""
        self.schedules = store
        store.on_change = self.push_schedules

    def schedule_list(self) -> list[dict]:
        return self.schedules.public() if self.schedules is not None else []

    async def push_schedules(self) -> None:
        await self.hub.broadcast({"type": "schedules", "schedules": self.schedule_list()})

    async def schedule_add(self, data: dict) -> dict:
        store = self.schedules
        if store is None:
            raise ValueError("reminders are disabled (reminders.enabled)")
        kind = str(data.get("kind") or data.get("repeat") or "once").strip().lower()
        action = str(data.get("action") or "say").strip().lower()
        channel_id = str(data.get("channel_id") or "").strip()
        if not channel_id.isdigit():
            raise ValueError("channel_id must be a numeric Discord channel id")
        rule = data.get("rule") if isinstance(data.get("rule"), dict) else {}
        due = data.get("due")
        due_ts = None
        if due not in (None, ""):
            due_ts = store.parse_due(due)
        item = store.add(channel_id, data.get("text"), due_ts,
                         user_id=(str(data.get("user_id")) if data.get("user_id") else None),
                         kind=kind, rule=rule, action=action)
        await self.push_schedules()
        return next(s for s in store.public() if s["id"] == item.id)

    async def schedule_cancel(self, rid: str) -> bool:
        if self.schedules is None:
            raise ValueError("reminders are disabled (reminders.enabled)")
        ok = self.schedules.cancel(str(rid))
        if ok:
            await self.push_schedules()
        return ok

    async def schedule_toggle(self, rid: str, enabled: bool) -> dict | None:
        if self.schedules is None:
            raise ValueError("reminders are disabled (reminders.enabled)")
        item = self.schedules.set_enabled(str(rid), bool(enabled))
        if item is not None:
            await self.push_schedules()
        if item is None:
            return None
        return next((s for s in self.schedules.public() if s["id"] == item.id), None)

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
    def _refresh_s() -> int:
        return int(getattr(dash.cfg, "live_refresh_s", 15) or 15)

    async def page(request: web.Request) -> web.Response:
        # Assets are cache-busted by mtime, the page itself never is: a stale
        # dashboard hides the very changes the user is looking for.
        html = (PAGE.replace("__CSS_V__", _stamp("dash.css"))
                    .replace("__JS_V__", _stamp("dash.js")))
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def app_css(request: web.Request) -> web.StreamResponse:
        # The compiled Tailwind build: immutable for a given ?v=, so let it cache.
        return web.FileResponse(WEB_DIR / "dash.css",
                                headers={"Cache-Control": "public, max-age=3600"})

    async def app_js(request: web.Request) -> web.Response:
        # The token rides in the URL once (/?token=...), so the script is rendered
        # per request instead of being served as a plain file.
        js = (JS_SRC.replace("__TOKEN__", json.dumps(request.query.get("token", "")))
                    .replace("__REFRESH_S__", str(_refresh_s())))
        return web.Response(text=js, content_type="text/javascript",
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

    # Schedules: the dashboard is the user's own control panel, so add / cancel /
    # pause live here next to the list it renders.

    async def schedules(request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "schedules": dash.schedule_list()})

    async def schedule_add(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        try:
            item = await dash.schedule_add(data)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True, "schedule": item})

    async def schedule_cancel(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        rid = str(data.get("id") or "").strip()
        if not rid:
            return web.json_response({"error": "id is required"}, status=400)
        try:
            ok = await dash.schedule_cancel(rid)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def schedule_toggle(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON"}, status=400)
        rid = str(data.get("id") or "").strip()
        if not rid:
            return web.json_response({"error": "id is required"}, status=400)
        try:
            enabled = _flag(data.get("enabled", True))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        if enabled is None:
            return web.json_response({"error": "enabled is required"}, status=400)
        try:
            item = await dash.schedule_toggle(rid, bool(enabled))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        if item is None:
            return web.json_response({"error": f"no schedule with id '{rid}'"}, status=404)
        return web.json_response({"ok": True, "schedule": item})

    app.router.add_get("/dash", page)
    app.router.add_get("/dash/app.css", app_css)
    app.router.add_get("/dash/app.js", app_js)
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
    app.router.add_get("/api/dash/schedules", schedules)
    app.router.add_post("/api/dash/schedule/add", schedule_add)
    app.router.add_post("/api/dash/schedule/cancel", schedule_cancel)
    app.router.add_post("/api/dash/schedule/toggle", schedule_toggle)


# ---------- static assets ----------
# The page lives in web/ as plain HTML/CSS/JS so it can be edited (and linted) like
# any frontend. web/dash.css is the compiled Tailwind build and is committed, which
# keeps the bot's runtime dependency list at zero — `npm run build` in web/ only
# matters when the styling changes.
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _asset(name: str) -> str:
    return (WEB_DIR / name).read_text(encoding="utf-8")


def _stamp(name: str) -> str:
    """Cache buster: asset mtime, so an edit shows up on the next reload."""
    try:
        return str(int((WEB_DIR / name).stat().st_mtime))
    except OSError:
        return "0"


PAGE = _asset("dash.html")   # markup with __CSS_V__/__JS_V__ placeholders
JS_SRC = _asset("dash.js")   # client with __TOKEN__/__REFRESH_S__ placeholders
