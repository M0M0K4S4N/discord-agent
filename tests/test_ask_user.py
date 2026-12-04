"""ask_user: open question to the user mid-task (buttons or modal)."""
import asyncio

import discord
from types import SimpleNamespace

from bot.config import (AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg,
                        MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg, WebUICfg)
from bot.gateway import AgentBot, AskUserModal, AskUserView
from bot.llm import LLMResult, ToolCall
from bot.mcp_bridge import MCPManager
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry, ToolSession, set_tool_session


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


# ---------- AskUserView ----------

class FakeInteractionUser:
    def __init__(self, user_id):
        self.id = user_id


def make_interaction(user_id, responses):
    async def respond(*a, **kw):
        responses.append(("respond", a, kw))

    async def send_modal(*a, **kw):
        responses.append(("modal", a, kw))

    return SimpleNamespace(response=SimpleNamespace(send_message=respond, send_modal=send_modal),
                           user=FakeInteractionUser(user_id))


def test_choice_click_returns_label_and_confirms():
    view = AskUserView("which one?", ["แบบ A", "แบบ B"], 42, timeout=60.0)
    assert len(view.children) == 2
    responses = []
    asyncio.run(view.children[1].callback(make_interaction(42, responses)))

    assert view.got.is_set() and view.answer == "แบบ B"
    assert responses and responses[0][2].get("ephemeral") is True


def test_choice_wrong_user_refused():
    view = AskUserView("which one?", ["A"], 42, timeout=60.0)
    responses = []
    asyncio.run(view.children[0].callback(make_interaction(999, responses)))

    assert not view.got.is_set() and view.answer is None
    assert responses[0][2].get("ephemeral") is True


def test_choice_double_answer_refused():
    view = AskUserView("which one?", ["A", "B"], None, timeout=60.0)
    responses = []
    asyncio.run(view.children[0].callback(make_interaction(1, responses)))
    asyncio.run(view.children[1].callback(make_interaction(2, responses)))

    assert view.answer == "A"  # first click wins
    assert responses[-1][2].get("ephemeral") is True


def test_modal_button_opens_ask_modal():
    view = AskUserView("any detail?", [], None, timeout=60.0)
    assert len(view.children) == 1
    responses = []
    asyncio.run(view.children[0].callback(make_interaction(7, responses)))

    assert responses[-1][0] == "modal"
    assert isinstance(responses[-1][1][0], AskUserModal)


def test_ask_modal_submit_sets_answer():
    view = AskUserView("any detail?", [], None, timeout=60.0)
    modal = AskUserModal(view)
    modal.answer_input._value = "use option 2 please"
    responses = []
    asyncio.run(modal.on_submit(make_interaction(7, responses)))

    assert view.got.is_set() and view.answer == "use option 2 please"
    assert responses and responses[0][2].get("ephemeral") is True


# ---------- gateway.ask_user_question ----------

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
    bot.cfg = SimpleNamespace(tools=SimpleNamespace(ask_user_timeout=timeout))
    ch = FakeMsgable()
    bot.get_channel = lambda cid: ch if str(cid) == "555" else None
    bot.fetch_channel = lambda cid: (_ for _ in ()).throw(RuntimeError("no fetch"))
    return bot, ch


def test_ask_user_question_success_flow():
    bot, ch = make_bot(timeout=5.0)

    async def scenario():
        task = asyncio.create_task(
            bot.ask_user_question("555", "ต้องการแบบไหน?", ["A", "B"], "42"))
        await asyncio.sleep(0.05)
        msg = ch.sent[0]
        assert "ต้องการแบบไหน?" in msg.content and msg.view is not None
        msg.view.answer = "B"
        msg.view.got.set()
        return await task, msg

    (ok, detail), msg = asyncio.run(scenario())
    assert ok is True and detail == "B"
    assert any("ได้รับคำตอบ" in (c or "") for c, _ in msg.edits)
    assert msg.edits[-1][1].get("view") is None


def test_ask_user_question_free_text_note():
    bot, ch = make_bot(timeout=5.0)

    async def scenario():
        task = asyncio.create_task(bot.ask_user_question("555", "รายละเอียด?", None, None))
        await asyncio.sleep(0.05)
        assert "พิมพ์คำตอบ" in ch.sent[0].content
        ch.sent[0].view.answer = "hi"
        ch.sent[0].view.got.set()
        return await task

    assert asyncio.run(scenario()) == (True, "hi")


def test_ask_user_question_timeout():
    bot, ch = make_bot(timeout=0.15)

    ok, detail = asyncio.run(bot.ask_user_question("555", "q?", None, "42"))

    assert ok is False and "no answer provided" in detail
    assert any("หมดเวลา" in (c or "") for c, _ in ch.sent[0].edits)


def test_ask_user_question_bad_channel():
    ok, detail = asyncio.run(make_bot()[0].ask_user_question("999", "q?", None, None))
    assert ok is False and "channel not found" in detail


# ---------- tool: ask_user ----------

def test_tool_registered_by_default(tmp_path):
    cfg, registry, _ = make_setup(tmp_path)
    assert any(t.name == "ask_user" for t in registry.tools)

    cfg2, registry2, _ = make_setup(tmp_path, tools=ToolsCfg(ask_user=False))
    assert not any(t.name == "ask_user" for t in registry2.tools)


def test_tool_flow_via_hook(tmp_path):
    cfg, registry, _ = make_setup(tmp_path)
    ctx = registry.ctx
    calls = []

    async def hook(channel_id, question, choices, asker_id):
        calls.append((channel_id, question, list(choices or []), asker_id))
        return True, "แบบ B"

    ctx.ask_user = hook
    token = set_tool_session(ToolSession("chan-1", "u-9"))
    try:
        out = asyncio.run(registry.dispatch(
            "ask_user", {"question": "เอาแบบไหน?", "choices": ["แบบ A", "แบบ B"]}, False))
    finally:
        from bot.tools import reset_tool_session
        reset_tool_session(token)

    assert out == "user answered: แบบ B"
    assert calls == [("chan-1", "เอาแบบไหน?", ["แบบ A", "แบบ B"], "u-9")]


def test_tool_validation(tmp_path):
    cfg, registry, _ = make_setup(tmp_path)
    ctx = registry.ctx
    ctx.ask_user = None
    token = set_tool_session(ToolSession("chan-1", "u-9"))
    try:
        assert asyncio.run(registry.dispatch("ask_user", {"question": "  "}, False)).startswith("ERROR: question")
        assert "at most 5 choices" in asyncio.run(
            registry.dispatch("ask_user", {"question": "q", "choices": ["a"] * 6}, False))
        assert "not wired up" in asyncio.run(registry.dispatch("ask_user", {"question": "q"}, False))
        ctx.ask_user = lambda *a: None  # not awaitable -> exception path
        assert "ask_user failed" in asyncio.run(registry.dispatch("ask_user", {"question": "q"}, False))
    finally:
        from bot.tools import reset_tool_session
        reset_tool_session(token)


def test_tool_requires_session(tmp_path):
    cfg, registry, _ = make_setup(tmp_path)
    ctx = registry.ctx

    async def hook(*a):
        return True, "x"

    ctx.ask_user = hook
    out = asyncio.run(registry.dispatch("ask_user", {"question": "q"}, False))
    assert out == "ERROR: cannot determine the current channel"
