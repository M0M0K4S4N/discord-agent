import asyncio
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
import yaml
from aiohttp import web

from bot import webui
from bot.webui import WebUI, apply_form, set_yaml_value, validate_and_write

SAMPLE = """\
discord:
  require_mention: true     # mention-gated guild channels
  max_images: 3
llm:
  base_url: http://localhost:20128/v1
  model: auto
stats:
  enabled: true
"""


def test_set_yaml_value_updates_and_preserves_comment():
    out = set_yaml_value(SAMPLE, "discord", "require_mention", False)
    assert "require_mention: false" in out
    assert "# mention-gated guild channels" in out
    assert yaml.safe_load(out)["discord"]["require_mention"] is False


def test_set_yaml_value_appends_missing_key():
    out = set_yaml_value(SAMPLE, "discord", "max_image_mb", 8)
    data = yaml.safe_load(out)
    assert data["discord"]["max_image_mb"] == 8
    assert data["discord"]["max_images"] == 3  # siblings untouched
    assert "base_url: http://localhost:20128/v1" in out  # other sections untouched


def test_apply_form_types_and_null():
    out = apply_form(SAMPLE, {"llm": {"temperature": None, "model": "llama3"},
                              "stats": {"enabled": False}})
    data = yaml.safe_load(out)
    assert data["llm"]["temperature"] is None
    assert data["llm"]["model"] == "llama3"
    assert data["stats"]["enabled"] is False


def test_set_yaml_value_unknown_section():
    with pytest.raises(ValueError):
        set_yaml_value(SAMPLE, "nope", "key", 1)


def test_validate_and_write(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(SAMPLE, encoding="utf-8")

    good = SAMPLE.replace("model: auto", "model: llama3")
    validate_and_write(cfg, good)
    assert "model: llama3" in cfg.read_text(encoding="utf-8")

    with pytest.raises(Exception):
        validate_and_write(cfg, "not: [valid")  # bad YAML rejected
    assert "model: llama3" in cfg.read_text(encoding="utf-8")  # file unchanged
    assert not (tmp_path / "config.webui-tmp.yaml").exists()  # tmp cleaned up


def test_server_roundtrip_and_auth(tmp_path, monkeypatch):
    monkeypatch.setattr(webui, "ADMIN_DIST", tmp_path / "missing-build")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(SAMPLE, encoding="utf-8")

    async def fake_reload() -> str:
        return "reloaded"

    gw = SimpleNamespace(
        cfg=SimpleNamespace(
            webui=SimpleNamespace(enabled=True, host="127.0.0.1", port=0, token="s3cret"),
            llm=SimpleNamespace(model="auto", base_url="http://x/v1"),
            mcp_servers={},
        ),
        cfg_path=str(cfg_path),
        registry=SimpleNamespace(tools=[1, 2, 3]),
        agent=SimpleNamespace(stats=None),
    )
    gw._reload = fake_reload

    async def flow():
        ui = WebUI(gw)
        runner = web.AppRunner(ui._make_app())
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        base = f"http://127.0.0.1:{port}"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(f"{base}/") as r:  # page itself needs no token
                    assert r.status == 200
                    text = await r.text()
                    assert 'data-tab="form"' in text  # dashboard page renders
                    assert "FORM_FIELDS" not in text  # placeholder replaced
                    assert "run_shell" in text  # form schema embedded
                async with s.get(f"{base}/api/config") as r:  # api does
                    assert r.status == 401
                hdr = {"X-Auth": "s3cret"}
                async with s.get(f"{base}/api/config", headers=hdr) as r:
                    j = await r.json()
                    assert j["values"]["llm"]["model"] == "auto"
                    assert r.headers["Cache-Control"] == "no-store"
                    revision = j["revision"]
                async with s.post(f"{base}/api/config", headers=hdr, json={"raw": "x: ["}) as r:
                    assert r.status == 400  # bad yaml refused
                async with s.post(f"{base}/api/config/form", headers=hdr,
                                  json={"values": {"llm": {"model": "llama3"},
                                                   "stats": {"enabled": False}}}) as r:
                    assert r.status == 200
                async with s.post(f"{base}/api/config", headers=hdr,
                                  json={"raw": SAMPLE, "revision": revision}) as r:
                    assert r.status == 409
                on_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
                assert on_disk["llm"]["model"] == "llama3"
                assert on_disk["stats"]["enabled"] is False
                async with s.post(f"{base}/api/reload", headers=hdr) as r:
                    assert (await r.json())["summary"] == "reloaded"
        finally:
            await runner.cleanup()

    asyncio.run(flow())
