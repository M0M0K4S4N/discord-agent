"""Tool approval gate: tools.approve_tools -> per-call approve/deny buttons."""
import asyncio

import discord
from types import SimpleNamespace

from bot.config import (AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg,
                        MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg, WebUICfg)
from bot.gateway import AgentBot, ApproveView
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


class FakeInteractionUser:
    def __init__(self, user_id):
        self.id = user_id


def make_interaction(user_id, responses):
    async def respond(*a, **kw):
        responses.append(("respond", a, kw))

    return SimpleNamespace(response=SimpleNamespace(send_message=respond),
                           user=FakeInteractionUser(user_id))


# ---------- ApproveView ----------

def test_allow_and_deny_buttons():
    view = ApproveView("run_shell", {"cmd": "ls"}, 42, timeout=60.0)
    assert len(view.children) == 2
    responses = []
    asyncio.run(view.children[0].callback(make_interaction(42, responses)))
    assert view.approved is True and view.decided.is_set()
    assert responses[0][2].get("ephemeral") is True

    view2 = ApproveView("run_shell", {}, 42, timeout=60.0)
    responses2 = []
    asyncio.run(view2.children[1].callback(make_interaction(42, responses2)))
    assert view2.approved is False and view2.decided.is_set()


def test_wrong_user_and_double_decide_refused():
    view = ApproveView("run_shell", {}, 42, timeout=60.0)
    responses = []
    asyncio.run(view.children[0].callback(make_interaction(999, responses)))
    assert view.approved is None and not view.decided.is_set()
    assert responses[0][2].get("ephemeral") is True

    asyncio.run(view.children[0].callback(make_interaction(42, responses)))
    asyncio.run(view.children[1].callback(make_interaction(42, responses)))
    assert view.approved is True  # first decision wins
    assert responses[-1][2].get("ephemeral") is True  # double press -> ephemeral refusal


# ---------- gateway.request_approval ----------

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
    bot.cfg = SimpleNamespace(tools=SimpleNamespace(approve_timeout=timeout))
    ch = FakeMsgable()
    bot.get_channel = lambda cid: ch if str(cid) == "555" else None
    bot.fetch_channel = lambda cid: (_ for _ in ()).throw(RuntimeError("no fetch"))
    return bot, ch


def test_request_approval_approved_flow():
    bot, ch = make_bot(timeout=5.0)

    async def scenario():
        task = asyncio.create_task(
            bot.request_approval("555", "run_shell", '{"cmd": "ls"}', "42"))
        await asyncio.sleep(0.05)
        msg = ch.sent[0]
        assert "run_shell" in msg.content and msg.view is not None
        msg.view.approved = True
        msg.view.decided.set()
        return await task, msg

    ok, msg = asyncio.run(scenario())
    assert ok is True
    assert any("ได้รับอนุมัติ" in (c or "") for c, _ in msg.edits)
    assert msg.edits[-1][1].get("view") is None


def test_request_approval_denied_and_timeout():
    bot, ch = make_bot(timeout=5.0)

    async def scenario():
        task = asyncio.create_task(bot.request_approval("555", "run_shell", "{}", "42"))
        await asyncio.sleep(0.05)
        ch.sent[0].view.approved = False
        ch.sent[0].view.decided.set()
        return await task, ch.sent[0]

    ok, msg = asyncio.run(scenario())
    assert ok is False
    assert any("ปฏิเสธ" in (c or "") for c, _ in msg.edits)

    ok2 = asyncio.run(make_bot(timeout=0.1)[0].request_approval("555", "x", "{}", "42"))
    assert ok2 is False


def test_request_approval_bad_channel():
    ok = asyncio.run(make_bot()[0].request_approval("999", "x", "{}", None))
    assert ok is False


# ---------- dispatch gate ----------

def test_dispatch_gate(tmp_path):
    cfg, registry, _ = make_setup(tmp_path)
    ctx = registry.ctx
    ran = []

    async def hook(*a):
        return True, "ok"

    ctx.ask_user = hook  # any callable tool to observe execution
    token = set_tool_session(ToolSession("chan-1", "u-9"))
    try:
        # feature off by default: runs without approval hook
        out = asyncio.run(registry.dispatch("ask_user", {"question": "q?"}, False))
        assert out == "user answered: ok"

        # listed + hook approves -> tool runs
        ctx.cfg = SimpleNamespace(tools=SimpleNamespace(approve_tools=["ask_user"]))
        approvals = []

        async def approve(channel_id, tool_name, brief, asker_id):
            approvals.append((channel_id, tool_name, brief, asker_id))
            return True

        ctx.approve = approve
        out = asyncio.run(registry.dispatch("ask_user", {"question": "q?"}, False))
        assert out == "user answered: ok"
        assert approvals == [("chan-1", "ask_user", '{"question": "q?"}', "u-9")]

        # listed + hook declines -> explicit ERROR, tool never runs
        async def deny(*a):
            return False

        ctx.approve = deny
        out = asyncio.run(registry.dispatch("ask_user", {"question": "q?"}, False))
        assert "NOT executed" in out and "user answered" not in out

        # listed + hook raises -> tool never runs
        async def boom(*a):
            raise RuntimeError("gateway down")

        ctx.approve = boom
        out = asyncio.run(registry.dispatch("ask_user", {"question": "q?"}, False))
        assert "NOT executed" in out

        # listed but hook not wired -> refusal (config mistake)
        ctx.approve = None
        out = asyncio.run(registry.dispatch("ask_user", {"question": "q?"}, False))
        assert "NOT executed" in out

        # unlisted tool bypasses the gate even when the list is non-empty
        ctx.approve = None
        out = asyncio.run(registry.dispatch("web_fetch", {"url": "http://x"}, False))
        assert "NOT executed" not in out
    finally:
        from bot.tools import reset_tool_session
        reset_tool_session(token)


def test_brief_args_safe_for_weird_objects(tmp_path):
    from bot.tools import _brief_args
    assert _brief_args({"a": 1}) == '{"a": 1}'
    assert _brief_args({"bad": object()}).startswith("{")
    assert len(_brief_args({"long": "x" * 500})) == 200
