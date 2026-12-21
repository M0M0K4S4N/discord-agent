"""Reaction lifecycle on the user's message (discord.reactions).

👀 while the turn runs, ✅ when the reply lands (⚠️ on error) — driven here
through a bare AgentBot.on_message with fake discord objects, mirroring the
object.__new__(AgentBot) pattern from test_admin_commands.py.
"""

import asyncio
from types import SimpleNamespace

import discord

from bot.config import DiscordCfg
from bot.gateway import AgentBot, ReactionState
from bot.turns import SessionTurns


def _resp():
    return SimpleNamespace(status=400, reason="gone", headers={})


class _Typing:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


class Target:
    """Stand-in for the routed channel (records sends into shared events)."""

    def __init__(self, events):
        self.id = 555
        self.events = events

    def typing(self):
        return _Typing()

    async def send(self, content):
        self.events.append(("send", content))


def make_message(events):
    async def add(emoji):
        events.append(("add", emoji))

    async def remove(emoji, _user):
        events.append(("remove", emoji))

    return SimpleNamespace(
        author=SimpleNamespace(bot=False, id=7, display_name="momoka"),
        content="help me", reference=None, attachments=[], id=101,
        add_reaction=add, remove_reaction=remove)


def make_agent(reply="here you go", error=None):
    async def run(_key, _payload, is_admin=False, user_id=None, *, progress=None):
        if error is not None:
            raise error
        return reply

    return SimpleNamespace(run=run)


def make_gateway(cfg, agent, events):
    g = object.__new__(AgentBot)
    g.cfg = cfg
    g.agent = agent
    # Client.user reads self._connection.user — fake the whole chain
    g._connection = SimpleNamespace(user=SimpleNamespace(id=999))
    g._live_seen = set()
    g._turns = SessionTurns()
    g._user_allow = set()
    g._is_admin = lambda uid: True
    g.registry = SimpleNamespace(ctx=SimpleNamespace(plugins=None))
    g._clean = lambda text: text
    target = Target(events)

    async def route(_message):
        return target

    g._route = route  # instance attr shadows the real router
    return g


def run_turn(cfg, agent, events):
    g = make_gateway(cfg, agent, events)
    message = make_message(events)
    asyncio.run(g.on_message(message))
    return message


def only(events, kind):
    return [item for k, *item in events if k == kind]


def test_working_then_done_swaps_reactions():
    events = []
    run_turn(SimpleNamespace(discord=DiscordCfg()), make_agent(), events)
    assert only(events, "add") == [["👀"], ["✅"]]
    assert only(events, "remove") == [["👀"]]
    # done mark only after the reply is out
    kinds = [k for k, *_ in events]
    assert kinds.index("send") < kinds.index("remove")


def test_reactions_disabled_leaves_message_alone():
    events = []
    cfg = SimpleNamespace(discord=DiscordCfg(reactions=False))
    run_turn(cfg, make_agent(), events)
    assert only(events, "add") == []
    assert only(events, "remove") == []
    assert only(events, "send") == [["here you go"]]


def test_error_turn_marks_warning_instead_of_done():
    events = []
    agent = make_agent(error=RuntimeError("boom"))
    run_turn(SimpleNamespace(discord=DiscordCfg()), agent, events)
    adds = only(events, "add")
    assert adds == [["👀"], ["⚠️"]]
    assert any("agent error" in str(s) for s in only(events, "send"))


def test_working_reaction_failure_skips_all_reactions():
    events = []

    async def add(emoji):
        raise discord.HTTPException(_resp(), "cannot react")

    message = make_message(events)
    message.add_reaction = add
    g = make_gateway(SimpleNamespace(discord=DiscordCfg()), make_agent(), events)
    asyncio.run(g.on_message(message))
    assert only(events, "send") == [["here you go"]]  # reply unaffected
    assert only(events, "add") == [] and only(events, "remove") == []


def test_remove_failure_still_marks_done():
    events = []

    async def remove(_emoji, _user):
        raise discord.HTTPException(_resp(), "stuck")

    message = make_message(events)
    message.remove_reaction = remove
    g = make_gateway(SimpleNamespace(discord=DiscordCfg()), make_agent(), events)
    asyncio.run(g.on_message(message))
    assert only(events, "add") == [["👀"], ["✅"]]


def test_custom_emojis_from_config():
    events = []
    cfg = DiscordCfg(react_working="🤔", react_done="🎉", react_error="💥")
    run_turn(SimpleNamespace(discord=cfg), make_agent(), events)
    assert only(events, "add") == [["🤔"], ["🎉"]]
    assert only(events, "remove") == [["🤔"]]


def test_finish_without_start_is_noop():
    events = []
    state = ReactionState(make_message(events), DiscordCfg(), SimpleNamespace(id=1))
    asyncio.run(state.finish())
    assert events == []
