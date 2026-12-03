"""Transparent response: agent progress events + gateway trail editor."""
import asyncio

import discord

from bot.agent import Agent, _args_brief, _clip, _result_brief
from bot.config import Config, DiscordCfg, IdentityCfg, LLMCfg, MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg, WebUICfg, AgentCfg
from bot.gateway import MAX_MSG_LEN, TransparentProgress
from bot.llm import LLMResult, ToolCall
from bot.mcp_bridge import MCPManager
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)

    async def chat(self, messages, tools):
        return self.script.pop(0)


class Recorder:
    def __init__(self):
        self.events = []

    async def __call__(self, ev):
        self.events.append((ev["kind"], ev["line"]))


class FailingRecorder:
    async def __call__(self, ev):
        raise RuntimeError("discord is down")


class FakeMsg:
    def __init__(self, content):
        self.content = content
        self.edits = 0

    async def edit(self, content):
        self.content = content
        self.edits += 1


class FakeResponse:
    status = 400  # discord.HTTPException reads status/reason/code in __init__
    reason = "Bad Request"

    @property
    def status_code(self):
        return self.status


class FakeChannel:
    def __init__(self, fail_send=False):
        self.sent = []
        self.fail_send = fail_send

    async def send(self, content):
        if self.fail_send:
            raise discord.HTTPException(FakeResponse(), "cannot send")
        m = FakeMsg(content)
        self.sent.append(m)
        return m


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_setup(tmp_path):
    skills_dir = tmp_path / "skills"
    (skills_dir / "notes").mkdir(parents=True)
    (skills_dir / "notes" / "SKILL.md").write_text(
        "---\nname: notes\ndescription: note taking\n---\nBODY-OF-NOTES", encoding="utf-8")
    skills = SkillRegistry([skills_dir])
    skills.reload()
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(),
        agent=AgentCfg(), tools=ToolsCfg(),
        identity=IdentityCfg(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md"),
        memory=MemoryCfg(),
        sessions=SessionsCfg(), state_dir=tmp_path / "state",
        stats=StatsCfg(), stats_db=tmp_path / "state/stats.db",
        webui=WebUICfg(),
        skills_dirs=[skills_dir], mcp_servers={}, workspace=tmp_path / "ws",
    )
    registry = ToolRegistry(
        ToolContext(cfg=cfg, workspace=cfg.workspace, skills=skills, mcp=MCPManager({}, 30)))
    registry.rebuild()
    return registry, skills, cfg


def test_agent_emits_progress_events(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([
        LLMResult(content="", tool_calls=[ToolCall(id="t1", name="read_skill",
                                                   arguments={"name": "notes"})]),
        LLMResult(content="done"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)
    rec = Recorder()
    agent.progress = rec

    reply = asyncio.run(agent.run("s1", "load notes", is_admin=False))

    assert reply == "done"
    kinds = [k for k, _ in rec.events]
    assert kinds == ["call", "result"]
    call_line, result_line = rec.events[0][1], rec.events[1][1]
    assert call_line.startswith("🔧 read_skill(") and call_line.endswith("…")
    assert result_line.startswith("🔧 read_skill(") and "✅" in result_line
    assert "# skill: notes" in result_line  # first line of the returned body


def test_progress_failure_disables_callback_but_turn_survives(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([
        LLMResult(content="", tool_calls=[ToolCall(id="t1", name="read_skill",
                                                   arguments={"name": "notes"})]),
        LLMResult(content="still done"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)
    agent.progress = FailingRecorder()

    reply = asyncio.run(agent.run("s1", "load notes", is_admin=False))

    assert reply == "still done"
    assert agent.progress is None  # disabled after the first failure


def test_brief_helpers():
    assert _clip("a  b\nc") == "a b c"
    assert len(_clip("x" * 500)) == 160 and _clip("x" * 500).endswith("…")
    assert _args_brief({"name": "notes"}) == '{"name": "notes"}'
    assert _result_brief("hello world\nsecond line") == "hello world"
    assert _result_brief("ERROR: bad") == "ERROR: bad"


def test_editor_call_result_and_throttle():
    ch = FakeChannel()
    clock = FakeClock()
    ed = TransparentProgress(ch, clock)

    asyncio.run(ed.event({"kind": "call", "line": "🔧 read_file(a.md) …"}))
    assert len(ch.sent) == 1 and "🔧 read_file(a.md) …" in ch.sent[0].content

    clock.t = 0.5  # within the 1s throttle: edit skipped, line replaced in memory
    asyncio.run(ed.event({"kind": "result", "line": "🔧 read_file(a.md) ✅ 240 chars"}))
    assert len(ch.sent) == 1 and ch.sent[0].edits == 0
    assert "✅ 240 chars" in ed._body()

    clock.t = 1.2  # past the throttle: now it edits
    asyncio.run(ed.event({"kind": "call", "line": "🔧 list_files() …"}))
    assert ch.sent[0].edits == 1 and "✅ 240 chars" in ch.sent[0].content


def test_editor_rollover_on_full_message():
    ch = FakeChannel()
    clock = FakeClock()
    ed = TransparentProgress(ch, clock)
    long_line = "x" * 100
    for i in range(25):  # 25 * 101 chars >> MAX_MSG_LEN
        clock.t = float(i)  # past throttle each time
        asyncio.run(ed.event({"kind": "call", "line": f"{i} {long_line}"}))

    assert len(ch.sent) >= 2  # overflowed into a fresh message
    for m in ch.sent:
        assert len(m.content) <= MAX_MSG_LEN


def test_finish_edits_last_message_and_chunks_long_reply():
    ch = FakeChannel()
    clock = FakeClock()
    ed = TransparentProgress(ch, clock)
    asyncio.run(ed.event({"kind": "call", "line": "🔧 read_file(a.md) …"}))
    msg = ch.sent[0]

    asyncio.run(ed.finish("the real answer"))
    assert msg.content == "the real answer"
    assert ch.sent == [msg]  # no extra message for a short answer

    big = "word " * 500  # > MAX_MSG_LEN → edit chunk 1, send the rest
    asyncio.run(ed.finish(big))
    assert msg.content == big[: msg.edits and len(msg.content)]
    assert len(ch.sent) >= 2


def test_finish_without_message_just_sends():
    ch = FakeChannel()
    ed = TransparentProgress(ch, FakeClock())
    ed.dead = True  # trail never managed to post
    asyncio.run(ed.finish("hello"))
    assert [m.content for m in ch.sent] == ["hello"]


def test_http_failure_marks_editor_dead():
    ch = FakeChannel(fail_send=True)
    ed = TransparentProgress(ch, FakeClock())
    try:
        asyncio.run(ed.event({"kind": "call", "line": "🔧 x() …"}))
        raised = False
    except discord.HTTPException:
        raised = True
    assert raised and ed.dead
    asyncio.run(ed.event({"kind": "call", "line": "🔧 y() …"}))  # swallowed, no raise
