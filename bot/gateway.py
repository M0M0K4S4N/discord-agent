"""Discord gateway: DMs, mention-gated guild channels, auto-threads, slash commands."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import time
from pathlib import Path
from typing import Any, Literal

import discord
from discord import app_commands

from .agent import (
    ANSWER_RETRY_SECONDS, Agent, AnswerCheckpoint, AnswerUnavailable, IncompleteToolBatch,
)
from .catchup import LIVE_SEEN_LIMIT, CatchupRunner
from .config import Config, load_config
from .mcp_bridge import MCPManager
from .secrets import SecretStore
from .skills import SkillRegistry
from .tools import ToolRegistry, current_tool_session
from .turns import NO_ACTIVE_TURN, STOP_ACK, SessionTurns, is_stop_request
from .webui import WebUI

log = logging.getLogger("gateway")

MAX_MSG_LEN = 1900


def _split_message(text: str, limit: int = MAX_MSG_LEN) -> list[str]:
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts or [""]


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


class TransparentProgress:
    """Live tool-progress trail for one agent turn (discord.transparent).

    Posts a "working…" message and edits it in place as tool calls come in from
    the agent; when the body would exceed MAX_MSG_LEN it freezes the current
    message and continues on a fresh one. `finish` swaps the last message for
    the real answer (extra chunks go out as follow-up messages).
    """

    HEADER = "⏳ **working…**"
    LINE_CAP = 160  # max chars per trail line

    def __init__(self, channel, clock=time.monotonic) -> None:
        self.channel = channel
        self.clock = clock
        self.msg = None  # current progress message (discord.Message)
        self.lines: list[str] = []
        self._last_edit = 0.0
        self.dead = False  # a send/edit failed; stop touching Discord

    def _body(self) -> str:
        return self.HEADER + "\n" + "\n".join(self.lines)

    async def event(self, ev: dict) -> None:
        if self.dead:
            return
        line = ev["line"][: self.LINE_CAP]
        if ev["kind"] == "result" and self.lines:
            self.lines[-1] = line  # replace the pending call line in place
        else:
            if len(self._body()) + len(line) + 1 > MAX_MSG_LEN:
                await self._flush(force=True)  # freeze the full message…
                self.msg = None  # …and continue on a fresh one
                self.lines = []
            self.lines.append(line)
        await self._flush()

    async def _flush(self, force: bool = False) -> None:
        if self.dead or (self.msg is not None and not force
                         and self.clock() - self._last_edit < 1.0):
            return  # rate-limit guard: at most ~1 edit/second otherwise
        body = self._body()
        try:
            if self.msg is None:
                self.msg = await self.channel.send(body)
            else:
                await self.msg.edit(content=body)
            self._last_edit = self.clock()
        except discord.HTTPException as e:
            self.dead = True
            log.warning("progress trail failed (%s) — dropping it for this turn", e)
            raise  # the agent catches this and disables the callback

    async def cancel(self) -> None:
        if self.msg is not None and not self.dead:
            try:
                await self.msg.edit(content=STOP_ACK, view=None)
            except discord.HTTPException:
                pass

    async def finish(self, reply: str, *, view: discord.ui.View | None = None) -> None:
        """Swap the last progress message for the answer or failure notice."""
        first, *rest = _split_message(reply.strip() or "(empty reply)")
        kwargs = {"view": view} if view is not None else {}
        if self.dead or self.msg is None:
            await self.channel.send(first, **kwargs)
        else:
            try:
                await self.msg.edit(content=first, **kwargs)
            except discord.HTTPException as e:
                log.warning("progress finish: edit failed (%s); sending instead", e)
                await self.channel.send(first, **kwargs)
        for chunk in rest:
            await self.channel.send(chunk)


def _looks_like_image(att) -> bool:
    ctype = getattr(att, "content_type", "") or ""
    if ctype.startswith("image/"):
        return True
    return att.filename.lower().endswith(tuple(IMAGE_EXTS))


async def _referenced_context(message, target) -> str:
    """When the user replies to another message, expose it as context."""
    ref = message.reference
    if ref is None:
        return ""
    ref_msg = ref.cached_message
    if ref_msg is None and ref.message_id:
        try:
            ref_msg = await target.fetch_message(ref.message_id)
        except discord.HTTPException:
            return ""
    if ref_msg is None:
        return ""
    body = (getattr(ref_msg, "content", "") or "(no text)").strip().replace("\n", " ")[:200]
    if not body:
        return ""
    author = getattr(getattr(ref_msg, "author", None), "display_name", "unknown")
    return f"[replying to {author}: {body}]\n"


async def build_message_payload(text: str, attachments, max_image_mb: int,
                                max_images: int, save_dir=None):
    """Return OpenAI message content: a string, or multimodal parts with base64 images.

    Non-image (and oversized) attachments are saved under ``save_dir`` when
    given, and the note tells the model the path so it can read the file.
    """
    notes: list[str] = []
    images = []
    max_bytes = max_image_mb * 1024 * 1024
    for att in attachments:
        if _looks_like_image(att) and att.size <= max_bytes and len(images) < max_images:
            images.append(att)
        elif save_dir is not None:
            saved = await _save_attachment(att, save_dir)
            if saved:
                notes.append(
                    f"[attachment: {att.filename} saved to {saved} — "
                    "read it with the read_file tool if the user asks about it]")
            else:
                notes.append(f"[attachment: {att.filename} (could not be saved)]")
        else:
            notes.append(f"[attachment: {att.filename}]")
    full_text = text + ("\n" + "\n".join(notes) if notes else "")
    if not images:
        return full_text
    parts: list[dict] = [{"type": "text", "text": full_text or "(images attached)"}]
    for att in images:
        data = await att.read()
        b64 = base64.b64encode(data).decode("ascii")
        ctype = att.content_type or "image/png"
        parts.append({"type": "image_url", "image_url": {"url": f"data:{ctype};base64,{b64}"}})
    return parts


_MAX_SAVE_BYTES = 100 * 1024 * 1024  # hard cap for saved message attachments


async def _save_attachment(att, save_dir) -> str | None:
    """Persist a non-image attachment; return the path shown to the model."""
    try:
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", att.filename or "file").strip("._") or "file"
        if len(stem) > 80:
            stem = stem[-80:]  # keep the extension tail
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = Path(save_dir) / f"{stamp}_{stem}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if att.size > _MAX_SAVE_BYTES:
            return None
        data = await att.read()
        path.write_bytes(data)
        return str(path)
    except (OSError, discord.HTTPException):
        return None


async def _close_cancelled_prompt(view, note: str) -> None:
    view.stop()
    if view.message is not None:
        try:
            await view.message.edit(content=note + "\n" + STOP_ACK, view=None)
        except discord.HTTPException:
            pass


class SecretModal(discord.ui.Modal):
    """Popup the requesting user fills in; the value goes to the store only."""

    def __init__(self, view: "SecretAskView") -> None:
        super().__init__(title=view.prompt[:45] or "Secret input", timeout=300.0)
        self.ask_view = view
        self.value_input = discord.ui.TextInput(
            label="Value (sent to the bot only, never in chat)",
            style=discord.TextStyle.paragraph,
            max_length=2000,
            required=True)
        self.add_item(self.value_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.ask_view
        if (view.is_finished() or view.got.is_set()
                or (view.asker_id is not None and interaction.user.id != view.asker_id)
                or not view.store.put(view.name, self.value_input.value)):
            await interaction.response.send_message("prompt นี้ใช้ไม่ได้แล้ว", ephemeral=True)
            return
        view.got.set()
        await interaction.response.send_message(
            "✅ รับค่าแล้ว — ซ่อนจากบทสนทนา (ใช้ได้ครั้งเดียว อีกสักครู่บอทจะใช้ต่อ)",
            ephemeral=True)


class SecretAskView(discord.ui.View):
    """Button under the bot's question; opens the modal for the asker only."""

    def __init__(self, store: SecretStore, name: str, prompt: str,
                 asker_id: int | None, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.store = store
        self.name = name
        self.prompt = prompt
        self.asker_id = asker_id
        self.got = asyncio.Event()
        self.message: discord.Message | None = None  # set by ask_user_secret

    @discord.ui.button(label="🔐 กรอกค่า", style=discord.ButtonStyle.primary)
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.asker_id is not None and interaction.user.id != self.asker_id:
            await interaction.response.send_message(
                "prompt นี้เป็นของคนอื่น", ephemeral=True)
            return
        if self.got.is_set():
            await interaction.response.send_message(
                "ใส่ค่าไปแล้ว", ephemeral=True)
            return
        await interaction.response.send_modal(SecretModal(self))


class AskUserModal(discord.ui.Modal):
    """Popup for a free-form answer; the text goes back to the agent openly."""

    def __init__(self, view: "AskUserView") -> None:
        super().__init__(title=view.question[:45] or "Agent question", timeout=300.0)
        self.ask_view = view
        self.answer_input = discord.ui.TextInput(
            label="Your answer (sent to the bot to continue the task)",
            style=discord.TextStyle.paragraph,
            max_length=2000,
            required=True)
        self.add_item(self.answer_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.ask_view._check(interaction):
            return
        self.ask_view.answer = self.answer_input.value
        self.ask_view.got.set()
        await interaction.response.send_message(
            "✅ รับคำตอบแล้ว — บอทจะใช้ตอบต่อในงานที่กำลังทำ",
            ephemeral=True)


class AskUserView(discord.ui.View):
    """Buttons under the bot's question; choice mode or a modal opener."""

    CONFIRM = "✅ รับคำตอบแล้ว — บอทจะใช้ตอบต่อในงานที่กำลังทำ"

    def __init__(self, question: str, choices: list[str],
                 asker_id: int | None, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.question = question
        self.choices = choices
        self.asker_id = asker_id
        self.got = asyncio.Event()
        self.answer: str | None = None
        self.message: discord.Message | None = None  # set by ask_user_question
        if choices:
            for label in choices:
                self.add_item(self._choice_button(label[:80]))
        else:
            self.add_item(self._modal_button())

    def _choice_button(self, label: str) -> discord.ui.Button:
        async def cb(interaction: discord.Interaction) -> None:
            if not await self._check(interaction):
                return
            self.answer = label
            self.got.set()
            await interaction.response.send_message(self.CONFIRM, ephemeral=True)
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
        button.callback = cb
        return button

    def _modal_button(self) -> discord.ui.Button:
        async def cb(interaction: discord.Interaction) -> None:
            if not await self._check(interaction):
                return
            await interaction.response.send_modal(AskUserModal(self))
        button = discord.ui.Button(label="💬 ตอบ", style=discord.ButtonStyle.primary)
        button.callback = cb
        return button

    async def _check(self, interaction: discord.Interaction) -> bool:
        if self.asker_id is not None and interaction.user.id != self.asker_id:
            await interaction.response.send_message("คำถามนี้เป็นของคนอื่น", ephemeral=True)
            return False
        if self.is_finished() or self.got.is_set():
            await interaction.response.send_message("คำถามนี้ปิดแล้ว", ephemeral=True)
            return False
        return True


class ApproveView(discord.ui.View):
    """Approve/deny buttons for a gated tool call (tools.approve_tools)."""

    def __init__(self, tool_name: str, args_brief: str,
                 asker_id: int | None, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.tool_name = tool_name
        self.args_brief = args_brief
        self.asker_id = asker_id
        self.decided = asyncio.Event()
        self.approved: bool | None = None
        self.message: discord.Message | None = None  # set by request_approval
        for button in self._buttons():
            self.add_item(button)

    def _buttons(self) -> list[discord.ui.Button]:
        async def allow(interaction: discord.Interaction) -> None:
            if not await self._check(interaction):
                return
            self.approved = True
            self.decided.set()
            await interaction.response.send_message("✅ อนุญาตแล้ว — บอทกำลังรันต่อ", ephemeral=True)

        async def deny(interaction: discord.Interaction) -> None:
            if not await self._check(interaction):
                return
            self.approved = False
            self.decided.set()
            await interaction.response.send_message("❌ ปฏิเสธแล้ว — บอทจะไม่รัน", ephemeral=True)

        allow_btn = discord.ui.Button(label="✅ อนุญาต", style=discord.ButtonStyle.primary)
        allow_btn.callback = allow
        deny_btn = discord.ui.Button(label="❌ ปฏิเสธ", style=discord.ButtonStyle.danger)
        deny_btn.callback = deny
        return [allow_btn, deny_btn]

    async def _check(self, interaction: discord.Interaction) -> bool:
        if self.asker_id is not None and interaction.user.id != self.asker_id:
            await interaction.response.send_message("คำขอนี้เป็นของคนอื่น", ephemeral=True)
            return False
        if self.is_finished() or self.decided.is_set():
            await interaction.response.send_message("ตัดสินใจไปแล้ว", ephemeral=True)
            return False
        return True


class RetryAnswerView(discord.ui.View):
    """Retry generation in the original channel, not the original tool loop."""

    def __init__(self, bot: AgentBot, checkpoint: AnswerCheckpoint,
                 react: ReactionState | None) -> None:
        super().__init__(timeout=ANSWER_RETRY_SECONDS)
        self.bot = bot
        self.checkpoint = checkpoint
        self.react = react
        self.busy = False

    @discord.ui.button(label="Retry answer", style=discord.ButtonStyle.primary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        user = interaction.user.id
        guild = interaction.guild_id
        if (str(user) != self.checkpoint.user_id
                or str(interaction.channel_id) != self.checkpoint.session_key
                or (self.bot._user_allow and user not in self.bot._user_allow)
                or (guild is not None and self.bot._guild_allow and guild not in self.bot._guild_allow)):
            await interaction.response.send_message("Only the original requester can retry here.", ephemeral=True)
            return
        if self.busy:
            await interaction.response.send_message("Already retrying this answer.", ephemeral=True)
            return
        self.busy = True
        try:
            with self.bot._turns.track(self.checkpoint.session_key, user):
                try:
                    await self._retry(interaction, user)
                except asyncio.CancelledError:
                    self.stop()
                    if interaction.message is not None:
                        try:
                            await interaction.message.edit(content=STOP_ACK, view=None)
                        except discord.HTTPException:
                            pass
                    raise
        finally:
            self.busy = False

    async def _retry(self, interaction: discord.Interaction, user: int) -> None:
        await interaction.response.defer()
        try:
            reply = await self.bot.agent.retry_answer(
                self.checkpoint, session_key=str(interaction.channel_id), user_id=str(user))
        except Exception as exc:
            log.warning("answer retry failed (%s)", type(exc).__name__)
            await interaction.followup.send(
                "Could not generate an answer. No tools were rerun.", ephemeral=True)
            return
        if reply is None:
            self.stop()
            await interaction.edit_original_response(
                content="Retry expired or the conversation moved on. No tools were rerun.", view=None)
            return
        self.stop()
        first, *rest = _split_message(reply)
        await interaction.edit_original_response(content=first, view=None)
        for chunk in rest:
            await interaction.followup.send(chunk)
        if self.react is not None:
            await self.react.replace_error()


class ReactionState:
    """Reaction lifecycle on the user's message (discord.reactions).

    The working emoji goes on while the turn runs; when the reply has been
    sent it is swapped for the done emoji (or the error emoji if the turn
    failed). Purely cosmetic: every Discord failure is swallowed so the
    reply itself is never affected.
    """

    def __init__(self, message, cfg, user) -> None:
        self.message = message
        self.user = user
        self.emoji_working = cfg.react_working
        self.emoji_done = cfg.react_done
        self.emoji_error = cfg.react_error
        self.started = False

    async def start(self) -> None:
        try:
            await self.message.add_reaction(self.emoji_working)
            self.started = True
        except discord.HTTPException as e:
            log.warning("working reaction failed (%s); no reactions this turn", e)

    async def clear_working(self) -> None:
        if self.started:
            try:
                await self.message.remove_reaction(self.emoji_working, self.user)
            except discord.HTTPException:
                pass

    async def finish(self, failed: bool = False) -> None:
        if not self.started:
            return
        await self.clear_working()
        try:
            await self.message.add_reaction(
                self.emoji_error if failed else self.emoji_done)
        except discord.HTTPException as e:
            log.warning("done reaction failed (%s)", e)

    async def replace_error(self) -> None:
        if not self.started:
            return
        try:
            await self.message.remove_reaction(self.emoji_error, self.user)
        except discord.HTTPException:
            pass
        try:
            await self.message.add_reaction(self.emoji_done)
        except discord.HTTPException:
            pass


class AgentBot(discord.Client):
    def __init__(self, cfg: Config, cfg_path: str, agent: Agent, skills: SkillRegistry,
                 registry: ToolRegistry, mcp: MCPManager):
        intents = discord.Intents.default()
        intents.message_content = cfg.discord.message_content_intent
        super().__init__(intents=intents)
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.agent = agent
        self.skills = skills
        self.registry = registry
        self.mcp = mcp
        self.tree = app_commands.CommandTree(self)
        self.webui: WebUI | None = None
        self.dashboard: Any | None = None  # set by main.py when dashboard.enabled
        self._turns = SessionTurns()
        self.catchup = CatchupRunner(self, self._turns)
        self._live_seen: set[int] = set()  # message ids answered by the live pipeline
        self._admin_ids = {int(u) for u in cfg.discord.admin_users}
        self._admin_commands = {str(c).lower() for c in cfg.discord.admin_commands}
        self._user_allow = {int(u) for u in cfg.discord.allow_users}
        self._guild_allow = {int(g) for g in cfg.discord.allow_guilds}

    async def setup_hook(self) -> None:
        await self.mcp.start_all()
        self.registry.rebuild()
        plug = self.registry.ctx.plugins
        if plug is not None:
            log.info("plugins: %s", plug.load_all())
        if self.cfg.webui.enabled:
            self.webui = WebUI(self)
            await self.webui.start()
        self._register_commands()
        if self._guild_allow:
            for gid in self._guild_allow:  # guild-scoped sync appears instantly
                guild = discord.Object(id=gid)
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        log.info("slash commands synced")

    async def on_ready(self) -> None:
        log.info("connected as %s", self.user)
        self.catchup.start()  # once per process; run() checks the config
        rem = self.registry.ctx.reminders
        if rem is not None:
            rem.start()  # fires anything that came due while offline (late prefix)
        plug = self.registry.ctx.plugins
        if plug is not None:
            plug.start_all_tasks()  # plugin background loops may run now
        if self.dashboard is not None:
            await self.dashboard.start()  # live widgets start moving once we're up

    async def close(self) -> None:
        if self.dashboard is not None:
            self.dashboard.stop()
        rem = self.registry.ctx.reminders
        if rem is not None:
            rem.stop()
        plug = self.registry.ctx.plugins
        if plug is not None:
            await plug.stop_all_tasks()
        if self.webui is not None:
            await self.webui.stop()
        await self.mcp.close()
        await super().close()

    async def send_to_channel(self, channel_id: str, text: str) -> bool:
        """Delivery target for the reminder scheduler; tolerant to dead channels."""
        try:
            ch = self.get_channel(int(channel_id))
            if ch is None:
                ch = await self.fetch_channel(int(channel_id))
        except (ValueError, discord.HTTPException):
            return False
        if not isinstance(ch, discord.abc.Messageable):
            return False
        try:
            for chunk in _split_message(text):
                await ch.send(chunk)
            return True
        except discord.HTTPException:
            return False

    async def notify_change(self, kind: Literal["memory", "config"],
                            channel_id: str | None = None) -> None:
        """Post a content-free receipt after a save, not a config reload."""
        message = ("🧠 **Memory updated**" if kind == "memory" else
                   "⚙️ **Config saved** — reload or restart to apply changes.")
        target = channel_id if channel_id is not None else self.cfg.discord.change_notice_channel_id
        if not target:
            return
        try:
            async with asyncio.timeout(3):
                if await self.send_to_channel(target, message):
                    return
        except Exception:
            pass  # delivery is best-effort and must not turn a successful save into an error
        log.warning("Could not deliver %s change notice", kind)

    async def notify_memory(self, channel_id: str) -> None:
        await self.notify_change("memory", channel_id)

    async def notify_plugin_approval(self, channel_id: str, name: str, revision: str) -> bool:
        """Tag configured bot admins who can see the originating guild channel."""
        if not self._admin_ids:
            return False
        channel = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
        if not isinstance(channel, discord.abc.GuildChannel | discord.Thread):
            return False  # never forward a DM request to another channel
        if not isinstance(channel, discord.abc.Messageable):
            return False
        if self._guild_allow and channel.guild.id not in self._guild_allow:
            return False
        users = []
        for uid in sorted(self._admin_ids):
            member = channel.guild.get_member(uid)
            if member is None:
                try:
                    member = await channel.guild.fetch_member(uid)
                except discord.HTTPException:
                    continue
            permissions = channel.permissions_for(member)
            if not permissions.view_channel:
                continue
            if (isinstance(channel, discord.Thread) and channel.is_private()
                    and not permissions.manage_threads):
                try:
                    await channel.fetch_member(uid)
                except discord.HTTPException:
                    continue
            users.append(discord.Object(id=uid))
            if len(users) == 20:
                break
        if not users:
            return False
        mentions = " ".join(f"<@{user.id}>" for user in users)
        await channel.send(
            f"{mentions} Plugin `{name}` revision `{revision}` is pending approval.\n"
            f"`/plugins action:inspect name:{name} revision:{revision}`",
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                     users=users, replied_user=False),
        )
        return True

    async def ask_user_secret(self, channel_id: str, name: str, prompt: str,
                              asker_id: str | None) -> tuple[bool, str]:
        """Private prompt for the ask_secret tool: button + modal in the channel.

        Resolves to (ok, detail) for the tool; the value itself never passes
        through this method — the modal writes it straight into the store.
        """
        session = current_tool_session()
        store = session.secrets if session is not None else None
        if store is None:
            return False, "secret store unavailable (restart after enabling ask_secret)"
        try:
            ch = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
        except (ValueError, RuntimeError, discord.HTTPException):
            return False, "channel not found"
        if not isinstance(ch, discord.abc.Messageable):
            return False, "channel cannot receive messages"
        timeout = float(self.cfg.tools.ask_secret_timeout)
        view = SecretAskView(store, name, str(prompt), int(asker_id) if asker_id else None, timeout)
        note = (f"🔐 **{str(prompt)[:300]}**\n"
                "กดปุ่มเพื่อกรอกค่า — ค่าถูกส่งให้บอทเท่านั้น ไม่ปรากฏในแชท "
                "และโมเดลจะไม่เห็นค่า (ใช้ได้ครั้งเดียว)")
        try:
            view.message = await ch.send(note, view=view)
        except discord.HTTPException as e:
            return False, f"could not post the prompt ({e})"
        try:
            await asyncio.wait_for(view.got.wait(), timeout=timeout)
        except asyncio.CancelledError:
            await _close_cancelled_prompt(view, note)
            raise
        except asyncio.TimeoutError:
            view.stop()
            try:
                await view.message.edit(content=note + "\n⏱ หมดเวลา — ไม่ได้รับค่า",
                                        view=None)
            except discord.HTTPException:
                pass
            return False, f"no value provided within {int(timeout)}s"
        finally:
            view.stop()
        try:
            await view.message.edit(content=note + "\n✅ ได้รับค่าแล้ว (ซ่อนอยู่)", view=None)
        except discord.HTTPException:
            pass
        return True, "received"

    async def ask_user_question(self, channel_id: str, question: str,
                                choices: list[str],
                                asker_id: str | None) -> tuple[bool, str]:
        """Open prompt for the ask_user tool: buttons (or modal) in the channel.

        Unlike ask_user_secret the answer is PUBLIC to the agent — it returns
        as (True, <the answer text>) and lands in the tool result.
        """
        try:
            ch = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
        except (ValueError, RuntimeError, discord.HTTPException):
            return False, "channel not found"
        if not isinstance(ch, discord.abc.Messageable):
            return False, "channel cannot receive messages"
        timeout = float(self.cfg.tools.ask_user_timeout)
        view = AskUserView(str(question), list(choices or []),
                           int(asker_id) if asker_id else None, timeout)
        how = ("กดปุ่มตัวเลือกเพื่อตอบ" if choices
               else "กดปุ่มเพื่อพิมพ์คำตอบ — คำตอบจะถูกส่งให้บอทใช้ทำงานต่อ")
        note = f"💬 **{str(question)[:300]}**\n{how}"
        try:
            view.message = await ch.send(note, view=view)
        except discord.HTTPException as e:
            return False, f"could not post the question ({e})"
        try:
            await asyncio.wait_for(view.got.wait(), timeout=timeout)
        except asyncio.CancelledError:
            await _close_cancelled_prompt(view, note)
            raise
        except asyncio.TimeoutError:
            try:
                await view.message.edit(content=note + "\n⏱ หมดเวลา — ไม่ได้รับคำตอบ",
                                        view=None)
            except discord.HTTPException:
                pass
            return False, f"no answer provided within {int(timeout)}s"
        try:
            await view.message.edit(content=note + "\n✅ ได้รับคำตอบแล้ว", view=None)
        except discord.HTTPException:
            pass
        return True, view.answer or ""

    async def request_approval(self, channel_id: str, tool_name: str,
                               args_brief: str,
                               asker_id: str | None) -> bool:
        """Per-call approval for gated tools (tools.approve_tools).

        Posts the call summary with approve/deny buttons; the tool runs only
        when the asker presses approve before tools.approve_timeout.
        """
        try:
            ch = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
        except (ValueError, RuntimeError, discord.HTTPException):
            return False
        if not isinstance(ch, discord.abc.Messageable):
            return False
        timeout = float(self.cfg.tools.approve_timeout)
        view = ApproveView(str(tool_name), str(args_brief),
                           int(asker_id) if asker_id else None, timeout)
        note = (f"🛡 **ต้องการอนุมัติก่อนรัน** — `{tool_name}`\n"
                f"args: `{args_brief[:300]}`")
        try:
            view.message = await ch.send(note, view=view)
        except discord.HTTPException as e:
            log.warning("approval prompt failed (%s) — denying %s", e, tool_name)
            return False
        try:
            await asyncio.wait_for(view.decided.wait(), timeout=timeout)
        except asyncio.CancelledError:
            await _close_cancelled_prompt(view, note)
            raise
        except asyncio.TimeoutError:
            try:
                await view.message.edit(content=note + "\n⏱ หมดเวลา — ไม่ได้รับอนุมัติ",
                                        view=None)
            except discord.HTTPException:
                pass
            return False
        try:
            await view.message.edit(
                content=note + ("\n✅ ได้รับอนุมัติ" if view.approved
                                else "\n❌ ถูกปฏิเสธ"),
                view=None)
        except discord.HTTPException:
            pass
        return bool(view.approved)

    async def send_file_to_channel(self, channel_id: str, path: Path,
                                   caption: str = "") -> tuple[bool, str]:
        """Attachment delivery for the send_file tool; tolerant like send_to_channel."""
        try:
            ch = self.get_channel(int(channel_id))
            if ch is None:
                ch = await self.fetch_channel(int(channel_id))
        except (ValueError, RuntimeError, discord.HTTPException):
            return False, "channel not found"
        if not isinstance(ch, discord.abc.Messageable):
            return False, "channel cannot receive attachments"
        try:
            await ch.send(content=(caption or None), file=discord.File(str(path)))
        except discord.HTTPException as e:
            return False, f"discord error: {e}"
        return True, ""

    def _is_admin(self, user_id: int) -> bool:
        return user_id in self._admin_ids

    def _is_gated(self, command: str) -> bool:
        """True when `command` is listed in discord.admin_commands."""
        return command in self._admin_commands

    def _describe(self, base: str, command: str) -> str:
        """Slash command description, marked when the command needs admin."""
        return f"{base} (admin)" if self._is_gated(command) else base

    async def _gate(self, command: str, interaction: discord.Interaction) -> bool:
        """Answer False (after replying) when the caller may not run `command`."""
        if not self._is_gated(command) or self._is_admin(interaction.user.id):
            return True
        await interaction.response.send_message(
            f"`/{command}` is admin only — add your user id to `discord.admin_users` "
            "or drop the command from `discord.admin_commands` in config.yaml",
            ephemeral=True)
        return False

    def _register_commands(self) -> None:
        @self.tree.command(name="skills",
                           description=self._describe("List installed skills", "skills"))
        async def skills_cmd(interaction: discord.Interaction):
            if not await self._gate("skills", interaction):
                return
            await interaction.response.send_message(
                self.skills.catalog()[:1800] or "_no skills installed_", ephemeral=True)

        @self.tree.command(name="tools",
                           description=self._describe("List available tools", "tools"))
        async def tools_cmd(interaction: discord.Interaction):
            if not await self._gate("tools", interaction):
                return
            lines = [f"- `{t.name}`{' 🔒' if t.admin_only else ''} — {t.description}"
                     for t in self.registry.tools]
            await interaction.response.send_message(
                ("\n".join(lines) or "_no tools_")[:1800], ephemeral=True)

        @self.tree.command(name="reset",
                           description=self._describe("Clear this channel's conversation memory",
                                                     "reset"))
        async def reset_cmd(interaction: discord.Interaction):
            if not await self._gate("reset", interaction):
                return
            await interaction.response.defer(ephemeral=True)
            await self.agent.reset(str(interaction.channel_id))
            await interaction.followup.send("session cleared ✅", ephemeral=True)

        @self.tree.command(name="stats",
                           description=self._describe("Usage stats since startup", "stats"))
        async def stats_cmd(interaction: discord.Interaction):
            if not await self._gate("stats", interaction):
                return
            s = self.agent.stats
            text = (s.render(self.cfg.llm.model, current=str(interaction.channel_id))
                    if s is not None else "_stats disabled_")
            await interaction.response.send_message(text, ephemeral=True)

        @self.tree.command(name="search",
                           description=self._describe("Search past conversation history",
                                                     "search"))
        @app_commands.describe(query="Text to search for across all channels")
        async def search_cmd(interaction: discord.Interaction, query: str):
            if not await self._gate("search", interaction):
                return
            hist = self.agent.history
            if hist is None:
                await interaction.response.send_message("_history disabled_", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            results = hist.search(query, limit=8)
            if not results:
                await interaction.followup.send("no matches", ephemeral=True)
                return
            lines = []
            for r in results:
                when = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
                lines.append(f"`#{r['session_key']}` {when} **{r['role']}**: {r['snippet'][:200]}")
            await interaction.followup.send("\n".join(lines)[:1800], ephemeral=True)

        @self.tree.command(name="compact",
                           description=self._describe(
                               "Compress this channel's history into a summary", "compact"))
        async def compact_cmd(interaction: discord.Interaction):
            if not await self._gate("compact", interaction):
                return
            if self.agent.compression is None:
                await interaction.response.send_message("_compression disabled_", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            text = await self.agent.compact_now(str(interaction.channel_id))
            await interaction.followup.send(text, ephemeral=True)

        @self.tree.command(name="plugins",
                           description=self._describe("Manage plugins", "plugins"))
        @app_commands.describe(action="list | inspect | reload | approve",
                               name="plugin name", revision="exact revision ID",
                               path="source file to inspect (omit to list files)")
        async def plugins_cmd(interaction: discord.Interaction, action: str = "list",
                              name: str = "", revision: str = "", path: str = "."):
            if not await self._gate("plugins", interaction):
                return
            if action in {"approve", "inspect"} and not self._is_admin(interaction.user.id):
                await interaction.response.send_message(
                    "Plugin inspection and approval are admin only.", ephemeral=True)
                return
            plug = self.registry.ctx.plugins
            if plug is None:
                await interaction.response.send_message("_plugins disabled_",
                                                        ephemeral=True)
                return
            if action not in {"list", "reload", "approve", "inspect"}:
                await interaction.response.send_message(
                    "Unknown action. Use list, inspect, reload, or approve.", ephemeral=True)
                return
            # Acknowledge before plugin loading or filesystem work.
            try:
                await interaction.response.defer(ephemeral=True)
            except discord.NotFound as exc:
                if exc.code != 10062:
                    raise
                log.warning("/plugins interaction expired before acknowledgement; action skipped")
                return
            if action == "list":
                out = plug.list()
            elif action == "reload":
                out = plug.reload(name) if name else plug.reload_all()
            elif action == "approve":
                out = plug.approve(name, revision)
            else:
                out = plug.read(name, path, revision, draft=True, limit=None)
                if out and not out.startswith("ERROR:"):
                    await interaction.followup.send(
                        "Plugin revision source (or file list):",
                        file=discord.File(io.BytesIO(out.encode("utf-8")), "plugin-review.txt"),
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
            await interaction.followup.send(out[:1800] or "(empty)", ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())

        @self.tree.command(name="reload",
                           description=self._describe(
                               "Reload config, skills and MCP servers", "reload"))
        async def reload_cmd(interaction: discord.Interaction):
            if not await self._gate("reload", interaction):
                return
            await interaction.response.defer(ephemeral=True)
            try:
                summary = await self._reload()
            except Exception as e:
                summary = f"⚠️ reload failed: `{e}`"
            await interaction.followup.send(summary, ephemeral=True)

    async def _reload(self) -> str:
        cfg = load_config(self.cfg_path)
        self.cfg = cfg  # swap in the new config everywhere it is read live
        self.agent.cfg = cfg.agent  # turn capacity remains fixed until restart
        self._admin_ids = {int(u) for u in cfg.discord.admin_users}
        self._admin_commands = {str(c).lower() for c in cfg.discord.admin_commands}
        self._user_allow = {int(u) for u in cfg.discord.allow_users}
        self._guild_allow = {int(g) for g in cfg.discord.allow_guilds}
        self.skills.dirs = cfg.skills_dirs
        if self.dashboard is not None:  # widget caps / refresh interval ride the cfg swap
            self.dashboard.cfg = cfg.dashboard
            self.dashboard.store.max_widgets = cfg.dashboard.max_widgets
            self.dashboard.store.notify_keep = cfg.dashboard.notify_keep
            self.dashboard.stop()  # restart so a changed live_refresh_s takes effect
            await self.dashboard.start()
        n_skills = self.skills.reload()
        ident = self.agent.identity
        if ident is not None:
            ident.system_path = cfg.identity.system_path
            ident.soul_path = cfg.identity.soul_path
            ident.reload()
        mcp_status = await self.mcp.reload(cfg.mcp_servers)
        self.registry.rebuild()
        plug = self.registry.ctx.plugins
        if plug is not None:
            plug.cfg = cfg.plugins
            plug_summary = plug.reload_all()
        else:
            plug_summary = "off"
        kb = self.registry.ctx.knowledge
        if kb is not None:
            kb.import_dirs = [cfg.config_root / str(d) for d in cfg.knowledge.import_dirs]
            added, updated, _ = kb.import_dirs_now()
            kb_summary = f"{kb.count()} docs (+{added} new, ~{updated} updated)"
        else:
            kb_summary = "off"
        mcp_summary = ", ".join(f"{k}: {v}" for k, v in mcp_status.items()) or "none"
        ident_summary = f"identity: {ident.label}" if ident is not None else "identity: off"
        return (f"reloaded ✅ — {n_skills} skills, {len(self.registry.tools)} tools "
                f"| MCP: {mcp_summary} | plugins: {plug_summary} "
                f"| knowledge: {kb_summary} | {ident_summary}")

    async def run_scheduled(self, channel_id: str, prompt: str) -> bool:
        """Scheduled agent task: run one agent turn in the channel and post the answer.

        Wired to Reminders.agent by main.py, so a schedule with action='agent' can
        wake the model on a timer (a reminder with action='say' just posts text).
        """
        key = str(channel_id)
        with self._turns.track(key):
            try:
                ch = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
            except Exception as e:
                log.warning("scheduled task: channel %s unavailable (%s)", channel_id, e)
                return False
            editor = TransparentProgress(ch) if self.cfg.discord.transparent and hasattr(ch, "send") else None
            try:
                return await self._answer_scheduled(ch, key, prompt, editor)
            except asyncio.CancelledError:
                if editor is not None:
                    await editor.cancel()
                raise
        return False

    async def _answer_scheduled(self, ch, channel_id: str, prompt: str,
                                editor: TransparentProgress | None) -> bool:
        try:
            reply = await self.agent.run(
                str(channel_id), f"[scheduled task] {prompt}", is_admin=True,
                progress=editor.event if editor is not None else None)
        except Exception as e:
            log.exception("scheduled task failed")
            reply = f"⚠️ scheduled task error: `{e}`"
        send = getattr(ch, "send", None)  # text/thread/DM channels only
        if send is None:
            log.warning("scheduled task: channel %s cannot receive messages", channel_id)
            return False
        if editor is not None:
            try:
                await editor.finish((reply or "").strip() or "(empty reply)")
            except Exception as e:
                log.warning("scheduled task: progress finish failed (%s)", e)
                return False
            return True
        ok = True
        for chunk in _split_message((reply or "").strip() or "(empty reply)"):
            try:
                await send(chunk)
            except Exception as e:
                log.warning("scheduled task: send failed (%s)", e)
                ok = False
        return ok

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.user is None:
            return
        self._live_seen.add(message.id)
        if len(self._live_seen) > LIVE_SEEN_LIMIT:
            self._live_seen.clear()  # session-lifetime guard, restarts reset it
        if self._user_allow and message.author.id not in self._user_allow:
            return
        if not message.attachments and is_stop_request(message.content, self.user.id):
            await self._stop_message(message)
            return
        target = await self._route(message)
        if target is None:
            return
        with self._turns.track(str(target.id), message.author.id):
            await self._answer_message(message, target, self._clean(message.content))

    async def _stop_message(self, message: discord.Message) -> None:
        channel = message.channel
        guild = message.guild
        if guild is not None and self._guild_allow and guild.id not in self._guild_allow:
            return
        if self._turns.stop(str(channel.id), message.author.id,
                            is_admin=self._is_admin(message.author.id)):
            await channel.send(STOP_ACK)
        elif (isinstance(channel, discord.DMChannel) or self.user in message.mentions
              or (isinstance(channel, discord.Thread) and channel.owner_id == self.user.id)
              or (guild is not None and not self.cfg.discord.require_mention)):
            await channel.send(NO_ACTIVE_TURN)

    async def _answer_message(self, message, target, text: str) -> None:
        text = await _referenced_context(message, target) + text
        has_attachments = bool(message.attachments)
        if not text.strip() and not has_attachments:
            return
        is_admin = self._is_admin(message.author.id)
        plug = self.registry.ctx.plugins
        if plug is not None:
            plug.emit_message(message.author.display_name, text)
        react = None
        if self.cfg.discord.reactions:
            react = ReactionState(message, self.cfg.discord, self.user)
        editor = TransparentProgress(target) if self.cfg.discord.transparent else None
        try:
            if react is not None:
                await react.start()
            await self._answer_live(message, target, text, is_admin, react, editor)
        except asyncio.CancelledError:
            if editor is not None:
                await editor.cancel()
            if react is not None:
                await react.clear_working()
            raise

    async def _answer_live(self, message, target, text, is_admin, react, editor) -> None:
        failed = False
        retry_view = None
        async with target.typing():
            try:
                payload = await build_message_payload(
                    text, message.attachments,
                    self.cfg.discord.max_image_mb, self.cfg.discord.max_images,
                    save_dir=(ws / "uploads") if (ws := getattr(self.cfg, "workspace", None)) else None)
                reply = await self.agent.run(str(target.id), payload, is_admin=is_admin,
                                             user_id=str(message.author.id),
                                             progress=editor.event if editor is not None else None)
            except AnswerUnavailable as exc:
                log.warning("model failed after tool results (%s)", type(exc.__cause__).__name__)
                retry_view = RetryAnswerView(self, exc.checkpoint, react)
                reply = (f"⚠️ Model could not answer after receiving {exc.checkpoint.completed} "
                         "tool result(s). Retry answer uses those results without running tools again.")
                failed = True
            except IncompleteToolBatch as exc:
                log.warning("tool batch interrupted (%s)", type(exc.__cause__).__name__)
                tool = exc.tool_name if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", exc.tool_name) else "tool"
                reply = (f"⚠️ Tool batch interrupted: {exc.completed} result(s) received; "
                         f"`{tool}` outcome is unknown; {exc.pending} later call(s) not run. "
                         "Check what happened before sending the request again.")
                failed = True
            except Exception as exc:
                log.warning("agent run failed (%s)", type(exc).__name__)
                reply = "⚠️ agent error: the request could not be completed."
                failed = True
        if retry_view is not None:
            if react is not None:
                await react.finish(failed=True)
            if editor is not None:
                await editor.finish(reply, view=retry_view)
            else:
                await target.send(reply, view=retry_view)
            return
        if editor is not None:
            await editor.finish(reply.strip() or "(empty reply)")
        else:
            for chunk in _split_message(reply.strip() or "(empty reply)"):
                await target.send(chunk)
        if react is not None:
            await react.finish(failed)

    async def _route(self, message: discord.Message) -> discord.abc.Messageable | None:
        ch = message.channel
        if isinstance(ch, discord.DMChannel):
            return ch
        guild = message.guild
        if guild is None or (self._guild_allow and guild.id not in self._guild_allow):
            return None
        if isinstance(ch, discord.Thread) and ch.owner_id == self.user.id:
            return ch  # our own threads: always respond
        if self.user in message.mentions:
            if self.cfg.discord.auto_thread and isinstance(ch, discord.TextChannel):
                try:
                    snippet = self._clean(message.content).strip().replace("\n", " ")
                    return await message.create_thread(name=snippet[:80] or "conversation",
                                                       auto_archive_duration=1440)
                except discord.HTTPException:
                    log.warning("could not create thread; replying in channel")
            return ch
        if not self.cfg.discord.require_mention:
            return ch
        return None

    def _clean(self, content: str) -> str:
        if self.user is None:
            return content
        for token in (f"<@{self.user.id}>", f"<@!{self.user.id}>"):
            content = content.replace(token, "")
        return content.strip()
