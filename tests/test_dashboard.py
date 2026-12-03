"""Dashboard store, validation, WebSocket fan-out and routes."""

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.config import DashboardCfg
from bot.dashboard import (ACCENTS, WIDGET_TYPES, Dashboard, DashboardHub,
                           DashboardStore, normalize_widget, register_routes)


@pytest.fixture()
def store(tmp_path):
    s = DashboardStore(tmp_path / "dash.db", max_widgets=3, notify_keep=4)
    yield s
    s.close()


@pytest.fixture()
def dash(tmp_path):
    d = Dashboard.open(DashboardCfg(db=str(tmp_path / "dash.db")), tmp_path / "dash.db")
    yield d
    d.close()


class FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send_str(self, text):
        if self.closed:
            raise RuntimeError("closed")
        self.sent.append(json.loads(text))


# ---------- validation ----------

def test_valid_types_and_accents_are_advertised():
    assert "metric" in WIDGET_TYPES and "table" in WIDGET_TYPES
    assert set(ACCENTS) >= {"cyan", "magenta"}


def test_unknown_type_lists_the_valid_ones():
    with pytest.raises(ValueError) as e:
        normalize_widget({"key": "x", "type": "pie", "title": "X"})
    assert "valid:" in str(e.value) and "bars" in str(e.value)


@pytest.mark.parametrize("key", ["", "UPPER!", "a" * 49, "bad!key"])
def test_bad_keys_rejected(key):
    with pytest.raises(ValueError):
        normalize_widget({"key": key, "type": "metric", "payload": {"value": 1}})


def test_keys_are_slugified():
    assert normalize_widget({"key": "CPU Load", "type": "metric",
                             "payload": {"value": 1}})["key"] == "cpu-load"


def test_bad_width_and_accent_rejected():
    with pytest.raises(ValueError):
        normalize_widget({"key": "a", "type": "metric", "payload": {"value": 1}, "w": 13})
    with pytest.raises(ValueError):
        normalize_widget({"key": "a", "type": "metric", "payload": {"value": 1}, "w": 0})
    with pytest.raises(ValueError):
        normalize_widget({"key": "a", "type": "metric", "payload": {"value": 1}, "accent": "pink"})
    assert normalize_widget({"key": "a", "type": "metric", "payload": {"value": 1},
                             "w": 5})["w"] == 5  # any span 1..12


def test_payload_shapes_are_trimmed_and_coerced():
    w = normalize_widget({"key": "s", "type": "stats",
                          "payload": {"items": [{"label": "CPU", "value": 12},
                                                {"label": "RAM"}]}})
    assert w["payload"]["items"][0]["value"] == "12"
    assert w["payload"]["items"][1]["value"] == "—"
    bars = normalize_widget({"key": "b", "type": "bars",
                             "payload": {"items": [{"label": "Mon", "value": "3"}]}})
    assert bars["payload"]["items"][0]["value"] == 3.0
    assert bars["payload"]["max"] is None


def test_payload_errors_are_actionable():
    with pytest.raises(ValueError, match="at least 2 numbers"):
        normalize_widget({"key": "l", "type": "line", "payload": {"series": [1]}})
    with pytest.raises(ValueError, match="non-empty list of lists"):
        normalize_widget({"key": "t", "type": "table", "payload": {"columns": ["a"], "rows": []}})
    with pytest.raises(ValueError, match="columns supports at most"):
        normalize_widget({"key": "t", "type": "table",
                          "payload": {"columns": list("abcdefghi"), "rows": [["1"]]}})
    with pytest.raises(ValueError, match="must be a number"):
        normalize_widget({"key": "b", "type": "bars", "payload": {"items": [{"value": "x"}]}})


def test_payload_accepts_a_json_string():
    w = normalize_widget({"key": "m", "type": "metric",
                          "payload": '{"value": 7, "unit": "msg"}'})
    assert w["payload"] == {"value": "7", "unit": "msg", "delta": "", "trend": ""}
    with pytest.raises(ValueError, match="not valid JSON"):
        normalize_widget({"key": "m", "type": "metric", "payload": "{nope"})


# ---------- store ----------

def test_upsert_appends_then_updates_in_place(store):
    first = store.save({"key": "cpu", "type": "metric", "title": "CPU",
                        "payload": {"value": 10}})
    second = store.save({"key": "ram", "type": "metric", "payload": {"value": 20}})
    assert first["pos"] == 1 and second["pos"] == 2

    again = store.save({"key": "cpu", "payload": {"value": 55}})
    assert again["pos"] == 1 and again["payload"]["value"] == "55"
    assert again["type"] == "metric" and again["title"] == "CPU"  # merged, not reset
    assert store.count() == 2


def test_max_widgets_is_enforced(store):
    for i in range(3):
        store.save({"key": f"w{i}", "type": "metric", "payload": {"value": i}})
    with pytest.raises(ValueError, match="dashboard is full"):
        store.save({"key": "w9", "type": "metric", "payload": {"value": 9}})
    store.remove("w0")
    assert store.save({"key": "w9", "type": "metric", "payload": {"value": 9}})["key"] == "w9"


def test_remove_and_clear(store):
    store.save({"key": "a", "type": "metric", "payload": {"value": 1}})
    store.save({"key": "b", "type": "metric", "payload": {"value": 2}})
    assert store.remove("a") is True
    assert store.remove("a") is False
    assert store.clear() == 1
    assert store.widgets() == []


def test_notifications_ring_buffer_and_levels(store):
    for i in range(6):
        store.notify(f"n{i}", level="success")
    rows = store.notifications(10)
    assert [r["title"] for r in rows] == ["n5", "n4", "n3", "n2"]  # keep=4, newest first
    with pytest.raises(ValueError, match="level must be"):
        store.notify("x", level="loud")
    with pytest.raises(ValueError, match="title is required"):
        store.notify("  ")


# ---------- hub + service ----------

def test_hub_broadcast_drops_dead_sockets():
    async def drive():
        hub, good, dead = DashboardHub(), FakeWS(), FakeWS()
        dead.closed = True
        await hub.add(good)
        await hub.add(dead)
        assert await hub.broadcast({"type": "ping"}) == 1
        assert good.sent == [{"type": "ping"}]
        assert dead not in hub.clients
    asyncio.run(drive())


def test_service_broadcasts_save_remove_notify(dash):
    async def drive():
        ws = FakeWS()
        await dash.hub.add(ws)
        w = await dash.save({"key": "up", "type": "metric", "payload": {"value": 1}})
        assert ws.sent[-1] == {"type": "widget", "widget": w}
        assert await dash.remove("up") is True
        assert ws.sent[-1] == {"type": "remove", "key": "up"}
        note = await dash.notify("done", "build finished", "success")
        assert ws.sent[-1] == {"type": "notify", "notification": note}
        state = dash.state()
        assert state["widgets"] == [] and state["notifications"][0]["title"] == "done"
    asyncio.run(drive())


def test_tool_handlers_roundtrip(tmp_path):
    from bot.dashboard import _dash_delete, _dash_notify, _dash_put, _dash_widgets

    class Ctx:
        pass

    ctx = Ctx()
    ctx.dashboard = Dashboard.open(DashboardCfg(db=str(tmp_path / "d.db")), tmp_path / "d.db")

    async def drive():
        out = await _dash_put(ctx, key="cpu", type="metric", title="CPU",
                              payload={"value": 42, "unit": "%"})
        assert "saved 'cpu'" in out
        bad = await _dash_put(ctx, key="cpu", type="pie", payload={})
        assert bad.startswith("ERROR:") and "valid:" in bad
        assert "cpu [metric]" in await _dash_widgets(ctx)
        assert "notified (warn)" in await _dash_notify(ctx, title="hot", level="warn")
        assert await _dash_delete(ctx, key="cpu") == "removed 'cpu'"
        assert "no widget" in await _dash_delete(ctx, key="cpu")
    asyncio.run(drive())
    ctx.dashboard.close()


def test_tool_handlers_report_disabled_dashboard():
    from bot.dashboard import _dash_notify

    class Ctx:
        dashboard = None

    assert asyncio.run(_dash_notify(Ctx(), title="x")).startswith("ERROR: dashboard is disabled")


# ---------- HTTP + WebSocket ----------

def test_routes_and_live_push(dash):
    async def drive():
        app = web.Application()
        register_routes(app, dash)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            page = await client.get("/dash")
            assert page.status == 200
            html = await page.text()
            assert "AGENT // DASHBOARD" in html
            assert "/dash/app.js" in html and "/dash/app.css" in html
            assert "__CSS_V__" not in html and "__JS_V__" not in html

            js = await (await client.get("/dash/app.js?token=tok")).text()
            assert "api/dash/ws" in js and '"tok"' in js
            assert "__TOKEN__" not in js and "__REFRESH_S__" not in js
            css = await client.get("/dash/app.css")
            assert css.status == 200 and "text/css" in css.headers["Content-Type"]

            empty = await (await client.get("/api/dash/state")).json()
            assert empty["widgets"] == [] and empty["max_widgets"] == 40

            ws = await client.ws_connect("/api/dash/ws")
            hello = await ws.receive_json(timeout=5)
            assert hello["type"] == "state"

            resp = await client.post("/api/dash/widget", json={
                "key": "cpu", "type": "metric", "title": "CPU", "payload": {"value": 12}})
            assert resp.status == 200 and (await resp.json())["ok"] is True
            event = await ws.receive_json(timeout=5)
            assert event["type"] == "widget" and event["widget"]["key"] == "cpu"

            bad = await client.post("/api/dash/widget", json={"key": "x", "type": "pie"})
            assert bad.status == 400 and "valid:" in (await bad.json())["error"]

            note = await client.post("/api/dash/notify", json={"title": "hi", "level": "info"})
            assert note.status == 200
            assert (await ws.receive_json(timeout=5))["type"] == "notify"
            assert (await client.post("/api/dash/notify", json={})).status == 400

            state = await (await client.get("/api/dash/state")).json()
            assert len(state["widgets"]) == 1 and state["notifications"][0]["title"] == "hi"

            deleted = await client.post("/api/dash/delete", json={"key": "cpu"})
            assert (await deleted.json())["ok"] is True
            assert (await ws.receive_json(timeout=5))["type"] == "remove"

            closed = await client.post("/api/dash/clear", json={})
            assert (await closed.json())["removed"] == 0
            await ws.close()
        finally:
            await client.close()
    asyncio.run(drive())


def test_client_js_parses(tmp_path):
    """web/dash.js is the whole client; a stray quote breaks the whole dashboard."""
    import shutil
    import subprocess

    from bot.dashboard import JS_SRC

    js = JS_SRC.replace("__TOKEN__", '""').replace("__REFRESH_S__", "15")
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    path = tmp_path / "page.js"
    path.write_text(js)
    proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_page_renders_widgets_from_the_store(dash):
    dash.store.save({"key": "q", "type": "list", "title": "Queue",
                     "payload": {"items": [{"title": "one"}]}})

    async def drive():
        app = web.Application()
        register_routes(app, dash)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            state = await (await client.get("/api/dash/state")).json()
            assert state["widgets"][0]["key"] == "q"
            assert state["live_refresh_s"] == 15
        finally:
            await client.close()
    asyncio.run(drive())




def test_page_dismisses_the_panel_on_outside_click(tmp_path):
    from bot.dashboard import JS_SRC
    assert "document.addEventListener('click'" in JS_SRC
    assert "panel.contains(e.target)" in JS_SRC       # clicks inside keep it open
    assert "bell.contains(e.target)" in JS_SRC        # clicks on the bell still toggle


# ---------- notification read state ----------

def test_mark_read_and_unread_count(store):
    a = store.notify("done", "build", "success")
    store.notify("hot", "", "warn")
    assert store.unread() == 2
    assert store.mark_read() == 2
    assert store.unread() == 0
    assert store.mark_read() == 0                    # idempotent
    assert store.notifications()[0]["read_at"]       # timestamped, not a bare flag
    fresh = store.notify("again", "new run")
    assert store.unread() == 1 and a["read_at"] == "" # new notes start unread


def test_unread_survives_reopening_the_store(tmp_path):
    path = tmp_path / "n.db"
    s = DashboardStore(path, max_widgets=3, notify_keep=4)
    s.notify("a"); s.notify("b")
    s.close()
    s = DashboardStore(path, max_widgets=3, notify_keep=4)
    try:
        assert s.unread() == 2                        # a poll cannot resurrect a read badge...
        s.mark_read()
    finally:
        s.close()
    s = DashboardStore(path, max_widgets=3, notify_keep=4)
    try:
        assert s.unread() == 0                        # ...and a reload neither
        assert s.clear_notes() == 2 and s.notifications() == []
    finally:
        s.close()


def test_notes_routes_mark_read_and_clear(dash):
    async def drive():
        app = web.Application()
        register_routes(app, dash)
        async with TestClient(TestServer(app)) as cli:
            await dash.notify("one", "body", "info")
            await dash.notify("two", "", "warn")
            state = await (await cli.get("/api/dash/state")).json()
            assert state["unread"] == 2 and len(state["notifications"]) == 2

            r = await (await cli.post("/api/dash/notes/read", json={})).json()
            assert r == {"ok": True, "read": 2, "unread": 0}
            state = await (await cli.get("/api/dash/state")).json()
            assert state["unread"] == 0 and len(state["notifications"]) == 2  # kept readable

            r = await (await cli.post("/api/dash/notes/clear", json={})).json()
            assert r == {"ok": True, "removed": 2}
            state = await (await cli.get("/api/dash/state")).json()
            assert state["notifications"] == [] and state["unread"] == 0
    asyncio.run(drive())


def test_mark_read_broadcasts_to_other_tabs(dash):
    async def drive():
        ws = FakeWS()
        await dash.hub.add(ws)
        await dash.notify("x")
        await dash.mark_read()
        assert ws.sent[-1] == {"type": "notes", "unread": 0}
        await dash.clear_notes()
        assert ws.sent[-1] == {"type": "notes", "unread": 0, "cleared": True}
    asyncio.run(drive())


# ---------- live feeds ----------

def test_old_database_gains_the_live_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE widgets (key TEXT PRIMARY KEY, type TEXT NOT NULL, title TEXT NOT NULL,"
        " subtitle TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '{}',"
        " w INTEGER NOT NULL DEFAULT 4, pos INTEGER NOT NULL DEFAULT 0,"
        " accent TEXT NOT NULL DEFAULT 'cyan', created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL)")
    conn.execute("INSERT INTO widgets VALUES ('a','metric','A','','{}',4,1,'cyan','x','x')")
    conn.commit()
    conn.close()

    s = DashboardStore(path, max_widgets=3, notify_keep=4)
    try:
        assert s.get("a")["live"] is None
        assert s.save({"key": "b", "type": "metric", "live": "uptime"})["live"] == "uptime"
    finally:
        s.close()


def test_live_name_is_validated(dash):
    with pytest.raises(ValueError, match="unknown live feed"):
        asyncio.run(dash.save({"key": "x", "type": "metric", "live": "nope"}))
    with pytest.raises(ValueError, match="live must be a feed name"):
        normalize_widget({"key": "x", "type": "metric", "live": "not a slug"})


def test_tick_updates_only_when_payload_moves(dash):
    seen = {"n": 0}

    def counter():
        seen["n"] += 1
        return {"value": seen["n"]}

    dash.set_live_sources({"counter": counter, "boom": lambda: 1 / 0})
    w = asyncio.run(dash.save({"key": "cnt", "type": "metric", "title": "C", "live": "counter"}))
    assert w["live"] == "counter"
    assert dash.state()["live_feeds"] == ["boom", "counter"]
    assert [x["payload"] for x in dash.tick()] == [{"value": 1}]
    assert [x["payload"] for x in dash.tick()] == [{"value": 2}]

    # a feed that settles stops pushing
    dash.set_live_sources({"counter": lambda: {"value": "same"}})
    dash.store.set_payload("cnt", {})
    assert [x["key"] for x in dash.tick()] == ["cnt"]
    assert dash.tick() == []

    # a feed that raises is skipped, never fatal
    dash.set_live_sources({"boom": lambda: 1 / 0})
    asyncio.run(dash.save({"key": "bad", "type": "metric", "live": "boom"}))
    assert dash.tick() == []


def test_live_loop_pushes_over_websocket(dash):
    dash.set_live_sources({"static": lambda: {"value": "same"}})

    async def drive():
        ws = FakeWS()
        await dash.hub.add(ws)
        await dash.save({"key": "s", "type": "metric", "title": "S", "live": "static",
                         "payload": {"value": "old"}})
        dash.cfg.live_refresh_s = 1
        await dash.start()
        await asyncio.sleep(1.3)
        dash.stop()
        pushes = [m for m in ws.sent if m["type"] == "widget" and m["widget"]["key"] == "s"]
        assert pushes and pushes[-1]["widget"]["payload"] == {"value": "same"}

    asyncio.run(drive())


def test_livedata_uptime_text():
    from bot.livedata import uptime_text
    now = 1_000_000.0
    assert uptime_text(now, now) == "0m"
    assert uptime_text(now - 90, now) == "1m"
    assert uptime_text(now - 3725, now) == "1h02m"
    assert uptime_text(now - 90_000, now) == "1d01h"


def test_livedata_resources_stay_in_range(tmp_path):
    from bot.livedata import feeds
    out = feeds(started_at=0, stats=None, history_db=None, root=tmp_path)["resources"]()
    labels = [i["label"] for i in out["items"]]
    assert "disk" in labels and "cpu" in labels
    for item in out["items"]:
        assert item["max"] == 100 and 0 <= item["value"] <= 100


def test_livedata_activity_reads_history(tmp_path):
    import sqlite3
    import time

    from bot.livedata import activity

    db = tmp_path / "history.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, ts REAL, role TEXT, content TEXT)")
    now = time.time()
    conn.executemany("INSERT INTO messages (ts, role, content) VALUES (?, 'user', 'hi')",
                     [(now - 60,), (now - 120,), (now - 5 * 86400,)])
    conn.commit()
    conn.close()

    out = activity(db, days=7, now=now)
    assert len(out["items"]) == 7
    assert out["items"][-1]["value"] == 2            # today
    assert out["items"][-6]["value"] == 1            # five days back
    assert activity(tmp_path / "missing.db", days=3)["items"][-1]["value"] == 0


# ---------- widget library (drafts, placement, size, preview) ----------

def test_new_widgets_start_in_the_library(store):
    w = store.save({"key": "cpu", "type": "metric", "payload": {"value": 1}})
    assert w["placed"] is False
    on = store.save({"key": "gpu", "type": "metric", "payload": {"value": 2},
                     "placed": True})
    assert on["placed"] is True
    assert store.get("cpu")["placed"] is False


def test_editing_a_placed_widget_leaves_it_on_the_grid(store):
    store.save({"key": "cpu", "type": "metric", "payload": {"value": 1}, "placed": True})
    edited = store.save({"key": "cpu", "type": "metric", "title": "CPU load",
                         "payload": {"value": 2}})
    assert edited["placed"] is True and edited["title"] == "CPU load"


def test_place_and_resize_keep_everything_else(dash):
    async def drive():
        ws = FakeWS()
        await dash.hub.add(ws)
        w = await dash.save({"key": "k", "type": "stats", "title": "K",
                             "payload": {"items": [{"label": "a", "value": 1}]},
                             "accent": "lime"})
        assert w["placed"] is False
        shown = await dash.place("k", True)
        assert shown["placed"] is True and ws.sent[-1]["widget"]["placed"] is True
        wide = await dash.resize("k", 9)
        assert wide["w"] == 9 and wide["accent"] == "lime"
        assert wide["payload"]["items"][0]["label"] == "a"
        hidden = await dash.place("k", False)
        assert hidden["placed"] is False
        with pytest.raises(ValueError, match="no widget"):
            await dash.place("nope", True)
        with pytest.raises(ValueError, match="between 1 and 12"):
            await dash.resize("k", 13)
    asyncio.run(drive())


def test_old_database_gains_the_placed_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE widgets (key TEXT PRIMARY KEY, type TEXT NOT NULL,
        title TEXT NOT NULL, subtitle TEXT NOT NULL DEFAULT '',
        payload TEXT NOT NULL DEFAULT '{}', w INTEGER NOT NULL DEFAULT 4,
        pos INTEGER NOT NULL DEFAULT 0, accent TEXT NOT NULL DEFAULT 'cyan',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("INSERT INTO widgets (key, type, title, created_at, updated_at) "
                 "VALUES ('legacy', 'metric', 'Legacy', '2026-01-01', '2026-01-01')")
    conn.commit()
    conn.close()
    s = DashboardStore(db, max_widgets=5)
    try:
        # Widgets built before the library existed keep showing on the grid.
        legacy = s.get("legacy")
        assert legacy is not None and legacy["placed"] is True
        fresh = s.save({"key": "new", "type": "metric", "payload": {"value": 1}})
        assert fresh is not None and fresh["placed"] is False
    finally:
        s.close()


def test_place_and_size_routes(dash):
    async def drive():
        app = web.Application()
        register_routes(app, dash)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await client.post("/api/dash/widget", json={
                "key": "k", "type": "metric", "payload": {"value": 1}})
            shown = await client.post("/api/dash/place", json={"key": "k", "placed": True})
            assert shown.status == 200
            assert (await shown.json())["widget"]["placed"] is True
            bad = await client.post("/api/dash/place", json={"key": "ghost"})
            assert bad.status == 404
            sized = await client.post("/api/dash/size", json={"key": "k", "w": 7})
            assert sized.status == 200 and (await sized.json())["widget"]["w"] == 7
            assert (await client.post("/api/dash/size",
                                      json={"key": "k", "w": 0})).status == 400
            assert (await client.post("/api/dash/size",
                                      json={"key": "ghost", "w": 4})).status == 404
            assert (await client.post("/api/dash/place", json={})).status == 400
        finally:
            await client.close()
    asyncio.run(drive())


def test_preview_tool_and_helper(tmp_path):
    from types import SimpleNamespace

    from bot.dashboard import (_dash_get, _dash_place, _dash_preview, _dash_put,
                               _dash_widgets)

    class Ctx:
        cfg: object
        dashboard: Dashboard | None

    ctx = Ctx()
    ctx.cfg = SimpleNamespace(webui=SimpleNamespace(host="0.0.0.0", port=8321))
    ctx.dashboard = Dashboard.open(DashboardCfg(db=str(tmp_path / "d.db")), tmp_path / "d.db")

    async def drive():
        out = await _dash_put(ctx, key="k", type="metric", title="K",
                              payload={"value": 3})
        assert "library" in out and "place=true" in out
        got = json.loads(await _dash_get(ctx, "K"))
        assert got["key"] == "k" and got["placed"] is False
        assert (await _dash_get(ctx, "nope")).startswith("ERROR: no widget")
        preview = await _dash_preview(ctx, "k")
        assert "http://127.0.0.1:8321/dash?preview=k" in preview
        assert "in library" in await _dash_widgets(ctx)
        assert "on the dashboard" in await _dash_place(ctx, key="k", placed=True)
        assert "on dashboard" in await _dash_widgets(ctx)
        assert "hidden from the dashboard" in await _dash_place(ctx, key="k", placed=False)
        assert "in library" in await _dash_widgets(ctx)
        direct = await _dash_put(ctx, key="g", type="metric", payload={"value": 1},
                                 place=True)
        assert "it is on the dashboard" in direct
    asyncio.run(drive())
    ctx.dashboard.close()


def test_page_ships_the_library_preview_and_the_preview_mode():
    from bot.dashboard import JS_SRC, PAGE
    assert "/api/dash/place" in JS_SRC and "/api/dash/size" in JS_SRC
    assert "widget library" in PAGE and 'data-act="toggle"' in JS_SRC
    assert "URLSearchParams(location.search).get('preview')" in JS_SRC
    assert "?preview=" in JS_SRC
    assert "function renderLib" in JS_SRC
    assert "/dash/app.css" in PAGE and "/dash/app.js" in PAGE
