"""Usage counters for /stats: per-channel/thread, persisted in SQLite."""

from __future__ import annotations

import json
import logging
import platform
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("stats")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_stats (
    channel_key       TEXT PRIMARY KEY,
    messages          INTEGER NOT NULL DEFAULT 0,
    replies           INTEGER NOT NULL DEFAULT 0,
    errors            INTEGER NOT NULL DEFAULT 0,
    llm_calls         INTEGER NOT NULL DEFAULT 0,
    compactions       INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    tool_calls        TEXT    NOT NULL DEFAULT '{}',
    first_seen        REAL    NOT NULL,
    updated_at        REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

_SELECT = (
    "SELECT messages, replies, errors, llm_calls, compactions, prompt_tokens,"
    " completion_tokens, tool_calls, first_seen, updated_at FROM channel_stats"
)


def _ram_mb() -> float:
    """Peak RSS of this process, in MB (stdlib only: resource module)."""
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # ru_maxrss is bytes on macOS, KiB on Linux
        scale = 1024 * 1024 if platform.system() == "Darwin" else 1024
        return rss / scale
    except Exception:
        return 0.0


@dataclass
class ChannelStats:
    """Counters for one Discord channel/thread."""

    messages: int = 0
    replies: int = 0
    errors: int = 0
    llm_calls: int = 0
    compactions: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: Counter = field(default_factory=Counter)
    first_seen: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def tool(self, name: str) -> None:
        self.tool_calls[name] += 1

    def usage(self, prompt: int | None, completion: int | None) -> None:
        if prompt is not None:
            self.prompt_tokens += prompt
        if completion is not None:
            self.completion_tokens += completion

    def merge(self, other: "ChannelStats") -> None:
        self.messages += other.messages
        self.replies += other.replies
        self.errors += other.errors
        self.llm_calls += other.llm_calls
        self.compactions += other.compactions
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.tool_calls.update(other.tool_calls)
        self.first_seen = min(self.first_seen, other.first_seen)
        self.updated_at = max(self.updated_at, other.updated_at)

    def to_json(self) -> dict:
        return {
            "messages": self.messages, "replies": self.replies, "errors": self.errors,
            "llm_calls": self.llm_calls, "compactions": self.compactions,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tool_calls": dict(self.tool_calls),
            "first_seen": self.first_seen, "updated_at": self.updated_at,
        }

    @classmethod
    def from_json(cls, data: dict) -> "ChannelStats":
        return cls(
            messages=int(data.get("messages", 0)),
            replies=int(data.get("replies", 0)),
            errors=int(data.get("errors", 0)),
            llm_calls=int(data.get("llm_calls", 0)),
            compactions=int(data.get("compactions", 0)),
            prompt_tokens=int(data.get("prompt_tokens", 0)),
            completion_tokens=int(data.get("completion_tokens", 0)),
            tool_calls=Counter(data.get("tool_calls") or {}),
            first_seen=float(data.get("first_seen") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
        )


class Stats:
    """Per-channel stats with optional SQLite persistence; process-level info in render()."""

    def __init__(self, db: Path | None = None):
        self.db = db  # None = keep stats in memory only
        self.started_at = time.time()
        self._channels: dict[str, ChannelStats] = {}
        self._conn: sqlite3.Connection | None = None
        if db is not None:
            db = Path(db)
            db.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(db)
            self._conn.executescript(_SCHEMA)
            self._migrate_legacy(db.parent / "stats")

    # ---- persistence -------------------------------------------------------

    def _migrate_legacy(self, legacy_dir: Path) -> None:
        """One-time import of the old per-channel JSON files (default state/stats/)."""
        done = self._conn.execute(
            "SELECT value FROM meta WHERE key='stats_json_migrated'").fetchone()
        if done:
            return
        files = sorted(legacy_dir.glob("*.json")) if legacy_dir.is_dir() else []
        for f in files:
            try:
                cs = ChannelStats.from_json(json.loads(f.read_text(encoding="utf-8")))
            except Exception as e:
                log.warning("stats: skipping legacy %s (%s)", f.name, e)
                continue
            self._upsert(f.stem, cs)
            f.rename(f.with_suffix(".json.imported"))
        if files:
            log.info("stats: migrated %d legacy json file(s) from %s", len(files), legacy_dir)
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('stats_json_migrated', ?)",
            (str(time.time()),))
        self._conn.commit()

    def _upsert(self, key: str, cs: ChannelStats) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO channel_stats VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (key, cs.messages, cs.replies, cs.errors, cs.llm_calls, cs.compactions,
             cs.prompt_tokens, cs.completion_tokens, json.dumps(dict(cs.tool_calls)),
             cs.first_seen, cs.updated_at))
        self._conn.commit()

    def _row_to_cs(self, row: tuple) -> ChannelStats:
        return ChannelStats(
            messages=row[0], replies=row[1], errors=row[2], llm_calls=row[3],
            compactions=row[4], prompt_tokens=row[5], completion_tokens=row[6],
            tool_calls=Counter(json.loads(row[7])),
            first_seen=row[8], updated_at=row[9])

    def _load_row(self, key: str) -> ChannelStats | None:
        row = self._conn.execute(_SELECT + " WHERE channel_key=?", (key,)).fetchone()
        return None if row is None else self._row_to_cs(row)

    # ---- public API --------------------------------------------------------

    def for_channel(self, key: str) -> ChannelStats:
        if key not in self._channels:
            cs = ChannelStats()
            if self._conn is not None:
                loaded = self._load_row(key)
                if loaded is not None:
                    cs = loaded
            self._channels[key] = cs
        return self._channels[key]

    def save(self, key: str) -> None:
        if self._conn is None or key not in self._channels:
            return
        cs = self._channels[key]
        cs.updated_at = time.time()
        self._upsert(key, cs)

    def totals(self) -> ChannelStats:
        t = ChannelStats()
        if self._conn is not None:  # include channels not touched this session
            for row in self._conn.execute(_SELECT):
                t.merge(self._row_to_cs(row))
        else:
            for cs in self._channels.values():
                t.merge(cs)
        return t

    def channel_count(self) -> int:
        if self._conn is not None:
            return int(self._conn.execute("SELECT COUNT(*) FROM channel_stats").fetchone()[0])
        return len(self._channels)

    def render(self, model: str = "?", current: str | None = None) -> str:
        ram = _ram_mb()
        ram_s = f"{ram:.1f}" if ram else "?"
        lines = [f"uptime {self.uptime()} | model `{model}` | ram {ram_s} MB (peak)"]
        if current is not None:
            cs = self.for_channel(current)
            tools = ", ".join(f"{n} ×{c}" for n, c in cs.tool_calls.most_common()) or "none"
            lines += [
                f"this channel: messages {cs.messages} | replies {cs.replies} | errors {cs.errors}",
                f"llm calls {cs.llm_calls} | compactions {cs.compactions} | tokens in {cs.prompt_tokens:,} / out {cs.completion_tokens:,}",
                f"tools: {tools}",
            ]
        t = self.totals()
        lines.append(
            f"all channels ({self.channel_count()}): messages {t.messages} | replies {t.replies} | "
            f"errors {t.errors} | llm calls {t.llm_calls} | compactions {t.compactions} | "
            f"tokens in {t.prompt_tokens:,} / out {t.completion_tokens:,}")
        return "\n".join(lines)

    def uptime(self) -> str:
        s = int(time.time() - self.started_at)
        h, rem = divmod(s, 3600)
        m, _ = divmod(rem, 60)
        return f"{h}h{m:02d}m" if h else f"{m}m{s % 60:02d}s"
