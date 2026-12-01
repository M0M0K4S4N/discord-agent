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
            assert "AGENT // DASHBOARD" in html and "api/dash/ws" in html
            assert "__TOKEN__" not in html and "__REFRESH_S__" not in html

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


def test_inline_js_parses(tmp_path):
    """The page ships one inline script; a stray quote breaks the whole dashboard."""
    import re
    import shutil
    import subprocess

    from bot.dashboard import PAGE

    js = re.findall(r"<script>(.*?)</script>", PAGE, re.S)[0]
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
