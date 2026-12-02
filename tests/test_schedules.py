"""Schedules: recurrence rules, the firing loop, and the dashboard endpoints."""

import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.config import DashboardCfg, RemindersCfg
from bot.dashboard import Dashboard, register_routes
from bot.reminders import KINDS, Reminders, parse_rule

BKK = ZoneInfo("Asia/Bangkok")


class FakeClock:
    def __init__(self, t=1000.0):  # 1970-01-01 07:16:40 in Bangkok, a Thursday
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def store(tmp_path):
    clock = FakeClock()
    return Reminders(tmp_path / "reminders.db", RemindersCfg(), now=clock), clock


class Collector:
    def __init__(self):
        self.sent = []

    async def __call__(self, channel, text):
        self.sent.append((channel, text))
        return True


# ---------- rules ----------

def test_parse_rule_validates_each_kind():
    assert parse_rule("once", {}) == {}
    assert parse_rule("daily", {"at": "8:05"}) == {"at": "08:05"}
    assert parse_rule("weekly", {"at": "09:00", "days": [4, 0, 0]}) == {"at": "09:00", "days": [0, 4]}
    assert parse_rule("interval", {"every_min": "15"}) == {"every_min": 15}
    for bad in ({"at": "25:00"}, {"at": "nine"}, {}):
        with pytest.raises(ValueError):
            parse_rule("daily", bad)
    with pytest.raises(ValueError):
        parse_rule("weekly", {"at": "08:00", "days": []})
    with pytest.raises(ValueError):
        parse_rule("weekly", {"at": "08:00", "days": [7]})
    with pytest.raises(ValueError):
        parse_rule("interval", {"every_min": 0})
    with pytest.raises(ValueError):
        parse_rule("cron", {})


def test_unknown_kind_is_named_in_the_error():
    with pytest.raises(ValueError):
        parse_rule("hourly", {})
    assert "interval" in ", ".join(KINDS)


def test_daily_next_run_uses_the_config_timezone(store):
    r, _ = store
    ts = r.next_after("daily", {"at": "08:00"}, 1000.0)
    dt = datetime.fromtimestamp(ts, BKK)
    assert (dt.hour, dt.minute) == (8, 0) and dt.tzinfo == BKK
    # already past 08:00 today → tomorrow
    nxt = r.next_after("daily", {"at": "08:00"}, ts)
    assert datetime.fromtimestamp(nxt, BKK).day == 2


def test_weekly_picks_the_requested_weekdays(store):
    r, _ = store
    thu = r.next_after("weekly", {"at": "09:00", "days": [3]}, 1000.0)  # 1970-01-01 is a Thursday
    assert datetime.fromtimestamp(thu, BKK).weekday() == 3
    mon = r.next_after("weekly", {"at": "09:00", "days": [0]}, 1000.0)
    assert datetime.fromtimestamp(mon, BKK).weekday() == 0
    assert mon > thu


def test_interval_adds_the_gap(store):
    r, _ = store
    assert r.next_after("interval", {"every_min": 15}, 1000.0) == 1000 + 900


def test_recurring_add_computes_its_own_due(store):
    r, _ = store
    item = r.add("42", "standup", kind="daily", rule={"at": "08:00"}, action="agent")
    assert item.kind == "daily" and item.action == "agent" and item.due > 1000
    assert item.enabled and item.fires == 0


def test_once_still_needs_a_future_due(store):
    r, _ = store
    with pytest.raises(ValueError):
        r.add("42", "x", kind="once")


# ---------- firing ----------

def test_once_fires_then_disappears(store):
    r, clock = store
    sender = Collector()
    r.sender = sender
    r.add("42", "drink water", 1100, user_id="7")
    clock.advance(200)
    assert asyncio.run(r.fire_due()) == 1
    assert r.pending() == []
    assert sender.sent == [("42", "⏰ <@7> drink water")]


def test_late_once_is_prefixed_after_a_restart(tmp_path):
    first = Reminders(tmp_path / "r.db", RemindersCfg(), now=FakeClock(1000.0))
    first.add("42", "late thing", 1500)
    first.close()
    # the bot was down when it was due; a fresh process boots at 3000
    second = Reminders(tmp_path / "r.db", RemindersCfg(), now=FakeClock(3000.0))
    sender = Collector()
    second.sender = sender
    assert asyncio.run(second.fire_due()) == 1
    assert sender.sent[0][1].startswith("(late — fired after restart)")
    assert second.pending() == []


def test_recurring_reschedules_instead_of_deleting(store):
    r, clock = store
    sender = Collector()
    r.sender = sender
    first_due = r.next_after("daily", {"at": "08:00"}, 1000.0)
    item = r.add("42", "daily note", kind="daily", rule={"at": "08:00"})
    clock.t = first_due + 1
    assert asyncio.run(r.fire_due()) == 1
    rows = r.pending()
    assert len(rows) == 1 and rows[0].id == item.id
    assert rows[0].fires == 1 and rows[0].due > clock.t
    assert len(sender.sent) == 1


def test_missed_recurring_runs_do_not_replay(store):
    r, clock = store
    sender = Collector()
    r.sender = sender
    r.add("42", "tick", kind="interval", rule={"every_min": 5})
    clock.advance(60 * 60 * 5)  # an hour of downtime
    asyncio.run(r.fire_due())
    assert len(sender.sent) == 1
    assert r.pending()[0].due > clock.t


def test_agent_schedules_call_the_agent_without_the_template(store):
    r, clock = store
    sender, prompts = Collector(), Collector()
    r.sender, r.agent = sender, prompts
    r.add("42", "summarize the news", 1100, kind="once", action="agent")
    clock.advance(200)
    asyncio.run(r.fire_due())
    assert prompts.sent == [("42", "summarize the news")]
    assert sender.sent == []


def test_paused_items_do_not_fire_and_resume_skips_the_past(store):
    r, clock = store
    sender = Collector()
    r.sender = sender
    item = r.add("42", "x", kind="interval", rule={"every_min": 5})
    due = item.due
    r.set_enabled(item.id, False)
    clock.t = due + 60
    assert asyncio.run(r.fire_due()) == 0 and sender.sent == []
    back = r.set_enabled(item.id, True)
    assert back.enabled and back.due > clock.t


def test_cap_is_enforced(store):
    r, _ = store
    for i in range(r.cfg.max_pending):
        r.add("42", f"x{i}", 5000 + i)
    with pytest.raises(ValueError) as e:
        r.add("42", "one too many", 9000)
    assert "cap" in str(e.value)


def test_public_view_is_json_safe(store):
    r, _ = store
    r.add("42", "weekly thing", kind="weekly", rule={"at": "09:00", "days": [1]})
    row = r.public()[0]
    assert row["kind"] == "weekly" and row["rule"] == {"at": "09:00", "days": [1]}
    assert row["action"] == "say" and row["enabled"] is True and row["fires"] == 0


def test_migration_adds_columns_to_an_old_table(tmp_path):
    import sqlite3
    db = tmp_path / "reminders.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE reminders (id TEXT PRIMARY KEY, channel_id TEXT NOT NULL,
            user_id TEXT, text TEXT NOT NULL, due REAL NOT NULL, created REAL NOT NULL);
        INSERT INTO reminders VALUES ('old', '42', NULL, 'legacy row', 5000, 10);
    """)
    con.commit()
    con.close()
    r = Reminders(db, RemindersCfg(), now=FakeClock())
    row = r.pending()[0]
    assert (row.id, row.kind, row.action, row.enabled) == ("old", "once", "say", True)


# ---------- dashboard endpoints ----------

def _app(dash):
    app = web.Application()
    register_routes(app, dash)
    return TestClient(TestServer(app))


def test_dashboard_can_add_cancel_and_toggle(tmp_path):
    clock = FakeClock()
    dash = Dashboard.open(DashboardCfg(db=str(tmp_path / "d.db")), tmp_path / "d.db")
    rem = Reminders(tmp_path / "r.db", RemindersCfg(), now=clock)
    dash.attach_schedules(rem)

    async def drive():
        cli = _app(dash)
        await cli.start_server()
        try:
            empty = await (await cli.get("/api/dash/state")).json()
            assert empty["schedules"] == [] and empty["schedules_max"] == 20

            ws = await cli.ws_connect("/api/dash/ws")
            await ws.receive_json(timeout=5)  # hello state

            bad = await cli.post("/api/dash/schedule/add",
                                 json={"text": "x", "channel_id": "abc"})
            assert bad.status == 400 and "channel_id" in (await bad.json())["error"]

            resp = await cli.post("/api/dash/schedule/add", json={
                "text": "daily standup", "channel_id": "42", "kind": "daily",
                "rule": {"at": "08:00"}, "action": "agent"})
            assert resp.status == 200
            item = (await resp.json())["schedule"]
            assert item["kind"] == "daily" and item["action"] == "agent"
            pushed = [await ws.receive_json(timeout=5) for _ in range(1)]
            assert pushed[0]["type"] == "schedules" and len(pushed[0]["schedules"]) == 1

            listing = await (await cli.get("/api/dash/schedules")).json()
            assert [s["id"] for s in listing["schedules"]] == [item["id"]]

            off = await cli.post("/api/dash/schedule/toggle",
                                 json={"id": item["id"], "enabled": False})
            assert off.status == 200 and (await off.json())["schedule"]["enabled"] is False

            gone = await cli.post("/api/dash/schedule/cancel", json={"id": item["id"]})
            assert gone.status == 200 and (await gone.json())["ok"] is True
            again = await cli.post("/api/dash/schedule/cancel", json={"id": item["id"]})
            assert again.status == 404
            await ws.close()
        finally:
            await cli.close()

    asyncio.run(drive())
    dash.close()


def test_dashboard_schedule_routes_need_a_store(tmp_path):
    dash = Dashboard.open(DashboardCfg(db=str(tmp_path / "d.db")), tmp_path / "d.db")

    async def drive():
        cli = _app(dash)
        await cli.start_server()
        try:
            resp = await cli.post("/api/dash/schedule/add",
                                  json={"text": "x", "channel_id": "42", "due": 9999,
                                        "kind": "once"})
            assert resp.status == 400 and "reminders are disabled" in (await resp.json())["error"]
            state = await (await cli.get("/api/dash/state")).json()
            assert state["schedules"] == [] and state["schedules_max"] == 0
        finally:
            await cli.close()

    asyncio.run(drive())
    dash.close()
