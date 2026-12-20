from pathlib import Path

import pytest

from bot.config import load_config
from docker.bootstrap import initialize


APP = Path(__file__).resolve().parents[1]


def test_initialize_config_for_compose(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("YUME_DISCORD_USER_ID", "123456789012345678")
    monkeypatch.setenv("YUME_WEBUI_TOKEN", "test-token-with-at-least-24-characters")
    monkeypatch.setenv("YUME_LLM_BASE_URL", "http://model:8000/v1")
    monkeypatch.setenv("YUME_LLM_MODEL", "local-model")
    config = initialize(APP, tmp_path)
    cfg = load_config(config)
    assert cfg.discord.allow_users == cfg.discord.admin_users == ["123456789012345678"]
    assert cfg.webui.enabled and cfg.webui.host == "0.0.0.0"
    assert cfg.llm.base_url == "http://model:8000/v1"
    assert cfg.llm.model == "local-model"
    assert cfg.config_root == tmp_path
    assert cfg.workspace.is_dir()
    assert (cfg.skills_dirs[0] / "browser" / "SKILL.md").is_file()
    assert not cfg.plugins.auto_approve
    browser = cfg.mcp_servers["agent-browser"]
    assert browser["command"] == "agent-browser"
    assert browser["args"] == ["mcp", "--tools", "core"]
    assert Path(browser["cwd"]) == cfg.workspace
    original = config.read_bytes()
    monkeypatch.delenv("YUME_WEBUI_TOKEN")
    (tmp_path / "SYSTEM.md").write_text("custom prompt", encoding="utf-8")
    assert initialize(APP, tmp_path).read_bytes() == original
    assert (tmp_path / "SYSTEM.md").read_text(encoding="utf-8") == "custom prompt"


def test_initialize_rejects_missing_admin(tmp_path, monkeypatch):
    monkeypatch.setenv("YUME_WEBUI_TOKEN", "test-token-with-at-least-24-characters")
    monkeypatch.delenv("YUME_DISCORD_USER_ID", raising=False)
    with pytest.raises(SystemExit, match="YUME_DISCORD_USER_ID"):
        initialize(APP, tmp_path)
    assert not (tmp_path / "config.yaml").exists()
