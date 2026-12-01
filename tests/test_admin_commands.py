"""Configurable admin gate for slash commands (discord.admin_commands)."""

import asyncio
from types import SimpleNamespace

import pytest
import yaml

from bot.config import DiscordCfg, load_config, resolve_admin_commands
from bot.gateway import AgentBot
from bot.webui import set_yaml_value

SAMPLE = """\
discord:
  admin_users: ["42"]
  admin_commands: [stats, reload]   # keep me
llm:
  model: auto
"""


class FakeResponse:
    def __init__(self):
        self.sent: list[tuple[tuple, dict]] = []

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def fake_interaction(user_id: int):
    return SimpleNamespace(user=SimpleNamespace(id=user_id), response=FakeResponse())


def gateway_with(commands, admins=("42",)):
    g = object.__new__(AgentBot)
    g._admin_ids = {int(u) for u in admins}
    g._admin_commands = {c.lower() for c in commands}
    return g


def test_default_gates_the_original_admin_commands():
    assert DiscordCfg().admin_commands == ["stats", "search", "compact", "plugins", "reload"]


def test_resolve_accepts_csv_string_and_dedupes():
    assert resolve_admin_commands("stats, Reload  stats") == ["stats", "reload"]
    assert resolve_admin_commands([]) == []


def test_resolve_rejects_unknown_command():
    with pytest.raises(ValueError, match="unknown command"):
        resolve_admin_commands(["stats", "nope"])


def test_load_config_validates_admin_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    p = tmp_path / "config.yaml"
    p.write_text("discord:\n  admin_commands: [stats, nope]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="admin_commands"):
        load_config(p)


def test_load_config_normalizes_admin_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    p = tmp_path / "config.yaml"
    p.write_text("discord:\n  admin_commands: [Stats, RESET]\n", encoding="utf-8")
    assert load_config(p).discord.admin_commands == ["stats", "reset"]


def test_gate_blocks_non_admin_on_gated_command():
    g = gateway_with(["stats"])
    it = fake_interaction(7)
    assert asyncio.run(g._gate("stats", it)) is False
    assert it.response.sent, "non-admin should get an ephemeral refusal"
    text = it.response.sent[0][0][0]
    assert "admin only" in text and "discord.admin_commands" in text


def test_gate_allows_admin_and_ungated_commands():
    g = gateway_with(["stats"])
    assert asyncio.run(g._gate("stats", fake_interaction(42))) is True
    it = fake_interaction(7)
    assert asyncio.run(g._gate("skills", it)) is True  # not gated -> open to everyone
    assert it.response.sent == []


def test_gate_with_empty_list_opens_every_command():
    g = gateway_with([])
    assert asyncio.run(g._gate("reload", fake_interaction(7))) is True


def test_describe_marks_gated_commands():
    g = gateway_with(["reload"])
    assert g._describe("Reload config", "reload") == "Reload config (admin)"
    assert g._describe("List installed skills", "skills") == "List installed skills"


def test_set_yaml_value_writes_a_flow_list_and_keeps_the_comment():
    out = set_yaml_value(SAMPLE, "discord", "admin_commands", ["stats", "skills"])
    assert yaml.safe_load(out)["discord"]["admin_commands"] == ["stats", "skills"]
    assert "# keep me" in out
    assert yaml.safe_load(out)["discord"]["admin_users"] == ["42"]
