"""Approval authorization and Discord notification with no live Discord calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from bot.agent import Agent
from bot.gateway import AgentBot
from bot.tools import ToolSession, reset_tool_session, set_tool_session
from tests.test_plugins import HELLO_MAIN, make, submit


def gateway(reg, admins=(42,)):
    cfg = reg.ctx.cfg
    cfg.discord.admin_commands = []  # does not disable revision authorization
    cfg.discord.admin_users = list(map(str, admins))
    bot = AgentBot(cfg, "unused.yaml", MagicMock(spec=Agent), reg.ctx.skills, reg, reg.ctx.mcp)
    bot._register_commands()
    return bot


def interaction(user_id):
    return SimpleNamespace(user=SimpleNamespace(id=user_id), response=AsyncMock(),
                           followup=AsyncMock())


def test_slash_approval_requires_configured_admin_and_exact_revision(tmp_path):
    mgr, reg = make(tmp_path)
    revision = submit(mgr, "dice", {"main.py": HELLO_MAIN})
    command = gateway(reg).tree.get_command("plugins")

    async def drive():
        stranger = interaction(7)
        await command.callback(stranger, "approve", "dice", revision)
        assert "admin only" in stranger.response.send_message.await_args.args[0]
        assert not mgr.loaded and mgr.pending_revision("dice") == revision
        await command.callback(stranger, "inspect", "dice", revision)
        assert "admin only" in stranger.response.send_message.await_args.args[0]

        admin = interaction(42)
        await command.callback(admin, "inspect", "dice", revision, "main.py")
        admin.response.defer.assert_awaited_once_with(ephemeral=True)
        attachment = admin.followup.send.await_args.kwargs["file"]
        assert b"class Plugin" in attachment.fp.read()
        assert admin.followup.send.await_args.kwargs["ephemeral"]
        assert not mgr.loaded
        await command.callback(admin, "approve", "dice", "1" * 12)
        assert "not the pending revision" in admin.followup.send.await_args.args[0]
        assert not mgr.loaded
        await command.callback(admin, "approve", "dice", revision)
        assert f"approved revision {revision}" in admin.followup.send.await_args.args[0]
        assert await reg.dispatch("roll_dice", {}, is_admin=False) == "rolled: 1d6"

    asyncio.run(drive())


def test_plugin_command_acknowledges_before_plugin_work(tmp_path):
    mgr, reg = make(tmp_path)
    revision = submit(mgr, "dice", {"main.py": HELLO_MAIN})
    command = gateway(reg).tree.get_command("plugins")

    async def drive():
        for action, method in [("list", "list"), ("reload", "reload"),
                               ("inspect", "read"), ("approve", "approve")]:
            ctx = interaction(42)
            original = getattr(mgr, method)

            def checked(*args, **kwargs):
                ctx.response.defer.assert_awaited_once_with(ephemeral=True)
                return original(*args, **kwargs)

            setattr(mgr, method, checked)
            try:
                await command.callback(ctx, action, "dice", revision)
                ctx.followup.send.assert_awaited_once()
                ctx.response.send_message.assert_not_awaited()
            finally:
                setattr(mgr, method, original)

    asyncio.run(drive())


def test_expired_plugin_approval_does_not_activate_revision(tmp_path):
    mgr, reg = make(tmp_path)
    revision = submit(mgr, "dice", {"main.py": HELLO_MAIN})
    command = gateway(reg).tree.get_command("plugins")
    ctx = interaction(42)
    ctx.response.defer.side_effect = discord.NotFound(
        MagicMock(status=404, reason="Not Found"),
        {"code": 10062, "message": "Unknown interaction"},
    )
    asyncio.run(command.callback(ctx, "approve", "dice", revision))
    assert mgr.pending_revision("dice") == revision and not mgr.loaded
    ctx.followup.send.assert_not_awaited()


def test_agent_can_submit_and_request_review_but_cannot_approve(tmp_path):
    mgr, reg = make(tmp_path)
    reg.rebuild()
    reg.ctx.plugin_notice = AsyncMock(return_value=True)

    async def drive():
        token = set_tool_session(ToolSession("123", "7"))
        try:
            args = {"name": "dice", "files": {"main.py": HELLO_MAIN}}
            assert "PENDING APPROVAL" in await reg.dispatch("plugin_create", args, is_admin=False)
            revision = mgr.pending_revision("dice")
            assert revision and not mgr.loaded
            reg.ctx.plugin_notice.assert_not_awaited()
            await reg.dispatch("plugin_request_approval", {"name": "dice"}, is_admin=False)
            reg.ctx.plugin_notice.assert_awaited_once_with("123", "dice", revision)
            reg.ctx.plugin_notice.side_effect = TimeoutError
            result = await reg.dispatch("plugin_create", {**args, "notify_admin": True}, is_admin=False)
            assert "PENDING APPROVAL" in result and "Could not tag" in result
            assert mgr.pending_revision("dice") == revision
            assert "unknown tool" in await reg.dispatch("plugin_approve", {"name": "dice"}, is_admin=True)
        finally:
            reset_tool_session(token)

    asyncio.run(drive())


def test_notice_tags_only_visible_admins_in_same_channel(tmp_path):
    _, reg = make(tmp_path)
    bot = gateway(reg, admins=(42, 43))
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = SimpleNamespace(id=81, get_member=lambda uid: uid)
    channel.permissions_for.side_effect = lambda uid: SimpleNamespace(view_channel=uid == 42)
    bot.get_channel = MagicMock(return_value=channel)
    bot.fetch_channel = AsyncMock()

    async def drive():
        assert await bot.notify_plugin_approval("123", "dice", "1" * 12)
        bot.get_channel.assert_called_once_with(123)
        bot.fetch_channel.assert_not_awaited()
        text = channel.send.await_args.args[0]
        assert "<@42>" in text and "<@43>" not in text
        mentions = channel.send.await_args.kwargs["allowed_mentions"]
        assert mentions.to_dict()["users"] == [42] and mentions.to_dict()["parse"] == []
        dm = MagicMock(spec=discord.DMChannel)
        bot.get_channel.return_value = dm
        assert not await bot.notify_plugin_approval("321", "dice", "1" * 12)
        dm.send.assert_not_awaited()

    asyncio.run(drive())