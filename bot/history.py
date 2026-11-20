"""Permanent message log: SQLite + FTS5, searchable across channels.

Every exchange is appended here in addition to the per-channel working
session (state/<key>.json). The working session is what the model sees;
this log is the archive /search queries. Resetting a session clears the
working context but never this log.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

log = logging.getLogger("history")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_key);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content, content='messages', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TABLE IF NOT EXISTS history_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS catchup_progress (
    session_key TEXT PRIMARY KEY,
    last_message_id TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


def flatten_content(content) -> str:
    """Render OpenAI message content (plain string or multimodal parts) as text."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for p in content or []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text":
            parts.append(str(p.get("text", "")))
        elif p.get("type") == "image_url":
            parts.append("[image]")
    return "\n".join(parts)


class History:
    """Append-only message log with FTS5 search. db_path=None disables it."""

    def __init__(self, db_path: str | Path | None):
        self.db_path = Path(db_path) if db_path else None
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection | None:
        if self.db_path is None:
            return None
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path)
            conn.executescript(_SCHEMA)
            conn.commit()
            self._conn = conn
        return self._conn

    def append(self, session_key: str, role: str, content, ts: float | None = None) -> None:
        conn = self._connect()
        if conn is None:
            return
        text = flatten_content(content)
        if not text.strip():
            return
        conn.execute(
            "INSERT INTO messages (session_key, role, content, ts) VALUES (?, ?, ?, ?)",
            (session_key, role, text, ts if ts is not None else time.time()),
        )
        conn.commit()

    def search(self, query: str, limit: int = 8, session_key: str | None = None) -> list[dict]:
        """FTS5 search; tokens are quoted so user input can't inject operators."""
        conn = self._connect()
        if conn is None:
            return []
        match = " ".join(f'"{tok}"' for tok in query.split() if tok)
        if not match:
            return []
        sql = (
            "SELECT m.session_key, m.role, m.ts, "
            "snippet(messages_fts, 0, '«', '»', ' … ', 12) "
            "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            "WHERE messages_fts MATCH ?"
        )
        params: list = [match]
        if session_key:
            sql += " AND m.session_key = ?"
            params.append(session_key)
        sql += " ORDER BY rank LIMIT ?"
        params.append(limit)
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            log.warning("history search failed: %s", e)
            return []
        return [
            {"session_key": r[0], "role": r[1], "ts": r[2], "snippet": r[3]}
            for r in rows
        ]

    def count(self) -> int:
        conn = self._connect()
        if conn is None:
            return 0
        return int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    def replied_sessions(self) -> set[str]:
        """Channel keys the assistant has ever replied in (catch-up scope)."""
        conn = self._connect()
        if conn is None:
            return set()
        rows = conn.execute(
            "SELECT DISTINCT session_key FROM messages WHERE role = 'assistant'").fetchall()
        return {r[0] for r in rows}

    def catchup_last(self, session_key: str) -> str | None:
        conn = self._connect()
        if conn is None:
            return None
        row = conn.execute(
            "SELECT last_message_id FROM catchup_progress WHERE session_key = ?",
            (str(session_key),)).fetchone()
        return row[0] if row else None

    def catchup_set(self, session_key: str, last_message_id: str) -> None:
        conn = self._connect()
        if conn is None:
            return
        conn.execute(
            "INSERT INTO catchup_progress (session_key, last_message_id, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(session_key) DO UPDATE SET "
            "last_message_id = excluded.last_message_id, updated_at = excluded.updated_at",
            (str(session_key), str(last_message_id), time.time()),
        )
        conn.commit()

    def migrate_json_sessions(self, state_dir: Path) -> int:
        """Import legacy state/<key>.json sessions once (tracked in history_meta)."""
        conn = self._connect()
        if conn is None or not state_dir.exists():
            return 0
        done = {r[0] for r in conn.execute(
            "SELECT key FROM history_meta WHERE key LIKE 'json:%'")}
        total = 0
        for f in sorted(state_dir.glob("*.json")):
            marker = f"json:{f.name}"
            if marker in done:
                continue
            try:
                msgs = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                log.warning("history: skip unreadable %s", f.name)
                msgs = None
            if not isinstance(msgs, list):
                continue
            key = f.stem
            imported = 0
            for m in msgs:
                role = m.get("role")
                if role == "system":
                    continue  # re-synced every turn; not conversation content
                content = m.get("content")
                if m.get("tool_calls"):
                    names = ", ".join(
                        t.get("function", {}).get("name", "?") for t in m["tool_calls"])
                    content = f"{flatten_content(content) or ''}\n[tool calls: {names}]"
                if role and content:
                    self.append(key, role, content)
                    imported += 1
            conn.execute("INSERT OR REPLACE INTO history_meta (key, value) VALUES (?, ?)",
                         (marker, str(time.time())))
            conn.commit()
            total += imported
            log.info("history: imported %s (%d messages)", f.name, imported)
        return total

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
