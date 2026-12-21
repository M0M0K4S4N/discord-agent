"""Catch-up digest: read what was posted while the bot was offline.

Discord's gateway does not replay events after a disconnect, so on the
first READY after startup we walk the channels the bot is active in and
collect everything posted since the last processed message id (tracked
per channel in the history db). Scope:

- guild text channels  -> only messages that @mention the bot
- threads the bot has replied in (active or archived) -> every user message
- DM channels the bot has replied in -> every user message

Each affected channel gets exactly ONE reply: the missed messages are
folded into the channel session as a single prompt (one LLM call), sent
once, logged to the permanent history, and the progress marker advances.
Progress is seeded on the very first run so old messages are never
replayed retroactively.

Requires the permanent history log (progress lives in history.db); if
history is disabled, catch-up is a no-op.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord

from .turns import STOP_ACK, SessionTurns, is_stop_request

log = logging.getLogger("catchup")

# channels whose messages are already answered by the live pipeline
LIVE_SEEN_LIMIT = 50000


def qualifies(m: Any, bot_id: int, scope: str, allow_users: set[int]) -> bool:
    """Should this live-fetched message be part of the catch-up digest?"""
    if m.author.bot or m.author.id == bot_id:
        return False
    if allow_users and m.author.id not in allow_users:
        return False  # the live pipeline ignores them too
    if not getattr(m, "attachments", None) and is_stop_request(m.content, bot_id):
        return False  # stop applies only to work running at the time of delivery
    if scope == "mention":
        return any(x.id == bot_id for x in m.mentions)
    return True


def render(m: Any) -> str:
    """One missed message -> one line for the digest prompt."""
    author = getattr(m.author, "display_name", None) or str(m.author)
    when = m.created_at.strftime("%m-%d %H:%M")
    parts = [(m.content or "").strip()]
    for att in getattr(m, "attachments", None) or []:
        parts.append(f"[attachment: {att.filename}]")
    body = "\n".join(p for p in parts if p) or "(no text)"
    return f"{author} ({when}): {body}"


def build_prompt(lines: list[str], remaining: int) -> str:
    note = (
        f"\n({remaining} older-arriving messages remain and will be read on the "
        "next catch-up; do not mention them.)\n" if remaining else "\n"
    )
    return (
        "You were offline; the following messages arrived while you were away. "
        "Read them all, then write ONE reply that acknowledges the conversation, "
        "answers whatever can be answered, and points out anything that needs "
        "follow-up. Do not reply to each message individually."
        + note
        + "\n".join(f"- {x}" for x in lines)
    )


def split_reply(text: str, limit: int = 2000) -> list[str]:
    """Split a digest reply into Discord-safe chunks (same rule as gateway)."""
    out: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        out.append(text)
    return out or ["(empty)"]


class CatchupRunner:
    """Runs once per process, on the first READY."""

    def __init__(self, gateway: Any, turns: SessionTurns | None = None):
        self.g = gateway
        self._turns = turns if turns is not None else SessionTurns()
        self._started = False

    # -- wiring -----------------------------------------------------------
    def _history(self):
        return getattr(self.g.agent, "history", None)

    def _allow_users(self) -> set[int]:
        return {int(x) for x in getattr(self.g, "_user_allow", set()) or set()}

    def start(self) -> None:
        """Fire-and-forget the catch-up task (idempotent across READYs)."""
        if self._started:
            return
        self._started = True
        asyncio.create_task(self._safe_run())

    async def _safe_run(self) -> None:
        try:
            await self.run()
        except Exception:
            log.exception("catch-up run failed")

    async def run(self) -> None:
        cfg = self.g.cfg.catchup
        if not cfg.enabled or self._history() is None:
            return
        log.info("catch-up: scanning channels for missed messages")
        for channel, scope in await self._channels():
            try:
                await self._process(channel, scope)
            except Exception:
                log.exception("catch-up failed for channel %s", getattr(channel, "id", "?"))
        log.info("catch-up: done")

    # -- channel discovery ------------------------------------------------
    async def _channels(self) -> list[tuple[Any, str]]:
        """(channel, scope) pairs to scan. Guild channels are mention-only;
        threads and DMs the bot ever replied in are read fully.
        The gateway IS the discord client (AgentBot)."""
        hist = self._history()
        replied = hist.replied_sessions()
        out: list[tuple[Any, str]] = []
        client = self.g
        for guild in client.guilds:
            me = guild.me
            for ch in guild.text_channels:
                perms = ch.permissions_for(me)
                if perms.read_messages and perms.read_message_history:
                    out.append((ch, "mention"))
            for th in guild.threads:
                if str(th.id) not in replied:
                    continue
                if th.permissions_for(me).read_message_history:
                    out.append((th, "all"))
        # DM channels and archived threads: fetchable by id even when not cached
        covered = {ch.id for ch, _ in out}
        for key in sorted(replied):
            if not key.isdigit() or int(key) in covered:
                continue
            try:
                ch = await client.fetch_channel(int(key))
            except discord.HTTPException:
                continue
            if isinstance(ch, (discord.DMChannel, discord.Thread)):
                out.append((ch, "all"))
        return out

    # -- per-channel digest ------------------------------------------------
    async def _process(self, channel: Any, scope: str) -> None:
        hist = self._history()
        cfg = self.g.cfg.catchup
        key = str(channel.id)

        last = hist.catchup_last(key)
        if last is None:
            seed = getattr(channel, "last_message_id", None)
            if seed:
                hist.catchup_set(key, str(seed))
            return  # first run: never replay history retroactively

        bot_id = self.g.user.id
        fetched: list[Any] = []
        async for m in channel.history(
            limit=cfg.max_per_channel + 1,
            after=discord.Object(id=int(last)),
            oldest_first=True,
        ):
            if m.id in getattr(self.g, "_live_seen", set()):
                continue  # the live pipeline already answered this one
            if qualifies(m, bot_id, scope, self._allow_users()):
                fetched.append(m)
        if not fetched:
            return

        remaining = 0
        if len(fetched) > cfg.max_per_channel:  # keep the oldest cap worth
            remaining = len(fetched) - cfg.max_per_channel
            fetched = fetched[: cfg.max_per_channel]

        log.info("catch-up: %d missed message(s) in channel %s", len(fetched), key)
        prompt = build_prompt([render(m) for m in fetched], remaining)
        with self._turns.track(key):
            await self._answer(channel, key, prompt, len(fetched))

        # Explicitly stopped digests also advance: never replay a stopped tool run.
        for m in fetched:
            hist.append(key, "user", render(m), ts=m.created_at.timestamp())
        hist.catchup_set(key, str(fetched[-1].id))

    async def _answer(self, channel: Any, key: str, prompt: str, count: int) -> None:
        trail: Any = None
        try:
            trail = await channel.send(
                f"🛰 catch-up — กำลังอ่านข้อความที่พลาดไป {count} ข้อความ…")
            reply = await self.g.agent.run(key, prompt)
            first_msg = None
            for chunk in split_reply(reply):
                sent = await channel.send(chunk)
                first_msg = first_msg or sent
            if first_msg is not None:
                try:
                    await first_msg.add_reaction("✅")
                except discord.HTTPException:
                    pass
            if trail is not None:
                await trail.edit(
                    content=f"🛰 catch-up — ตอบกลับข้อความที่พลาด {count} ข้อความแล้ว ✅")
        except asyncio.CancelledError:
            if trail is not None:
                try:
                    await trail.edit(content=STOP_ACK)
                except discord.HTTPException:
                    pass
            raise
        except Exception:
            if trail is not None:
                try:
                    await trail.edit(
                        content="🛰 catch-up — ล้มเหลว ⚠️ จะลองใหม่ในรอบถัดไป")
                except discord.HTTPException:
                    pass
            raise
