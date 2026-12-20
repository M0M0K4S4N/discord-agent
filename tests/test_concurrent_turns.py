import asyncio
from types import SimpleNamespace
from typing import cast

import pytest

from bot.agent import Agent
from bot.config import AgentCfg, DiscordCfg
from bot.gateway import AgentBot
from bot.llm import LLMClient, LLMResult, ToolCall
from bot.secrets import SecretStore
from bot.tools import current_tool_session
from tests.test_agent import make_setup
from tests.test_reactions import Target, make_gateway, make_message


def test_parallel_channels_and_fifo_with_global_cap(tmp_path):
    async def scenario():
        registry, skills, cfg = make_setup(tmp_path, AgentCfg(max_concurrent_turns=2))
        entered = asyncio.Queue()
        release = {name: asyncio.Event() for name in ("a1", "a2", "b1", "c1")}
        seen = {}

        class LLM:
            async def chat(self, messages, tools):
                name = messages[-1]["content"]
                seen[name] = [message["content"] for message in messages[1:]]
                entered.put_nowait(name)
                await release[name].wait()
                return LLMResult(content="reply " + name)

        agent = Agent(cfg.agent, cast(LLMClient, LLM()), skills, registry)
        async with asyncio.TaskGroup() as group:
            group.create_task(agent.run("a", "a1", user_id="1"))
            assert await entered.get() == "a1"
            group.create_task(agent.run("a", "a2", user_id="2"))
            group.create_task(agent.run("b", "b1", user_id="3"))
            assert await entered.get() == "b1"
            group.create_task(agent.run("c", "c1", user_id="4"))
            await asyncio.sleep(0)
            assert entered.empty()
            release["b1"].set()
            assert await entered.get() == "c1"
            release["a1"].set()
            assert await entered.get() == "a2"
            release["a2"].set()
            release["c1"].set()

        assert seen == {"a1": ["a1"], "a2": ["a1", "reply a1", "a2"],
                        "b1": ["b1"], "c1": ["c1"]}
        assert not agent._session_locks

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_progress_and_secret_names_are_isolated_between_turns(tmp_path):
    async def scenario():
        registry, skills, cfg = make_setup(tmp_path)
        template = SecretStore()
        registry.ctx.secrets = template
        both_prompted = asyncio.Event()
        scopes = {}
        trails = {"a": [], "b": []}
        dispatched = {}

        async def dispatch(name, args, is_admin):
            session = current_tool_session()
            assert session is not None and session.secrets is not None
            key = session.session_key
            assert session.user_id == key
            if name == "ask_secret":
                scopes[key] = session.secrets
                session.secrets.put("pw", f"fixture-{key}")
                session.secrets.put("unused", f"unused-{key}")
                if len(scopes) == 2:
                    both_prompted.set()
                await both_prompted.wait()
                return "saved as {{secret:pw}}"
            dispatched[key] = args["value"]
            return "used"

        registry.dispatch = dispatch

        class LLM:
            async def chat(self, messages, tools):
                key = messages[1]["content"]
                if messages[-1]["role"] == "user":
                    return LLMResult(content="", tool_calls=[ToolCall(
                        id="ask", name="ask_secret", arguments={"name": "pw", "prompt": key})])
                if messages[-1]["tool_call_id"] == "ask":
                    return LLMResult(content="", tool_calls=[ToolCall(
                        id="use", name="use_secret", arguments={"value": "{{secret:pw}}"})])
                return LLMResult(content=f"reply {key}")

        async def progress_a(event):
            trails["a"].append(event)
            raise RuntimeError("unavailable")

        async def progress_b(event):
            trails["b"].append(event)

        agent = Agent(cfg.agent, cast(LLMClient, LLM()), skills, registry)
        assert await asyncio.gather(
            agent.run("a", "a", user_id="a", progress=progress_a),
            agent.run("b", "b", user_id="b", progress=progress_b),
        ) == ["reply a", "reply b"]
        assert dispatched == {"a": "fixture-a", "b": "fixture-b"}
        assert [event["kind"] for event in trails["b"]] == ["call", "result", "call", "result"]
        assert '"prompt": "b"' in trails["b"][0]["line"]
        assert len(trails["a"]) == 1 and '"prompt": "a"' in trails["a"][0]["line"]
        assert "fixture-" not in repr(trails)
        assert all(len(scope) == 0 and not scope.put("pw", "late") for scope in scopes.values())
        assert len(template) == 0

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_reset_waits_and_cancelled_turn_releases_capacity(tmp_path):
    async def scenario():
        registry, skills, cfg = make_setup(tmp_path, AgentCfg(max_concurrent_turns=1))
        started = asyncio.Event()

        class LLM:
            async def chat(self, messages, tools):
                if messages[-1]["content"] == "hold":
                    started.set()
                    await asyncio.Future()
                return LLMResult(content="done")

        agent = Agent(cfg.agent, cast(LLMClient, LLM()), skills, registry)
        turn = asyncio.create_task(agent.run("a", "hold"))
        await started.wait()
        reset = asyncio.create_task(agent.reset("a"))
        await asyncio.sleep(0)
        assert not reset.done()
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        await reset
        assert "a" not in agent.sessions
        assert await agent.run("b", "new turn") == "done"

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_gateway_routes_overlapping_live_and_scheduled_turns(tmp_path, monkeypatch):
    async def scenario():
        registry, skills, cfg = make_setup(tmp_path)
        entered = set()
        both = asyncio.Event()
        progress = {555: [], 777: []}
        replies = {}

        class Trail:
            def __init__(self, channel):
                self.key = channel.id

            async def event(self, event):
                progress[self.key].append(event["line"])

            async def finish(self, reply):
                replies[self.key] = reply

        class LLM:
            async def chat(self, messages, tools):
                key = messages[1]["content"]
                if messages[-1]["role"] == "user":
                    entered.add(key)
                    if len(entered) == 2:
                        both.set()
                    await both.wait()
                    return LLMResult(content="", tool_calls=[ToolCall(
                        id="read", name="read_skill", arguments={"name": key})])
                return LLMResult(content=f"reply to {key}")

        monkeypatch.setattr("bot.gateway.TransparentProgress", Trail)
        agent = Agent(cfg.agent, cast(LLMClient, LLM()), skills, registry)
        gateway = make_gateway(SimpleNamespace(discord=DiscordCfg(transparent=True)), agent, [])
        scheduled = Target([])
        scheduled.id = 777
        gateway.get_channel = lambda key: scheduled if key == 777 else None
        _, sent = await asyncio.gather(
            gateway.on_message(make_message([])), gateway.run_scheduled("777", "timer"))
        assert sent
        assert replies == {555: "reply to help me", 777: "reply to [scheduled task] timer"}
        assert len(progress[555]) == len(progress[777]) == 2
        assert all("help me" in line and "timer" not in line for line in progress[555])
        assert all("timer" in line and "help me" not in line for line in progress[777])

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


@pytest.mark.parametrize("value", [0, -1, True, "8"])
def test_invalid_concurrency_limit(value):
    with pytest.raises(ValueError, match="max_concurrent_turns"):
        AgentCfg(max_concurrent_turns=value)
