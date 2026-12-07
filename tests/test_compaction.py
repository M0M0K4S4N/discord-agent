import asyncio

from bot.agent import Agent, COMPACTION_MARKER
from bot.config import CompressionCfg
from bot.llm import LLMResult

from tests.test_agent import make_setup


class CompactFakeLLM:
    """Scripted chat client: tools=None means this is the summarizer call."""

    def __init__(self, script, summary="SUMMARY TEXT"):
        self.script = list(script)
        self.summary = summary
        self.summary_prompts = []

    async def chat(self, messages, tools):
        if tools is None:
            self.summary_prompts.append(messages[-1]["content"])
            return LLMResult(content=self.summary, prompt_tokens=10, completion_tokens=10)
        return self.script.pop(0)


def _make(tmp_path, script, compression):
    registry, skills, cfg = make_setup(tmp_path)
    llm = CompactFakeLLM(script)
    agent = Agent(cfg.agent, llm, skills, registry, compression=compression)
    return agent, llm


def test_auto_compaction_on_high_usage(tmp_path):
    agent, llm = _make(tmp_path, [LLMResult(content="ok")],
                       CompressionCfg(context_length=100, threshold=0.5, protect_last_n=4))
    # pretend the previous call reported 500 prompt tokens -> past the 50-token bar
    agent._last_usage["s"] = 500
    agent.sessions["s"] = [
        {"role": "user", "content": "kickoff message"},
        {"role": "assistant", "content": "kickoff reply"},
    ] + [m for i in range(15)
         for m in ({"role": "user", "content": f"m{i}"},
                   {"role": "assistant", "content": f"a{i}"})]
    asyncio.run(agent.run("s", "what color is the sky"))

    assert len(llm.summary_prompts) == 1  # summarizer fired exactly once
    msgs = agent.sessions["s"]
    assert msgs[0]["role"] == "system"
    assert msgs[1]["content"] == "kickoff message"  # opening exchange preserved
    assert msgs[2]["content"] == "kickoff reply"
    assert msgs[3]["role"] == "user" and msgs[3]["content"].startswith(COMPACTION_MARKER)
    assert "SUMMARY TEXT" in msgs[3]["content"]
    assert msgs[-2]["content"] == "what color is the sky"  # current turn verbatim
    assert msgs[-1]["role"] == "assistant"  # the reply still lands on top
    assert len(msgs) < 34  # the middle is actually gone
    assert any(m.get("role") == "user" for m in msgs[4:])  # a real user msg survives


def test_below_threshold_no_compaction(tmp_path):
    agent, llm = _make(tmp_path, [LLMResult(content="ok")],
                       CompressionCfg(context_length=10_000, threshold=0.5))
    agent.sessions["s"] = [m for i in range(15)
                           for m in ({"role": "user", "content": f"m{i}"},
                                     {"role": "assistant", "content": f"a{i}"})]
    agent._last_usage["s"] = 10  # real usage well below threshold * context_length
    asyncio.run(agent.run("s", "hello"))
    assert llm.summary_prompts == []  # never fired — real usage and the
    # chars/4 estimate (incl. system prompt) both stay under the 5,000-token line
    assert not any((isinstance(m.get("content"), str)
                    and m["content"].startswith(COMPACTION_MARKER))
                   for m in agent.sessions["s"])


def test_tool_groups_never_split(tmp_path):
    agent, llm = _make(tmp_path, [LLMResult(content="done")],
                       CompressionCfg(context_length=100, threshold=0.5, protect_last_n=3))
    msgs = [m for i in range(6)
            for m in ({"role": "user", "content": f"m{i}"},
                      {"role": "assistant", "content": f"a{i}"})]
    # two tool groups near the tail boundary + one in the tail
    msgs += [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "r1"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "t2", "type": "function", "function": {"name": "b", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t2", "content": "r2"},
        {"role": "user", "content": "final question"},
    ]
    agent.sessions["s"] = msgs
    agent._last_usage["s"] = 999
    asyncio.run(agent.run("s", "another question"))

    final = agent.sessions["s"]
    # every tool message must sit directly after its parent assistant
    for i, m in enumerate(final):
        if m.get("role") == "tool":
            parent = final[i - 1]
            assert parent.get("role") == "assistant" and parent.get("tool_calls")


def test_previous_summary_is_updated_not_duplicated(tmp_path):
    agent, llm = _make(tmp_path, [LLMResult(content="ok")],
                       CompressionCfg(context_length=100, threshold=0.5, protect_last_n=4))
    agent.sessions["s"] = [
        {"role": "user", "content": f"{COMPACTION_MARKER}\nold summary content"},
        {"role": "assistant", "content": "ack"},
    ] + [m for i in range(15)
         for m in ({"role": "user", "content": f"m{i}"},
                   {"role": "assistant", "content": f"a{i}"})]
    agent._last_usage["s"] = 999
    asyncio.run(agent.run("s", "next"))

    assert len(llm.summary_prompts) == 1
    assert "old summary content" in llm.summary_prompts[0]  # fed back for an update
    final = agent.sessions["s"]
    markers = [m for m in final if isinstance(m.get("content"), str)
               and m["content"].startswith(COMPACTION_MARKER)]
    assert len(markers) == 1  # exactly one cumulative summary at all times


def test_empty_summary_keeps_session(tmp_path):
    agent, llm = _make(tmp_path, [LLMResult(content="ok")],
                       CompressionCfg(context_length=100, threshold=0.5))
    agent._last_usage["s"] = 999
    agent.sessions["s"] = [m for i in range(20)
                           for m in ({"role": "user", "content": f"m{i}"},
                                     {"role": "assistant", "content": f"a{i}"})]
    llm.summary = "  "  # summarizer fails
    asyncio.run(agent.run("s", "hi"))
    assert llm.summary_prompts and not any(
        (isinstance(m.get("content"), str) and m["content"].startswith(COMPACTION_MARKER))
        for m in agent.sessions["s"])


def test_disabled_and_compact_now(tmp_path):
    # compression=None: nothing fires, compact_now explains itself
    registry, skills, cfg = make_setup(tmp_path)
    llm = CompactFakeLLM([LLMResult(content="ok")])
    agent = Agent(cfg.agent, llm, skills, registry, compression=None)
    agent.sessions["s"] = [m for i in range(20)
                           for m in ({"role": "user", "content": f"m{i}"},
                                     {"role": "assistant", "content": f"a{i}"})]
    asyncio.run(agent.run("s", "hi"))
    assert llm.summary_prompts == []
    assert "disabled" in asyncio.run(agent.compact_now("s"))

    # enabled + manual trigger
    agent2, llm2 = _make(tmp_path / "b", [LLMResult(content="ok")],
                         CompressionCfg(context_length=100, threshold=0.5, protect_last_n=4))
    agent2.sessions["s"] = [m for i in range(20)
                            for m in ({"role": "user", "content": f"m{i}"},
                                      {"role": "assistant", "content": f"a{i}"})]
    out = asyncio.run(agent2.compact_now("s"))
    assert "->" in out
    assert len(llm2.summary_prompts) == 1
