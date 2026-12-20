"""Secret prompt: SecretStore, placeholder expansion, ask_secret tool, gateway UI."""
import asyncio

import discord
from types import SimpleNamespace

from bot.agent import Agent
from bot.config import (AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg,
                        MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg, WebUICfg)
from bot.gateway import AgentBot, SecretAskView, SecretModal
from bot.llm import LLMResult, ToolCall
from bot.mcp_bridge import MCPManager
from bot.secrets import SecretStore, expand_secrets
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry, ToolSession, reset_tool_session, set_tool_session


class RecordingLLM:
    def __init__(self, script):
        self.script = list(script)
        self.turns = []

    async def chat(self, messages, tools):
        self.turns.append(list(messages))
        return self.script.pop(0)


def make_setup(tmp_path, tools=None):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    skills = SkillRegistry([skills_dir])
    skills.reload()
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(),
        agent=AgentCfg(), tools=tools or ToolsCfg(),
        identity=IdentityCfg(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md"),
        memory=MemoryCfg(),
        sessions=SessionsCfg(), state_dir=tmp_path / "state",
        stats=StatsCfg(), stats_db=tmp_path / "state/stats.db",
        webui=WebUICfg(),
        skills_dirs=[skills_dir], mcp_servers={}, workspace=tmp_path / "ws",
    )
    (cfg.workspace).mkdir(parents=True, exist_ok=True)
    registry = ToolRegistry(
        ToolContext(cfg=cfg, workspace=cfg.workspace, skills=skills, mcp=MCPManager({}, 30)))
    registry.rebuild()
    return cfg, registry, skills


# ---------- SecretStore ----------

def test_store_roundtrip_and_single_use():
    s = SecretStore()
    s.put("pw", "hunter2")
    assert s.take("pw") == "hunter2"
    assert s.take("pw") is None  # one read consumes it
    assert s.take("nope") is None


def test_store_ttl_expiry():
    holder = {"t": 0.0}

    def clock():
        return holder["t"]

    s = SecretStore(ttl=100.0, clock=clock)
    s.put("pw", "v")
    assert len(s) == 1
    holder["t"] = 99.0
    assert len(s) == 1
    holder["t"] = 101.0
    assert len(s) == 0
    assert s.take("pw") is None  # expired reads return None


# ---------- expand_secrets ----------

def test_expand_nested_and_identity_passthrough():
    s = SecretStore()
    s.put("pw", "hunter2")
    args = {"a": "x={{secret:pw}}", "b": {"c": ["keep", "{{secret:pw}}!"]}, "n": 5}
    out, missing = expand_secrets(args, s)
    assert missing == []
    assert out["a"] == "x=hunter2"
    assert out["b"]["c"] == ["keep", "hunter2!"]
    assert args["a"] == "x={{secret:pw}}"  # original untouched (log/redaction path)


def test_expand_missing_keeps_placeholder_and_lists_names():
    s = SecretStore()  # empty
    out, missing = expand_secrets({"x": "{{secret:gone}}", "y": 1}, s)
    assert out["x"] == "{{secret:gone}}"
    assert missing == ["gone"]


def test_expand_without_store_reports_missing():
    out, missing = expand_secrets({"x": "{{secret:a}}{{secret:b}}"}, None)
    assert out["x"] == "{{secret:a}}{{secret:b}}"
    assert missing == ["a", "b"]


def test_expand_no_placeholder_returns_same_object():
    args = {"x": "plain"}
    out, missing = expand_secrets(args, SecretStore())
    assert out is args and missing == []


# ---------- agent loop: value reaches the tool, never the context ----------

def _write_file_call():
    return ToolCall(id="t1", name="write_file",
                    arguments={"path": "out.txt", "content": "token={{secret:pw}}"})


def test_value_reaches_tool_but_not_model_context(tmp_path):
    import os
    cfg, registry, skills = make_setup(tmp_path)
    store = SecretStore()
    registry.ctx.secrets = store
    scope = store.new_scope()
    scope.put("pw", "s3cret-value")
    store.new_scope = lambda: scope

    llm = RecordingLLM([
        LLMResult(content="", tool_calls=[_write_file_call()]),
        LLMResult(content="stored it, thanks"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)
    trail = []
    async def progress(event):
        trail.append(event)

    reply = asyncio.run(agent.run("s1", "save my token", progress=progress))

    assert reply == "stored it, thanks"
    written = (cfg.workspace / "out.txt").read_text(encoding="utf-8")
    assert written == "token=s3cret-value"
    assert len(scope) == 0  # consumed by the single dispatch
    # the model never saw the value in any message it received
    dumped = "".join(str(m) for turn in llm.turns for m in turn)
    assert "s3cret-value" not in dumped
    assert "{{secret:pw}}" in dumped  # the placeholder round-trips instead
    # progress trail keeps the placeholder too
    assert all("s3cret-value" not in str(ev) for ev in trail)


def test_missing_secret_blocks_dispatch_with_error(tmp_path):
    cfg, registry, skills = make_setup(tmp_path)
    registry.ctx.secrets = SecretStore()  # nothing stored

    llm = RecordingLLM([
        LLMResult(content="", tool_calls=[_write_file_call()]),
        LLMResult(content="could not save it"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)

    reply = asyncio.run(agent.run("s1", "save my token", is_admin=False))

    assert reply == "could not save it"
    assert not (cfg.workspace / "out.txt").exists()
    last_turn = llm.turns[-1]
    dumped = "".join(str(m) for m in last_turn)
    assert "not found or expired" in dumped


# ---------- ask_secret tool ----------

def test_ask_secret_tool_stores_via_hook(tmp_path):
    from bot.tools import reset_tool_session
    cfg, registry, skills = make_setup(tmp_path)
    store = SecretStore()
    registry.ctx.secrets = store

    async def hook(channel_id, name, prompt, asker_id):
        assert channel_id == "chan-9" and asker_id == "u-7"
        store.put(name, "the-value")
        return True, "received"

    registry.ctx.ask_secret = hook
    token = set_tool_session(ToolSession("chan-9", "u-7"))
    try:
        out = asyncio.run(registry.dispatch(
            "ask_secret", {"name": "github_token", "prompt": "your token"}, False))
    finally:
        reset_tool_session(token)
    assert store.take("github_token") == "the-value"
    assert "{{secret:github_token}}" in out
    assert "ERROR" not in out


def test_ask_secret_tool_error_paths(tmp_path):
    cfg, registry, skills = make_setup(tmp_path)
    registry.ctx.secrets = SecretStore()
    registry.ctx.ask_secret = None
    out = asyncio.run(registry.dispatch(
        "ask_secret", {"name": "pw", "prompt": "p"}, False))
    assert out.startswith("ERROR") and "not wired up" in out

    token = set_tool_session(ToolSession("chan-9", "u-7"))
    try:
        async def boom(channel_id, name, prompt, asker_id):
            raise RuntimeError("gateway exploded")

        registry.ctx.ask_secret = boom
        out = asyncio.run(registry.dispatch(
            "ask_secret", {"name": "pw", "prompt": "p"}, False))
        assert out.startswith("ERROR") and "gateway exploded" in out

        registry.ctx.ask_secret = None
        out = asyncio.run(registry.dispatch(
            "ask_secret", {"name": "bad name!", "prompt": "p"}, False))
        assert out.startswith("ERROR") and "letters/digits" in out
    finally:
        from bot.tools import reset_tool_session
        reset_tool_session(token)


# ---------- gateway: view, modal, ask_user_secret ----------

class FakeMsgable(discord.abc.Messageable):
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        msg = FakeMsg(content, kwargs.get("view"))
        self.sent.append(msg)
        return msg


class FakeMsg:
    def __init__(self, content, view=None):
        self.content = content
        self.view = view
        self.edits = []

    async def edit(self, content=None, **kwargs):
        self.content = content
        self.edits.append((content, kwargs))
        return self


def make_bot(timeout=1.0):
    bot = object.__new__(AgentBot)
    bot.cfg = SimpleNamespace(tools=SimpleNamespace(ask_secret_timeout=timeout))
    ch = FakeMsgable()
    bot.get_channel = lambda cid: ch if str(cid) == "555" else None
    bot.fetch_channel = lambda cid: (_ for _ in ()).throw(RuntimeError("no fetch"))
    return bot, ch


async def ask_in_scope(bot, store, channel="555", prompt="the password?"):
    token = set_tool_session(ToolSession(channel, "42", store))
    try:
        return await bot.ask_user_secret(channel, "pw", prompt, "42")
    finally:
        reset_tool_session(token)


def test_ask_user_secret_success_flow():
    store = SecretStore()
    bot, ch = make_bot(timeout=5.0)

    async def scenario():
        task = asyncio.create_task(ask_in_scope(bot, store))
        await asyncio.sleep(0.05)  # let the prompt message go out
        msg = ch.sent[0]
        assert "the password?" in msg.content and msg.view is not None
        msg.view.got.set()  # simulate the modal submit
        return await task, msg

    (ok, detail), msg = asyncio.run(scenario())
    assert ok is True and detail == "received"
    assert any("ได้รับค่า" in (c or "") for c, _ in msg.edits)
    assert msg.edits[-1][1].get("view") is None


def test_ask_user_secret_timeout():
    store = SecretStore()
    bot, ch = make_bot(timeout=0.15)

    ok, detail = asyncio.run(ask_in_scope(bot, store))

    assert ok is False and "no value provided" in detail
    msg = ch.sent[0]
    assert any("หมดเวลา" in (c or "") for c, _ in msg.edits)


def test_ask_user_secret_guards():
    bot, _ = make_bot()
    ok, detail = asyncio.run(ask_in_scope(bot, SecretStore(), channel="999"))
    assert ok is False and "channel not found" in detail

    ok, detail = asyncio.run(ask_in_scope(bot, None))
    assert ok is False and "secret store unavailable" in detail


def test_modal_submit_stores_value_and_confirms():
    store = SecretStore()
    view = SecretAskView(store, "pw", "the password?", 42, timeout=60.0)
    modal = SecretModal(view)
    modal.value_input._value = "typed-value"  # discord.py fills this on real submit
    responses = []

    async def send_message(*a, **kw):
        responses.append((a, kw))

    interaction = SimpleNamespace(response=SimpleNamespace(send_message=send_message),
                                  user=SimpleNamespace(id=42))
    asyncio.run(modal.on_submit(interaction))

    assert store.take("pw") == "typed-value"
    assert view.got.is_set()
    assert responses and responses[0][1].get("ephemeral") is True


def test_view_enter_guards():
    store = SecretStore()
    view = SecretAskView(store, "pw", "the password?", 42, timeout=60.0)
    button = view.children[0]
    calls = []

    async def respond(*a, **kw):
        calls.append(("respond", kw))

    async def send_modal(*a, **kw):
        calls.append(("modal", a))

    def interaction(user_id):
        return SimpleNamespace(response=SimpleNamespace(send_message=respond, send_modal=send_modal),
                               user=SimpleNamespace(id=user_id))

    # wrong user: ephemeral refusal, no modal
    asyncio.run(button.callback(interaction(999)))
    assert calls[-1][1].get("ephemeral") is True and not view.got.is_set()
    assert all(kind != "modal" for kind, _ in calls)

    # right user: modal opens
    asyncio.run(button.callback(interaction(42)))
    assert calls[-1][0] == "modal"
    assert isinstance(calls[-1][1][0], SecretModal)


def test_tool_registered_by_default(tmp_path):
    cfg, registry, skills = make_setup(tmp_path)
    assert any(t.name == "ask_secret" for t in registry.tools)

    cfg2, registry2, _ = make_setup(tmp_path, tools=ToolsCfg(ask_secret=False))
    assert not any(t.name == "ask_secret" for t in registry2.tools)
