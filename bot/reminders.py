"""Scheduled jobs: persistent store + asyncio scheduler + recurrence rules.

The model schedules work through the `remind` tools (bot/tools.py) and the user
does the same on the dashboard (`/api/dash/schedule/*`). This module keeps the
rows in `state/reminders.db` (SQLite, survives restarts) and fires each one into
its originating channel — so it stays discord-free and testable with a fake
clock.

Two axes:

- `kind` decides WHEN: `once` (a single datetime), `daily` (`at`), `weekly`
  (`at` + `days`), `interval` (`every_min`). Recurring rows are rescheduled
  after each fire instead of being deleted.
- `action` decides WHAT: `say` posts the stored text; `agent` runs one agent
  turn with the text as the prompt and posts the answer ("scheduled task").

Timing contract:
- `due` values accepted by parse_due(): unix seconds (int/float/numeric str)
  or ISO 8601. Bare (naive) datetimes are localized with the configured
  timezone; aware datetimes (offset or trailing Z) are used as given.
- One-shot reminders whose due time passed while the bot was offline fire on
  the next boot with the configured `late_prefix`.
- Recurring rows never fire a backlog: after firing, the next occurrence is
  computed strictly after `now`.
- The scheduler sleeps until the next due time (checked at most every
  `poll_s` seconds); firing failures are logged and the item still advances
  (a one-shot is dropped) instead of retrying forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import RemindersCfg

log = logging.getLogger("reminders")

Sender = Callable[[str, str], Awaitable[bool]]

KINDS: tuple[str, ...] = ("once", "daily", "weekly", "interval")
ACTIONS: tuple[str, ...] = ("say", "agent")
_AT_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


@dataclass
class Reminder:
    id: str
    channel_id: str
    user_id: str | None
    text: str
    due: float  # unix seconds of the next fire
    created: float
    kind: str = "once"
    rule: str = ""  # JSON object; shape depends on kind
    action: str = "say"
    enabled: bool = True
    fires: int = 0
    last_fired: float | None = None


def parse_rule(kind: str, rule: dict | None) -> dict:
    """Validate a recurrence rule; raises ValueError naming the fix."""
    rule = rule or {}
    if not isinstance(rule, dict):
        raise ValueError("rule must be an object")
    if kind == "once":
        return {}
    if kind in ("daily", "weekly"):
        at = str(rule.get("at") or "").strip()
        if not _AT_RE.match(at):
            raise ValueError("rule.at must be HH:MM (24h), e.g. '08:30'")
        out: dict = {"at": at.zfill(5)}
        if kind == "weekly":
            days = rule.get("days")
            if not isinstance(days, list) or not days:
                raise ValueError("rule.days must be a non-empty list of 0-6 (Mon=0)")
            try:
                clean = sorted({int(d) for d in days})
            except (TypeError, ValueError):
                raise ValueError("rule.days values must be 0-6 (Mon=0, Sun=6)") from None
            if any(d < 0 or d > 6 for d in clean):
                raise ValueError("rule.days values must be 0-6 (Mon=0, Sun=6)")
            out["days"] = clean
        return out
    if kind == "interval":
        try:
            every = int(rule.get("every_min"))
        except (TypeError, ValueError):
            raise ValueError("rule.every_min must be an integer number of minutes") from None
        if not 1 <= every <= 7 * 24 * 60:
            raise ValueError("rule.every_min must be between 1 and 10080 (one week)")
        return {"every_min": every}
    raise ValueError(f"kind must be one of: {', '.join(KINDS)}")


class Reminders:
    def __init__(self, path: Path, cfg: RemindersCfg, sender: Sender | None = None,
                 now: Callable[[], float] | None = None):
        self.path = Path(path)
        self.cfg = cfg
        self.sender = sender
        self.agent: Callable[[str, str], Awaitable[bool]] | None = None
        self.on_change: Callable[[], Awaitable[None]] | None = None
        self._now = now or time.time
        try:
            self._tz = ZoneInfo(cfg.tz)
        except Exception:
            log.warning("unknown timezone %r — falling back to UTC", cfg.tz)
            self._tz = timezone.utc
        self._boot = self._now()
        self._task: asyncio.Task | None = None
        self.items: list[Reminder] = []
        self._conn: sqlite3.Connection = self._connect()
        self._migrate_legacy()
        self.items = self._load_all()

    # ---- persistence -------------------------------------------------------

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS reminders (
        id         TEXT PRIMARY KEY,
        channel_id TEXT NOT NULL,
        user_id    TEXT,
        text       TEXT NOT NULL,
        due        REAL NOT NULL,
        created    REAL NOT NULL,
        kind       TEXT NOT NULL DEFAULT 'once',
        rule       TEXT NOT NULL DEFAULT '',
        action     TEXT NOT NULL DEFAULT 'say',
        enabled    INTEGER NOT NULL DEFAULT 1,
        fires      INTEGER NOT NULL DEFAULT 0,
        last_fired REAL
    );
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    );
    """

    _COLUMNS = (("kind", "TEXT NOT NULL DEFAULT 'once'"),
                ("rule", "TEXT NOT NULL DEFAULT ''"),
                ("action", "TEXT NOT NULL DEFAULT 'say'"),
                ("enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("fires", "INTEGER NOT NULL DEFAULT 0"),
                ("last_fired", "REAL"))

    _SELECT = ("SELECT id, channel_id, user_id, text, due, created, kind, rule, "
               "action, enabled, fires, last_fired FROM reminders")

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        self._conn = conn
        conn.executescript(self._SCHEMA)
        self._migrate()
        return conn

    def _migrate(self) -> None:
        """Add the recurrence columns to a db created before this feature."""
        have = {row[1] for row in self._conn.execute("PRAGMA table_info(reminders)")}
        for name, ddl in self._COLUMNS:
            if name not in have:
                self._conn.execute(f"ALTER TABLE reminders ADD COLUMN {name} {ddl}")
        self._conn.commit()

    def _migrate_legacy(self) -> None:
        """One-time import of the old state/reminders.json (sibling of the db)."""
        done = self._conn.execute(
            "SELECT value FROM meta WHERE key='reminders_json_migrated'").fetchone()
        if done:
            return
        legacy = self.path.parent / "reminders.json"
        n = 0
        if legacy.exists():
            try:
                for row in json.loads(legacy.read_text(encoding="utf-8")):
                    if not isinstance(row, dict):
                        continue
                    self._conn.execute(
                        "INSERT OR REPLACE INTO reminders"
                        " (id, channel_id, user_id, text, due, created) VALUES (?,?,?,?,?,?)",
                        (str(row["id"]), str(row["channel_id"]), row.get("user_id"),
                         str(row["text"]), float(row["due"]), float(row["created"])))
                    n += 1
            except Exception as e:
                log.warning("reminders: could not import %s (%s)", legacy, e)
            legacy.rename(legacy.with_suffix(".json.imported"))
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('reminders_json_migrated', ?)",
            (str(self._now()),))
        self._conn.commit()
        if n:
            log.info("reminders: migrated %d pending from legacy %s", n, legacy)

    def _load_all(self) -> list[Reminder]:
        return [self._row(row) for row in self._conn.execute(self._SELECT).fetchall()]

    @staticmethod
    def _row(row) -> Reminder:
        return Reminder(row[0], row[1], row[2], row[3], row[4], row[5],
                        kind=row[6] or "once", rule=row[7] or "", action=row[8] or "say",
                        enabled=bool(row[9]), fires=int(row[10] or 0), last_fired=row[11])

    def _insert(self, r: Reminder) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO reminders (id, channel_id, user_id, text, due, created,"
            " kind, rule, action, enabled, fires, last_fired) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (r.id, r.channel_id, r.user_id, r.text, r.due, r.created, r.kind, r.rule,
             r.action, 1 if r.enabled else 0, r.fires, r.last_fired))
        self._conn.commit()

    def _delete(self, rid: str) -> None:
        self._conn.execute("DELETE FROM reminders WHERE id=?", (rid,))
        self._conn.commit()

    # ---- time parsing ------------------------------------------------------

    def parse_due(self, value) -> float:
        """Unix seconds from unix seconds or an ISO 8601 string."""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            s = value.strip()
            try:
                return float(s)  # numeric string = unix seconds
            except ValueError:
                pass
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(
                    "expected unix seconds or ISO 8601 datetime, e.g. 2026-01-01T09:00:00+07:00"
                ) from None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=self._tz)  # bare time = configured timezone
            return dt.timestamp()
        raise ValueError("expected unix seconds or ISO 8601 datetime")

    def _local(self, ts: float) -> datetime:
        return datetime.fromtimestamp(ts, self._tz)

    def _at(self, day, hhmm: str) -> datetime:
        h, m = (int(x) for x in hhmm.split(":"))
        return datetime.combine(day, dt_time(h, m), tzinfo=self._tz)

    def next_after(self, kind: str, rule: dict, after: float) -> float | None:
        """First fire time strictly after `after`."""
        if kind == "once":
            return None
        if kind == "interval":
            return after + int(rule["every_min"]) * 60
        base = self._local(after)
        if kind == "daily":
            cand = self._at(base.date(), rule["at"])
            if cand.timestamp() <= after:
                cand = self._at(base.date() + timedelta(days=1), rule["at"])
            return cand.timestamp()
        if kind == "weekly":
            days = set(rule.get("days") or [])
            for i in range(0, 15):
                cand = self._at(base.date() + timedelta(days=i), rule["at"])
                if cand.weekday() in days and cand.timestamp() > after:
                    return cand.timestamp()
            return None
        return None

    # ---- store operations --------------------------------------------------

    def pending(self) -> list[Reminder]:
        return sorted(self.items, key=lambda r: r.due)

    def public(self) -> list[dict]:
        """Everything the dashboard needs, soonest first."""
        out = []
        for r in self.pending():
            try:
                rule = json.loads(r.rule) if r.rule else {}
            except json.JSONDecodeError:
                rule = {}
            out.append({
                "id": r.id,
                "channel_id": r.channel_id,
                "text": r.text,
                "due": r.due,
                "kind": r.kind,
                "rule": rule,
                "action": r.action,
                "enabled": r.enabled,
                "fires": r.fires,
                "last_fired": r.last_fired,
            })
        return out

    def add(self, channel_id: str, text: str, due_ts: float | None = None,
            user_id: str | None = None, *, kind: str = "once",
            rule: dict | None = None, action: str = "say") -> Reminder:
        kind = (kind or "once").strip().lower()
        action = (action or "say").strip().lower()
        if kind not in KINDS:
            raise ValueError(f"kind must be one of: {', '.join(KINDS)}")
        if action not in ACTIONS:
            raise ValueError(f"action must be one of: {', '.join(ACTIONS)}")
        clean_rule = parse_rule(kind, rule)
        text = str(text or "").strip()
        if not text:
            raise ValueError("text must not be empty")
        if len(self.items) >= self.cfg.max_pending:
            raise ValueError(
                f"schedule cap reached ({self.cfg.max_pending} items) — cancel one first"
            )
        now = self._now()
        if kind == "once":
            if due_ts is None:
                raise ValueError("kind 'once' needs a due time")
            due = float(due_ts)
            if due <= now:
                raise ValueError("due time must be in the future")
        else:
            due = float(due_ts) if due_ts else self.next_after(kind, clean_rule, now)
            if due is None:
                raise ValueError(f"could not compute a next run for {kind!r}")
            if due <= now:  # an explicit due for a recurring row must still be ahead
                due = self.next_after(kind, clean_rule, now) or due
        r = Reminder(id=uuid.uuid4().hex[:8], channel_id=str(channel_id), user_id=user_id,
                     text=text, due=due, created=now, kind=kind,
                     rule=json.dumps(clean_rule, sort_keys=True), action=action)
        self.items.append(r)
        self._insert(r)
        return r

    def cancel(self, rid: str) -> bool:
        found = next((r for r in self.items if r.id == rid), None)
        if found is None:
            return False
        self.items.remove(found)
        self._delete(found.id)
        return True

    def set_enabled(self, rid: str, enabled: bool) -> Reminder | None:
        r = next((x for x in self.items if x.id == rid), None)
        if r is None:
            return None
        r.enabled = bool(enabled)
        if r.enabled and r.kind != "once" and r.due <= self._now():
            try:
                rule = json.loads(r.rule or "{}")
            except json.JSONDecodeError:
                rule = {}
            nxt = self.next_after(r.kind, rule, self._now())
            if nxt:
                r.due = nxt
        self._insert(r)
        return r

    # ---- firing ------------------------------------------------------------

    def _render(self, r: Reminder, late: bool) -> str:
        mention = f"<@{r.user_id}>" if r.user_id else ""
        text = self.cfg.fire_template.format(mention=mention, text=r.text)
        text = " ".join(text.split())  # collapse gaps left by an empty {mention}
        return (self.cfg.late_prefix + text) if late else text

    async def _fire_one(self, r: Reminder, late: bool) -> bool:
        if r.action == "agent" and self.agent is not None:
            try:
                return bool(await self.agent(r.channel_id, r.text))
            except Exception as e:
                log.warning("reminders: agent task %s failed (%s)", r.id, e)
                return False
        if self.sender is None:
            return False
        try:
            return bool(await self.sender(r.channel_id, self._render(r, late)))
        except Exception as e:
            log.warning("reminders: sender failed for %s (%s)", r.id, e)
            return False

    async def fire_due(self) -> int:
        """Fire every enabled item whose time has come; returns how many fired."""
        now = self._now()
        due = [r for r in self.items if r.due <= now and r.enabled]
        for r in due:
            late = r.due < self._boot
            ok = await self._fire_one(r, late)
            r.fires += 1
            r.last_fired = now
            if r.kind == "once":
                self.items.remove(r)
                self._delete(r.id)
            else:
                try:
                    rule = json.loads(r.rule or "{}")
                except json.JSONDecodeError:
                    rule = {}
                nxt = self.next_after(r.kind, rule, now)
                if nxt is None:
                    self.items.remove(r)
                    self._delete(r.id)
                else:
                    r.due = nxt  # never replay a backlog: next occurrence is > now
                    self._insert(r)
            log.info("reminders: %s %s in channel %s%s", "fired" if ok else "failed to fire",
                     r.id, r.channel_id, " (late)" if late else "")
        if due and self.on_change is not None:
            try:
                await self.on_change()
            except Exception as e:
                log.warning("reminders: on_change failed (%s)", e)
        return len(due)

    def next_due(self) -> float | None:
        return min((r.due for r in self.items if r.enabled), default=None)

    # ---- scheduler loop ----------------------------------------------------

    async def run_loop(self) -> None:
        while True:
            await self.fire_due()
            nxt = self.next_due()
            if nxt is None:
                await asyncio.sleep(self.cfg.poll_s)
            else:
                await asyncio.sleep(max(0.05, min(self.cfg.poll_s, nxt - self._now())))

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_loop())
            log.info("reminders: scheduler started (%d pending)", len(self.items))

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    def close(self) -> None:
        """Stop the loop and drop the db handle (shutdown and tests)."""
        self.stop()
        self._conn.close()
