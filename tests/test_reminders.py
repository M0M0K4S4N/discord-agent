"""Tests for the reminders store, scheduler and tools."""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import (AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg,
                        MemoryCfg, RemindersCfg, SessionsCfg, StatsCfg,
                        ToolsCfg, WebUICfg)
from bot.mcp_bridge import MCPManager
from bot.reminders import Reminders
from bot.tools import ToolContext, ToolRegistry, ToolSession, set_tool_session


class FakeClock:
    """Injectable clock so scheduling tests don't sleep."""

    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def store(tmp_path):
    clock = FakeClock(1000.0)
    return Reminders(tmp_path / "reminders.db", RemindersCfg(), now=clock), clock


def test_add_and_pending(store):
    r, _ = store
    r.add("42", "water the plants", 2000, user_id="7")
    r.add("42", "standup", 1500)
    pending = r.pending()
    assert [x.text for x in pending] == ["standup", "water the plants"]  # due order
    assert pending[0].user_id is None and pending[1].user_id == "7"


def test_persistence_roundtrip(store):
    r, _ = store
    r.add("42", "hello", 1500, user_id="7")
    r2 = Reminders(r.path, r.cfg, now=r._now)
    assert len(r2.pending()) == 1
    assert r2.pending()[0].id == r.pending()[0].id


def test_cancel(store):
    r, _ = store
    item = r.add("42", "x", 1500)
    assert r.cancel(item.id) is True
    assert r.cancel(item.id) is False  # second time: nothing to cancel
    assert r.pending() == []


def test_reject_past_due(store):
    r, _ = store
    with pytest.raises(ValueError):
        r.add("42", "x", 999)  # clock says 1000


def test_cap(store):
    r, _ = store
    r.cfg.max_pending = 2
    r.add("42", "a", 1500)
    r.add("42", "b", 1600)
    with pytest.raises(ValueError, match="cap reached"):
        r.add("42", "c", 1700)


def test_parse_due_unix(store):
    r, _ = store
    assert r.parse_due(123) == 123.0
    assert r.parse_due("123") == 123.0
    assert r.parse_due(123.5) == 123.5


def test_parse_due_aware_iso(store):
    r, _ = store
    dt = datetime(2026, 1, 1, 9, 0, tzinfo=timezone(timedelta(hours=7)))
    assert r.parse_due("2026-01-01T09:00:00+07:00") == dt.timestamp()
    assert r.parse_due("2026-01-01T02:00:00Z") == dt.timestamp()  # same instant


def test_parse_due_bare_uses_cfg_tz(store):
    r, _ = store
    r.cfg.tz = "Asia/Bangkok"
    r._tz = __import__("zoneinfo").ZoneInfo("Asia/Bangkok")
    expected = datetime(2026, 1, 1, 9, 0, tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Bangkok")).timestamp()
    assert r.parse_due("2026-01-01T09:00:00") == expected


def test_parse_due_invalid(store):
    r, _ = store
    for bad in ("not a time", None, [], True):
        with pytest.raises(ValueError):
            r.parse_due(bad)


def test_fire_due_render_and_persist(store):
    r, clock = store
    sent = []

    async def sender(channel_id, text):
        sent.append((channel_id, text))
        return True

    r.sender = sender
    a = r.add("42", "ping me", 1050, user_id="7")
    clock.advance(100)  # past due
    fired = asyncio.run(r.fire_due())
    assert fired == 1
    assert sent == [("42", "⏰ <@7> ping me")]
    assert r.pending() == []  # removed and persisted
    n = r._conn.execute("SELECT COUNT(*) FROM reminders").fetchone()[0]
    assert n == 0
    assert a.id  # sanity


def test_fire_late_prefix_after_restart(store):
    r, clock = store

    async def sender(cid, text):
        return True

    r.sender = sender
    r.add("42", "old one", 1050)
    clock.advance(2000)  # way past due AND past the boot time recorded at add()
    sent = []

    async def sender(cid, text):
        sent.append(text)
        return True

    r2 = Reminders(r.path, r.cfg, now=clock)  # simulate restart: new boot timestamp
    r2.sender = sender
    asyncio.run(r2.fire_due())
    assert sent == ["(late — fired after restart) ⏰ old one"]
    assert r2.pending() == []


def test_scheduler_loop_fires_without_sleeping_forever(store):
    r, clock = store
    sent = []

    async def sender(cid, text):
        sent.append(text)
        return True

    r.sender = sender
    r.cfg.poll_s = 0.05
    r.add("42", "soon", 1010)

    async def drive():
        task = asyncio.create_task(r.run_loop())
        for _ in range(10):  # fake clock only moves when we tick it
            await asyncio.sleep(0.05)
            clock.advance(10)
        task.cancel()

    asyncio.run(drive())
    assert sent == ["⏰ soon"]


def test_sender_failure_drops_not_retries(store):
    r, clock = store
    calls = []

    async def sender(cid, text):
        calls.append(cid)
        return False  # channel gone

    r.sender = sender
    r.add("42", "x", 1050)
    clock.advance(100)
    asyncio.run(r.fire_due())
    asyncio.run(r.fire_due())
    assert len(calls) == 1  # not retried on the next wake-up


# ---------- tools ----------

def make_registry(tmp_path, store=None, reminders_cfg=None):
    """Full registry like tests/test_agent.py, plus reminders + a tool session."""
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(), agent=AgentCfg(),
        tools=ToolsCfg(),
        identity=IdentityCfg(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md"),
        memory=MemoryCfg(), sessions=SessionsCfg(), state_dir=tmp_path / "state",
        stats=StatsCfg(), stats_db=tmp_path / "state/stats.db", webui=WebUICfg(),
        skills_dirs=[tmp_path / "skills"], mcp_servers={}, workspace=tmp_path / "ws",
        reminders=reminders_cfg or RemindersCfg(),
    )
    ctx = ToolContext(cfg=cfg, workspace=cfg.workspace, skills=None,
                      mcp=MCPManager({}, 30), reminders=store)
    reg = ToolRegistry(ctx)
    reg.rebuild()
    token = set_tool_session(ToolSession("42", "7"))
    return reg, token


def test_remind_tool_schedules_with_session_channel(tmp_path, store):
    r, _ = store
    reg, _ = make_registry(tmp_path, store=r)
    out = asyncio.run(reg.dispatch("remind", {"due": "2050-01-01T09:00:00+07:00",
                                              "text": "hi"}, False))
    assert "scheduled reminder #" in out
    assert "in channel 42" in out


def test_remind_tool_missing_due(tmp_path, store):
    r, _ = store
    reg, _ = make_registry(tmp_path, store=r)
    out = asyncio.run(reg.dispatch("remind", {"due": "bogus", "text": "hi"}, False))
    assert out.startswith("ERROR: bad 'due'")


def test_remind_tool_placeholder_channel_falls_back(tmp_path, store):
    r, _ = store
    reg, _ = make_registry(tmp_path, store=r)
    out = asyncio.run(reg.dispatch("remind", {"due": 9999999999, "text": "hi",
                                              "channel_id": "this"}, False))
    assert "in channel 42" in out  # session channel wins over a placeholder word


def test_remind_tool_mention_style_channel(tmp_path, store):
    r, _ = store
    reg, _ = make_registry(tmp_path, store=r)
    out = asyncio.run(reg.dispatch("remind", {"due": 9999999999, "text": "hi",
                                              "channel_id": "<#777>"}, False))
    assert "in channel 777" in out


def test_remind_tool_enabled_flag_controls_registration(tmp_path, store):
    r, _ = store
    reg, _ = make_registry(tmp_path, store=r,
                           reminders_cfg=RemindersCfg(enabled=False))
    assert all(t.name != "remind" for t in reg.tools)
    reg2, _ = make_registry(tmp_path, store=r)  # default: enabled
    assert {t.name for t in reg2.tools} >= {"remind", "remind_list", "remind_cancel"}


def test_remind_list_and_cancel(tmp_path, store):
    r, _ = store
    reg, _ = make_registry(tmp_path, store=r)
    out = asyncio.run(reg.dispatch("remind_list", {}, False))
    assert out == "(no pending reminders)"
    asyncio.run(reg.dispatch("remind", {"due": 9999999999, "text": "stand by"}, False))
    listing = asyncio.run(reg.dispatch("remind_list", {}, False))
    rid = listing.split("#")[1].split()[0]
    assert "stand by" in listing
    out = asyncio.run(reg.dispatch("remind_cancel", {"id": rid}, False))
    assert out.startswith("cancelled reminder #")
    assert asyncio.run(reg.dispatch("remind_cancel", {"id": rid}, False)).startswith("no pending")


def test_migrates_legacy_json(tmp_path):
    clock = FakeClock(1000.0)
    legacy = tmp_path / "reminders.json"
    legacy.write_text(json.dumps([{
        "id": "abc12345", "channel_id": "42", "user_id": "7",
        "text": "old one", "due": 1050.0, "created": 1000.0,
    }]), encoding="utf-8")
    r = Reminders(tmp_path / "reminders.db", RemindersCfg(), now=clock)
    pend = r.pending()
    assert len(pend) == 1 and pend[0].id == "abc12345" and pend[0].text == "old one"
    assert not legacy.exists() and (tmp_path / "reminders.json.imported").exists()
    r2 = Reminders(tmp_path / "reminders.db", RemindersCfg(), now=clock)  # no double import
    assert len(r2.pending()) == 1
