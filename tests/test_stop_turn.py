"""Live cancellation bypasses the turn queue, but never the session boundary."""

import asyncio
import json
import shlex
import sys
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import discord
import pytest

from bot.catchup import CatchupRunner
from bot.config import DiscordCfg
from bot.gateway import RetryAnswerView
from bot.history import History
from bot.llm import LLMResult, ToolCall
from bot.tools import _run_shell
from bot.turns import NO_ACTIVE_TURN, STOP_ACK, SessionTurns, is_stop_request
from tests.test_catchup import FakeChannel, _gateway, _mention
from tests.test_reactions import Target, make_gateway, make_message
from tests.test_retry_answer import setup_agent
from tests.test_tool_history import _assert_tool_protocol


def incoming(channel, *, text="do work", user=7, guild=10, mid=101):
    message = make_message([])
    message.content = text
    message.id = mid
    message.author.id = user
    message.channel = channel
    message.guild = SimpleNamespace(id=guild)
    message.mentions = []
    return message


def make_bot(agent, *, admin=False):
    cfg = SimpleNamespace(discord=DiscordCfg(reactions=False, transparent=False))
    bot = make_gateway(cfg, agent, [])
    bot._guild_allow = {10}
    bot._is_admin = lambda _: admin
    bot._route = AsyncMock(side_effect=lambda message: message.channel)
    return bot


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 3))


@pytest.mark.parametrize("text", ["หยุด", "หยุดเลย!", "<@999> หยุดนะคะ", "Stop please."])
def test_stop_phrase_matches_only_current_command(text):
    assert is_stop_request(text, 999)
    assert not is_stop_request("ไม่ต้องหยุด", 999)
    assert not is_stop_request("what does stop mean?", 999)


def test_stop_cancels_running_and_queued_turns_without_touching_another_session(tmp_path):
    agent, llm, _ = setup_agent(tmp_path, [])

    async def main():
        room, other = Target([]), Target([])
        other.id = 777
        bot = make_bot(agent)
        active, other_active, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        queued = asyncio.Event()
        cancelled = asyncio.Event()
        prompts = []
        orig = agent.run

        async def observed(key, text, **kw):
            if text == "queued":
                queued.set()
            return await orig(key, text, **kw)

        async def chat(messages, tools):
            text = messages[-1]["content"]
            prompts.append(text)
            if text == "do work":
                active.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            if text == "other":
                other_active.set()
                await release.wait()
            return LLMResult(content=text + " done")

        agent.run = observed
        llm.chat = chat
        first = asyncio.create_task(bot.on_message(incoming(room)))
        second = asyncio.create_task(bot.on_message(incoming(other, text="other", mid=102)))
        await active.wait()
        await other_active.wait()
        waiting = asyncio.create_task(bot.on_message(incoming(room, text="queued", mid=103)))
        await queued.wait()
        stop = incoming(room, text="หยุด", mid=104)
        stop.reference = SimpleNamespace(message_id=99)  # command bypasses reply lookup
        await bot.on_message(stop)
        assert room.events == [("send", STOP_ACK)]
        assert bot._route.await_count == 3  # no auto-thread routing for stop
        await asyncio.gather(first, waiting)
        assert cancelled.is_set() and not second.done()
        assert prompts == ["do work", "other"]
        release.set()
        await second
        await bot.on_message(incoming(room, text="new work", mid=105))
        assert room.events[-1] == ("send", "new work done")
        assert other.events == [("send", "other done")]

    run(main())


def test_stop_respects_requester_user_and_guild_allowlists():
    async def main():
        started = asyncio.Event()
        room = Target([])

        async def agent_run(*args, **kwargs):
            started.set()
            await asyncio.Future()

        bot = make_bot(SimpleNamespace(run=agent_run))
        bot._user_allow = {7, 8}
        task = asyncio.create_task(bot.on_message(incoming(room)))
        await started.wait()
        for user, guild in [(9, 10), (7, 99), (8, 10)]:
            stop = incoming(room, text="<@999> stop", user=user, guild=guild)
            stop.mentions = [bot.user]
            await bot.on_message(stop)
        assert room.events == [("send", NO_ACTIVE_TURN)]
        assert not task.done()
        await bot.on_message(incoming(room, text="stop"))
        await task
        assert room.events[-1] == ("send", STOP_ACK)

    run(main())


def test_cancel_mid_batch_persists_known_unknown_and_unrun_results(tmp_path):
    agent, llm, _ = setup_agent(tmp_path, [LLMResult(tool_calls=[
        ToolCall(name, name, {}) for name in ("first", "pending", "later")
    ]), LLMResult(content="fresh reply")])

    async def main():
        room = Target([])
        bot = make_bot(agent)
        entered = asyncio.Event()
        calls = []

        async def dispatch(name, *args):
            calls.append(name)
            if name == "first":
                return "first finished"
            entered.set()
            await asyncio.Future()

        agent.registry.dispatch = dispatch
        running = asyncio.create_task(bot.on_message(incoming(room)))
        await entered.wait()
        await bot.on_message(incoming(room, text="stop"))
        await running
        assert calls == ["first", "pending"]
        assert not agent._answer_checkpoints
        messages = json.loads(agent._session_file("555").read_text())
        _assert_tool_protocol(messages)
        first, pending, later = [m["content"] for m in messages if m["role"] == "tool"]
        assert first == "first finished" and "outcome unknown" in pending and "not run" in later
        await bot.on_message(incoming(room, text="new"))
        assert room.events == [("send", STOP_ACK), ("send", "fresh reply")]
        assert len(llm.seen) == 2

    run(main())


def test_admin_can_stop_scheduled_turn_without_cancelling_scheduler_task():
    async def main():
        room = Target([])
        started = asyncio.Event()

        async def agent_run(*args, **kwargs):
            started.set()
            await asyncio.Future()

        bot = make_bot(SimpleNamespace(run=agent_run), admin=True)
        bot.get_channel = lambda channel_id: room
        scheduled = asyncio.create_task(bot.run_scheduled(str(room.id), "timer"))
        await started.wait()
        await bot.on_message(incoming(room, text="stop"))
        assert await scheduled is False and not scheduled.cancelled()
        assert room.events == [("send", STOP_ACK)]

    run(main())

def test_cancel_retry_during_generation_does_not_send_answer(tmp_path):
    from bot.agent import AnswerUnavailable

    agent, llm, _ = setup_agent(tmp_path, [
        LLMResult(tool_calls=[ToolCall("a", "a", {})]), TimeoutError(),
    ])
    agent.registry.dispatch = AsyncMock(return_value="completed")

    async def main():
        room = Target([])
        bot = make_bot(agent)
        with pytest.raises(AnswerUnavailable) as failed:
            await agent.run("555", "request", user_id="7")
        checkpoint = failed.value.checkpoint
        started = asyncio.Event()

        async def chat(messages, tools):
            assert tools is None
            started.set()
            await asyncio.Future()

        llm.chat = chat
        view = RetryAnswerView(bot, checkpoint, None)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=7), channel_id=555, guild_id=10,
            response=SimpleNamespace(defer=AsyncMock()),
            message=SimpleNamespace(edit=AsyncMock()), edit_original_response=AsyncMock(),
        )
        retry = asyncio.create_task(view.children[0].callback(cast(discord.Interaction, interaction)))
        await started.wait()
        await bot.on_message(incoming(room, text="stop"))
        await retry
        assert view.is_finished()
        interaction.message.edit.assert_awaited_once_with(content=STOP_ACK, view=None)
        interaction.edit_original_response.assert_not_awaited()
        assert await agent.retry_answer(checkpoint, session_key="555", user_id="7") is None
        assert room.events == [("send", STOP_ACK)]

    run(main())
    agent.registry.dispatch.assert_awaited_once()


def test_stopped_catchup_is_not_replayed_and_offline_stop_is_ignored(tmp_path):
    async def main():
        hist = History(tmp_path / "history.db")
        hist.catchup_set("42", "5")
        gw, _ = _gateway(hist)
        channel = FakeChannel(42, msgs=[_mention(6, "stop"), _mention(7)])
        bot = make_bot(gw.agent, admin=True)
        runner = CatchupRunner(bot, bot._turns)
        bot.cfg.catchup = gw.cfg.catchup
        entered = asyncio.Event()

        async def digest(key, prompt):
            assert "missed 7" in prompt and "stop" not in prompt
            entered.set()
            await asyncio.Future()

        bot.agent.run = digest
        running = asyncio.create_task(runner._process(channel, "mention"))
        await entered.wait()
        await bot.on_message(incoming(channel, text="stop"))
        await running
        assert hist.catchup_last("42") == "7"
        assert all(m.content != "digest reply" for m in channel.sent)
        await runner._process(channel, "mention")
        assert len(channel.sent) == 2  # progress message and stop receipt

    run(main())


def test_cancel_running_shell_before_delayed_file_write(tmp_path):
    agent, _, _ = setup_agent(tmp_path, [])
    ctx = agent.registry.ctx
    ctx.cfg.workspace.mkdir(exist_ok=True)
    script = ("import pathlib,time; pathlib.Path('started').touch(); "
              "time.sleep(0.8); pathlib.Path('finished').touch()")
    command = shlex.join([sys.executable, "-c", script]) + " & wait"

    async def main():
        task = asyncio.create_task(_run_shell(ctx, command))
        try:
            while not (ctx.cfg.workspace / "started").exists():
                if task.done():
                    await task
                    pytest.fail("command exited before writing its marker")
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0.9)
        assert not (ctx.cfg.workspace / "finished").exists()

    run(main())

def test_stop_does_not_swallow_an_independent_shutdown_cancellation():
    async def main():
        turns = SessionTurns()
        entered = asyncio.Event()

        async def worker():
            with turns.track("room", 7):
                entered.set()
                await asyncio.Future()

        task = asyncio.create_task(worker())
        await entered.wait()
        assert turns.stop("room", 7, is_admin=False)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not turns.stop("room", 7, is_admin=False)

    run(main())
