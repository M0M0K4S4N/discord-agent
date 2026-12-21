"""Discord answer recovery never re-enters the side-effecting tool loop."""

import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from bot.agent import Agent, AnswerUnavailable
from bot.config import RemindersCfg
from bot.llm import LLMClient, LLMResult, ToolCall
from bot.reminders import Reminders
from bot.tools import Tool
from tests.test_agent import make_setup
from tests.test_reactions import make_gateway, make_message
from tests.test_tool_history import StrictLLM, _assert_tool_protocol


class FailingLLM(StrictLLM):
    async def chat(self, messages, tools):
        result = await super().chat(messages, tools)
        if isinstance(result, Exception):
            raise result
        return result


def tool_calls(*ids):
    return LLMResult(tool_calls=[ToolCall(i, "send_file", {}) for i in ids])


def setup_agent(tmp_path, script):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FailingLLM(script)
    agent = Agent(cfg.agent, cast(LLMClient, llm), skills, registry, state_dir=cfg.state_dir)
    return agent, llm, cfg


def test_retry_reuses_complete_batch_and_never_dispatches(tmp_path, monkeypatch):
    agent, llm, cfg = setup_agent(tmp_path, [
        tool_calls("a", "b"), TimeoutError(), TimeoutError(), tool_calls("forged"),
        LLMResult(content="Both files were sent."),
    ])
    cfg.agent.max_tool_iterations = 1  # failure in final tools-disabled wrap-up
    dispatch = AsyncMock(return_value="file sent")
    monkeypatch.setattr(agent.registry, "dispatch", dispatch)

    async def main():
        with pytest.raises(AnswerUnavailable) as failed:
            await agent.run("channel", "send both files", user_id="7")
        checkpoint = failed.value.checkpoint
        assert checkpoint.completed == 2
        assert await agent.retry_answer(checkpoint, session_key="other", user_id="7") is None
        assert await agent.retry_answer(checkpoint, session_key="channel", user_id="9") is None
        with pytest.raises(TimeoutError):
            await agent.retry_answer(checkpoint, session_key="channel", user_id="7")
        with pytest.raises(RuntimeError, match="without tools"):
            await agent.retry_answer(checkpoint, session_key="channel", user_id="7")
        # Concurrent callbacks cannot both consume the same checkpoint.
        async def retry():
            return await agent.retry_answer(checkpoint, session_key="channel", user_id="7")

        assert await asyncio.gather(retry(), retry()) == ["Both files were sent.", None]

    asyncio.run(main())
    assert dispatch.await_count == 2
    assert all(schema is None for _, schema in llm.seen[1:])
    assert [m["content"] for m in llm.seen[-1][0] if m["role"] == "tool"] == ["file sent"] * 2
    saved = agent._session_file("channel").read_text()
    assert saved.count("send both files") == 1
    assert saved.count("Both files were sent.") == 1


@pytest.mark.parametrize("invalidate", ["new_turn", "reset", "expired"])
def test_stale_checkpoint_cannot_answer(tmp_path, monkeypatch, invalidate):
    agent, llm, _ = setup_agent(tmp_path, [tool_calls("a"), TimeoutError(), LLMResult(content="new")])
    monkeypatch.setattr(agent.registry, "dispatch", AsyncMock(return_value="file sent"))
    if invalidate == "expired":
        monkeypatch.setattr("bot.agent.ANSWER_RETRY_SECONDS", 0)

    async def main():
        with pytest.raises(AnswerUnavailable) as failed:
            await agent.run("channel", "send file", user_id="7")
        if invalidate == "new_turn":
            assert await agent.run("channel", "new question", user_id="7") == "new"
        elif invalidate == "reset":
            await agent.reset("channel")
        assert await agent.retry_answer(failed.value.checkpoint, session_key="channel", user_id="7") is None

    asyncio.run(main())
    assert len(llm.seen) == (3 if invalidate == "new_turn" else 2)


def test_interrupted_batch_preserves_known_results_and_skips_remaining_calls(tmp_path):
    agent, llm, cfg = setup_agent(tmp_path, [LLMResult(tool_calls=[
        ToolCall(i, "deliver", {}) for i in ("a", "b", "c")])])
    deliver = AsyncMock(side_effect=["first file sent", TimeoutError("private detail")])
    agent.registry.tools.append(Tool("deliver", "deliver a file", {}, deliver))
    bot = make_gateway(cfg, agent, [])
    bot.cfg.discord.transparent = False

    async def main():
        message = make_message([])
        target = await bot._route(message)
        target.send = AsyncMock()
        await bot.on_message(message)
        target.send.assert_awaited_once()
        notice = target.send.await_args.args[0]
        assert "1 result(s) received" in notice
        assert "`deliver` outcome is unknown" in notice and "1 later call(s) not run" in notice
        assert not target.send.await_args.kwargs

    asyncio.run(main())
    assert not agent._answer_checkpoints and len(llm.seen) == 1 and deliver.await_count == 2
    msgs = agent.sessions["555"]
    _assert_tool_protocol(msgs)
    assert msgs[-3]["content"] == "first file sent"
    assert "outcome unknown" in msgs[-2]["content"]
    assert "not run" in msgs[-1]["content"]
    assert "private detail" not in str(msgs)


def test_real_reminder_store_gets_one_row_after_answer_retry(tmp_path):
    call = ToolCall("r1", "remind", {"due": 2000, "text": "water plants"})
    agent, llm, _ = setup_agent(tmp_path, [
        LLMResult(tool_calls=[call]), TimeoutError(), LLMResult(content="Reminder scheduled."),
    ])
    reminders = Reminders(tmp_path / "reminders.db", RemindersCfg(), now=lambda: 1000)
    agent.registry.ctx.reminders = reminders
    agent.registry.rebuild()

    async def main():
        try:
            with pytest.raises(AnswerUnavailable) as failed:
                await agent.run("555", "remind me to water plants", user_id="7")
            assert len(reminders.pending()) == 1
            assert await agent.retry_answer(
                failed.value.checkpoint, session_key="555", user_id="7") == "Reminder scheduled."
            [reminder] = reminders.pending()
            assert (reminder.text, reminder.channel_id, reminder.user_id) == ("water plants", "555", "7")
            assert llm.seen[-1][1] is None
        finally:
            reminders.close()

    asyncio.run(main())


def test_mcp_timeout_is_not_returned_as_an_ordinary_tool_result(tmp_path):
    agent, _, _ = setup_agent(tmp_path, [])
    worker = SimpleNamespace(request=AsyncMock(side_effect=TimeoutError()))
    agent.registry.ctx.mcp.workers["remote"] = worker
    with pytest.raises(TimeoutError):
        asyncio.run(agent.registry.ctx.mcp.call("remote", "write_record", {}))
    worker.request.assert_awaited_once()


def test_failure_before_any_tool_result_has_no_retry(tmp_path):
    agent, _, _ = setup_agent(tmp_path, [TimeoutError()])
    with pytest.raises(TimeoutError):
        asyncio.run(agent.run("channel", "hello", user_id="7"))
    assert not agent._answer_checkpoints


@pytest.mark.parametrize("transparent", [True, False])
def test_gateway_retry_button_edits_original_notice_and_never_resends_file(tmp_path, transparent):
    call = ToolCall("a", "send_file", {"path": "report.txt"})
    agent, llm, cfg = setup_agent(tmp_path, [
        LLMResult(tool_calls=[call]), TimeoutError("private provider error"), LLMResult(content="File sent."),
    ])
    cfg.workspace.mkdir()
    report = cfg.workspace / "report.txt"
    report.write_text("example report", encoding="utf-8")
    send_file = AsyncMock(return_value=(True, ""))
    agent.registry.ctx.send_files = send_file
    cfg.discord.transparent = transparent
    events = []
    bot = make_gateway(cfg, agent, events)
    bot._guild_allow = {10}
    message = make_message(events)
    payloads = []

    async def edit(content, **kw):
        payloads.append((content, kw))

    async def send(content, **kw):
        payloads.append((content, kw))
        return SimpleNamespace(edit=edit)

    def interaction(user=7, channel=555, guild=10):
        return SimpleNamespace(
            user=SimpleNamespace(id=user), channel_id=channel, guild_id=guild,
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()),
        )

    async def main():
        target = await bot._route(message)
        target.send = send
        await bot.on_message(message)
        content, options = payloads[-1]
        assert "private provider error" not in content
        assert "without running tools again" in content
        view = options["view"]
        button = view.children[0]
        assert button.label == "Retry answer"
        for denied in (interaction(user=8), interaction(channel=999), interaction(guild=99)):
            await button.callback(denied)
            denied.response.defer.assert_not_awaited()
            denied.response.send_message.assert_awaited_once()
        assert len(llm.seen) == 2
        allowed = interaction()
        await button.callback(allowed)
        allowed.response.defer.assert_awaited_once()
        allowed.edit_original_response.assert_awaited_once_with(content="File sent.", view=None)
        assert view.is_finished()

    asyncio.run(main())
    send_file.assert_awaited_once_with("555", report, "")
    assert llm.seen[-1][1] is None
    assert ("remove", "⚠️") in events and events[-1] == ("add", "✅")
