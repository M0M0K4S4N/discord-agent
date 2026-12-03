import asyncio

from bot.agent import Agent
from bot.tooltext import has_markup, recover, strip_markup
from bot.llm import LLMResult
from tests.test_agent import FakeLLM, make_setup

# Exactly what the endpoint returned to the bug report.
BARE_CALL = """<｜｜DSML｜｜ tool_calls>
<｜｜DSML｜｜ invoke name="redmine_status">
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>"""

CALL_WITH_ARGS = """<｜｜DSML｜｜ tool_calls>
<｜｜DSML｜｜ invoke name="read_skill">
<｜｜DSML｜｜ parameter name="name" string="true">notes</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ tool_calls>"""


def test_bare_call_is_recovered_with_no_arguments():
    got = recover(BARE_CALL, known={"redmine_status"})
    assert [c.name for c in got.calls] == ["redmine_status"]
    assert got.calls[0].arguments == {}
    assert got.calls[0].id.startswith("call_")
    assert got.text == ""


def test_parameters_are_coerced_by_their_string_flag():
    got = recover(CALL_WITH_ARGS)
    assert got.calls[0].arguments == {"name": "notes"}

    mixed = """<｜｜DSML｜｜ invoke name="remind">
<｜｜DSML｜｜ parameter name="text" string="true">standup</｜｜DSML｜｜ parameter>
<｜｜DSML｜｜ parameter name="days" string="false">[1, 2]</｜｜DSML｜｜ parameter>
<｜｜DSML｜｜ parameter name="channel_id" string="true">123</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>"""
    args = recover(mixed).calls[0].arguments
    assert args == {"text": "standup", "days": [1, 2], "channel_id": "123"}
    assert args["channel_id"] == "123"  # string="true" keeps the id a string


def test_unknown_tool_is_never_executed():
    got = recover(CALL_WITH_ARGS, known={"remind"})
    assert got.calls == []


def test_prose_around_markup_survives():
    got = recover("checking now\n" + BARE_CALL + "\nstill here", known={"redmine_status"})
    assert len(got.calls) == 1
    assert got.text == "checking now\n\nstill here"


def test_qwen_style_json_call():
    got = recover('<tool_call>{"name": "read_skill", "arguments": {"name": "notes"}}</tool_call>')
    assert got.calls[0].name == "read_skill"
    assert got.calls[0].arguments == {"name": "notes"}
    assert got.text == ""


def test_strip_markup():
    assert has_markup(BARE_CALL) is True
    assert has_markup("plain answer") is False
    assert "DSML" not in strip_markup(BARE_CALL)
    assert strip_markup(BARE_CALL) == ""


def test_agent_executes_a_text_tool_call(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([
        LLMResult(content=CALL_WITH_ARGS),  # no tool_calls: markup only
        LLMResult(content="done: loaded notes"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)

    reply = asyncio.run(agent.run("s1", "open the notes skill", is_admin=False))

    assert reply == "done: loaded notes"
    msgs = agent.sessions["s1"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool", "assistant"]
    assert "BODY-OF-NOTES" in msgs[3]["content"]
    assert msgs[2]["tool_calls"][0]["function"]["name"] == "read_skill"
    assert msgs[2]["content"] == ""


def test_agent_nudges_once_then_answers(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    unknown = BARE_CALL.replace("redmine_status", "no_such_tool")
    llm = FakeLLM([
        LLMResult(content=unknown),
        LLMResult(content="sorry, retrying"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)

    reply = asyncio.run(agent.run("s1", "do it", is_admin=False))

    assert reply == "sorry, retrying"
    assert len(llm.seen) == 2
    roles = [m["role"] for m in llm.seen[1][0]]
    assert roles.count("system") == 2  # prompt + nudge


def test_markup_never_reaches_the_user(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    unknown = BARE_CALL.replace("redmine_status", "no_such_tool")
    llm = FakeLLM([LLMResult(content=unknown), LLMResult(content=unknown)])
    agent = Agent(cfg.agent, llm, skills, registry)

    reply = asyncio.run(agent.run("s1", "do it", is_admin=False))

    assert "DSML" not in reply
    assert reply == "(empty reply)"
