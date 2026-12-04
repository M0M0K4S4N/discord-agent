"""Catch-up digest: progress tracking, scoping, cap, and the one-reply digest."""

from __future__ import annotations

import asyncio

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from bot.catchup import (CatchupRunner, build_prompt, qualifies, render,
                         split_reply)
from bot.history import History

BOT_ID = 999


def _msg(mid, content, author_id=1, bot=False, mentions=(), attachments=()):
    return SimpleNamespace(
        id=mid, content=content,
        author=SimpleNamespace(id=author_id, bot=bot, display_name=f"u{author_id}"),
        mentions=list(mentions), attachments=list(attachments),
        created_at=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
    )


class FakeChannel:
    def __init__(self, cid, msgs=(), last=None):
        self.id = cid
        self._msgs = list(msgs)
        self.last_message_id = last if last is not None else (
            self._msgs[-1].id if self._msgs else None)
        self.sent = []

    def permissions_for(self, _me):
        return SimpleNamespace(read_messages=True, read_message_history=True)

    def history(self, *, limit=None, after=None, oldest_first=None):
        async def gen():
            after_id = after.id if after is not None else 0
            for m in self._msgs:
                if m.id > after_id:
                    yield m
        return gen()

    async def send(self, text):
        msg = SimpleNamespace(content=text, edits=[], reactions=[],
                              add_reaction=None)
        async def _react(r):
            msg.reactions.append(r)
        msg.add_reaction = _react
        async def _edit(content=None, **kw):
            msg.content = content
            msg.edits.append(content)
            return msg
        msg.edit = _edit
        self.sent.append(msg)
        return msg


class FakeThread:
    def __init__(self, tid):
        self.id = tid

    def permissions_for(self, _me):
        return SimpleNamespace(read_messages=True, read_message_history=True)


class FakeGuild:
    def __init__(self, text_channels=(), threads=()):
        self.me = SimpleNamespace(id=BOT_ID)
        self.text_channels = list(text_channels)
        self.threads = list(threads)


def _gateway(hist, *, enabled=True, cap=50, guilds=(), allow=(), live=()):
    runs = []

    async def run(key, prompt, is_admin=False):
        runs.append((key, prompt))
        return "digest reply"

    async def fetch_channel(cid):
        return None

    gw = SimpleNamespace(
        user=SimpleNamespace(id=BOT_ID),
        guilds=list(guilds),
        get_channel=lambda cid: None,
        fetch_channel=fetch_channel,
        cfg=SimpleNamespace(catchup=SimpleNamespace(enabled=enabled, max_per_channel=cap)),
        agent=SimpleNamespace(history=hist, run=run),
        _user_allow=set(allow),
        _live_seen=set(live),
    )
    return gw, runs


def _mention(mid, content=None):
    return _msg(mid, content if content is not None else f"missed {mid}",
                mentions=[SimpleNamespace(id=BOT_ID)])


def test_progress_roundtrip_and_replied_sessions(tmp_path):
    hist = History(tmp_path / "h.db")
    assert hist.catchup_last("42") is None
    hist.catchup_set("42", "5")
    hist.catchup_set("42", "9")  # upsert
    assert hist.catchup_last("42") == "9"
    assert hist.catchup_last("77") is None
    hist.append("42", "assistant", "hi there")
    hist.append("42", "user", "hello")
    assert hist.replied_sessions() == {"42"}


def test_seed_on_first_run(tmp_path):
    hist = History(tmp_path / "h.db")
    ch = FakeChannel(42, last=50)
    gw, runs = _gateway(hist)
    asyncio.run(CatchupRunner(gw)._process(ch, "mention"))
    assert hist.catchup_last("42") == "50"
    assert runs == [] and ch.sent == []  # never replays old history


def test_catchup_failure_marks_trail_and_retries(tmp_path):
    hist = History(tmp_path / "h.db")
    hist.catchup_set("42", "5")
    msgs = [_mention(30)]
    ch = FakeChannel(42, msgs)

    runs = []

    async def run(key, prompt, is_admin=False):
        runs.append((key, prompt))
        raise RuntimeError("llm down")

    gw, _ = _gateway(hist)
    gw.agent.run = run
    try:
        asyncio.run(CatchupRunner(gw)._process(ch, "mention"))
        raised = False
    except RuntimeError:
        raised = True
    assert raised
    assert len(runs) == 1
    assert ch.sent[0].content.startswith("🛰 catch-up")  # trail posted before the run
    assert ch.sent[0].edits[-1].count("⚠️") == 1  # trail marked failed
    assert len(ch.sent) == 1 and ch.sent[0].reactions == []  # no digest, no ✅ react
    assert hist.catchup_last("42") == "5"  # progress NOT advanced -> retry next run


def test_mention_digest_one_reply(tmp_path):
    hist = History(tmp_path / "h.db")
    hist.catchup_set("42", "5")
    msgs = [
        _msg(10, "bot talking", author_id=BOT_ID, bot=True),
        _msg(20, "casual chat"),
        _mention(30),           # content == "30"
        _mention(40),
    ]
    msgs[2].content = "good morning"
    msgs[3].content = "check this"
    ch = FakeChannel(42, msgs)
    gw, runs = _gateway(hist)
    asyncio.run(CatchupRunner(gw)._process(ch, "mention"))
    assert len(runs) == 1
    assert runs[0][0] == "42"
    prompt = runs[0][1]
    assert "good morning" in prompt and "check this" in prompt
    assert "casual chat" not in prompt and "bot talking" not in prompt
    assert ch.sent[0].content.startswith("🛰 catch-up")  # progress trail first
    assert ch.sent[1].content == "digest reply"  # exactly one digest message
    assert ch.sent[0].edits[-1].endswith("✅")
    assert ch.sent[1].reactions == ["✅"]  # confirm react on the digest itself
    assert hist.catchup_last("42") == "40"
    hits = {r["session_key"] for r in hist.search("good morning")}
    assert "42" in hits  # missed messages archived with original content


def test_thread_scope_reads_everything(tmp_path):
    hist = History(tmp_path / "h.db")
    hist.catchup_set("77", "5")
    ch = FakeChannel(77, [_msg(10, "just chatting"), _msg(20, "more chat")])
    gw, runs = _gateway(hist)
    asyncio.run(CatchupRunner(gw)._process(ch, "all"))
    assert len(runs) == 1
    assert "just chatting" in runs[0][1] and "more chat" in runs[0][1]
    assert hist.catchup_last("77") == "20"


def test_cap_keeps_oldest_and_notes_remainder(tmp_path):
    hist = History(tmp_path / "h.db")
    hist.catchup_set("42", "5")
    ch = FakeChannel(42, [_mention(10), _mention(20), _mention(30)])
    gw, runs = _gateway(hist, cap=2)
    asyncio.run(CatchupRunner(gw)._process(ch, "mention"))
    prompt = runs[0][1]
    assert "10" in prompt and "20" in prompt and "30" not in prompt
    assert "remain" in prompt
    assert hist.catchup_last("42") == "20"  # advances only past the digested part


def test_live_seen_messages_are_skipped(tmp_path):
    hist = History(tmp_path / "h.db")
    hist.catchup_set("42", "5")
    ch = FakeChannel(42, [_mention(30)])
    gw, runs = _gateway(hist, live={30})
    asyncio.run(CatchupRunner(gw)._process(ch, "mention"))
    assert runs == [] and ch.sent == []
    assert hist.catchup_last("42") == "5"  # nothing digested, nothing lost


def test_no_new_messages_no_reply(tmp_path):
    hist = History(tmp_path / "h.db")
    hist.catchup_set("42", "99")
    ch = FakeChannel(42, [_mention(30)])
    gw, runs = _gateway(hist)
    asyncio.run(CatchupRunner(gw)._process(ch, "mention"))
    assert runs == [] and ch.sent == []


def test_history_disabled_is_noop(tmp_path):
    gw, runs = _gateway(None)
    gw.agent.history = None
    asyncio.run(CatchupRunner(gw).run())
    assert runs == []


def test_run_scopes_channels(tmp_path):
    hist = History(tmp_path / "h.db")
    hist.append("77", "assistant", "replied here once")
    text = FakeChannel(42, last=7)
    th = FakeThread(77)
    gw, runs = _gateway(hist, guilds=[FakeGuild(text_channels=[text], threads=[th])])
    asyncio.run(CatchupRunner(gw).run())
    assert hist.catchup_last("42") == "7"   # guild channel seeded, mention scope
    assert hist.catchup_last("77") is None  # thread has no last_message_id: skipped


def test_allow_users_filters_strangers():
    m_ok = _msg(1, "hi", author_id=1, mentions=[SimpleNamespace(id=BOT_ID)])
    m_no = _msg(2, "hi", author_id=2, mentions=[SimpleNamespace(id=BOT_ID)])
    assert qualifies(m_ok, BOT_ID, "mention", {1}) is True
    assert qualifies(m_no, BOT_ID, "mention", {1}) is False
    assert qualifies(m_ok, BOT_ID, "mention", set()) is True  # empty = allow all
    assert qualifies(_msg(3, "x", author_id=1, bot=True), BOT_ID, "all", set()) is False


def test_render_includes_author_time_attachments():
    m = _msg(1, "look", attachments=[SimpleNamespace(filename="cat.png")])
    line = render(m)
    assert "u1" in line and "11-20 12:00" in line and "cat.png" in line
    assert build_prompt([line], 0).startswith("You were offline")
    assert "(2 older-arriving" in build_prompt([line], 2)


def test_split_reply_chunks():
    text = "word\n" * 800  # ~4000 chars
    chunks = split_reply(text)
    assert all(len(c) <= 2000 for c in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")
