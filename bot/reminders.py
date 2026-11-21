"""Chat-set reminders: persistent store + asyncio scheduler + time parsing.

The model schedules reminders through the `remind` tools (bot/tools.py); this
module keeps them in `state/reminders.json` (survives restarts) and fires each
one into its originating channel via a `sender` callable supplied by the
gateway — so this file stays discord-free and unit-testable with a fake clock.

Timing contract:
- `due` values accepted by parse_due(): unix seconds (int/float/numeric str)
  or ISO 8601. Bare (naive) datetimes are localized with the configured
  timezone; aware datetimes (offset or trailing Z) are used as given.
- Reminders whose due time passed while the bot was offline fire on the next
  boot with the configured `late_prefix`.
- The scheduler sleeps until the next due time (checked at most every
  `poll_s` seconds); firing failures drop the reminder instead of retrying
  forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import RemindersCfg

log = logging.getLogger("reminders")

Sender = Callable[[str, str], Awaitable[bool]]


@dataclass
class Reminder:
    id: str
    channel_id: str
    user_id: str | None
    text: str
    due: float  # unix seconds
    created: float


class Reminders:
    def __init__(self, path: Path, cfg: RemindersCfg, sender: Sender | None = None,
                 now: Callable[[], float] | None = None):
        self.path = Path(path)
        self.cfg = cfg
        self.sender = sender
        self._now = now or time.time
        try:
            self._tz = ZoneInfo(cfg.tz)
        except Exception:
            log.warning("unknown timezone %r — falling back to UTC", cfg.tz)
            self._tz = timezone.utc
        self._boot = self._now()
        self._task: asyncio.Task | None = None
        self.items: list[Reminder] = []
        self._load()

    # ---- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.items = [Reminder(**row) for row in data if isinstance(row, dict)]
            log.info("reminders: loaded %d pending", len(self.items))
        except Exception as e:
            log.warning("reminders: could not read %s (%s); starting empty", self.path, e)
            self.items = []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(r) for r in self.items], ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.path)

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

    # ---- store operations --------------------------------------------------

    def pending(self) -> list[Reminder]:
        return sorted(self.items, key=lambda r: r.due)

    def add(self, channel_id: str, text: str, due_ts: float,
            user_id: str | None = None) -> Reminder:
        if len(self.items) >= self.cfg.max_pending:
            raise ValueError(
                f"reminder cap reached ({self.cfg.max_pending} pending) — cancel one first"
            )
        if due_ts <= self._now():
            raise ValueError("due time must be in the future")
        r = Reminder(id=uuid.uuid4().hex[:8], channel_id=str(channel_id),
                     user_id=user_id, text=text.strip(), due=float(due_ts),
                     created=self._now())
        self.items.append(r)
        self._save()
        return r

    def cancel(self, rid: str) -> bool:
        found = next((r for r in self.items if r.id == rid), None)
        if found is None:
            return False
        self.items.remove(found)
        self._save()
        return True

    # ---- firing ------------------------------------------------------------

    def _render(self, r: Reminder, late: bool) -> str:
        mention = f"<@{r.user_id}>" if r.user_id else ""
        text = self.cfg.fire_template.format(mention=mention, text=r.text)
        text = " ".join(text.split())  # collapse gaps left by an empty {mention}
        return (self.cfg.late_prefix + text) if late else text

    async def fire_due(self) -> int:
        """Fire every reminder whose time has come; returns how many fired."""
        now = self._now()
        due = [r for r in self.items if r.due <= now]
        for r in due:
            self.items.remove(r)
            late = r.due < self._boot
            line = self._render(r, late)
            ok = False
            if self.sender is not None:
                try:
                    ok = bool(await self.sender(r.channel_id, line))
                except Exception as e:
                    log.warning("reminders: sender failed for %s (%s)", r.id, e)
            if ok:
                log.info("reminders: fired %s in channel %s%s",
                         r.id, r.channel_id, " (late)" if late else "")
            else:
                log.warning("reminders: could not deliver %s to channel %s — dropped",
                            r.id, r.channel_id)
        if due:
            self._save()
        return len(due)

    def next_due(self) -> float | None:
        return min((r.due for r in self.items), default=None)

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
