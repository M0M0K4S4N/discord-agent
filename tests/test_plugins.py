"""Plugin manager: create/load/reload/delete round-trips and failure isolation."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import (AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg,
                        MemoryCfg, PluginsCfg, SessionsCfg, StatsCfg, ToolsCfg,
                        WebUICfg)
from bot.mcp_bridge import MCPManager
from bot.plugins import PluginManager
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry

HELLO_MAIN = '''\
"""Tiny example plugin used by the tests."""
from bot.plugin_api import Plugin as BasePlugin, PluginTool


class Plugin(BasePlugin):
    def tools(self):
        return [PluginTool(
            name="roll_dice",
            description="Roll NdM dice.",
            parameters={"type": "object",
                        "properties": {"dice": {"type": "string"}},
                        "additionalProperties": False},
            handler=self._roll)]

    async def _roll(self, args, session):
        return f"rolled: {args.get('dice') or '1d6'}"
'''

TICKER_MAIN = '''\
"""Plugin with setup/teardown flags, a background task and an on_message hook."""
import asyncio

from bot.plugin_api import Plugin as BasePlugin


class Plugin(BasePlugin):
    def setup(self):
        (self.ctx.dir / "setup.flag").write_text("1")

    def teardown(self):
        (self.ctx.dir / "teardown.flag").write_text("1")

    def tasks(self):
        return [self._tick]

    async def _tick(self):
        n = 0
        while True:
            (self.ctx.dir / "tick.flag").write_text(str(n))
            n += 1
            await asyncio.sleep(0.01)

    def on_message(self, author, text):
        with (self.ctx.dir / "seen.txt").open("a") as f:
            f.write(f"{author}: {text}\\n")
'''

BAD_MAIN = "def broken(:\n    pass\n"


def make(tmp_path, **plug_kwargs):
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(), agent=AgentCfg(),
        tools=ToolsCfg(), identity=IdentityCfg(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md"),
        memory=MemoryCfg(), sessions=SessionsCfg(), state_dir=tmp_path / "state",
        stats=StatsCfg(), stats_db=tmp_path / "state/stats.db", webui=WebUICfg(),
        skills_dirs=[], mcp_servers={}, workspace=tmp_path / "ws",
        plugins=PluginsCfg(**plug_kwargs),
    )
    reg = ToolRegistry(ToolContext(cfg=cfg, workspace=cfg.workspace,
                                   skills=SkillRegistry([]), mcp=MCPManager({}, 30)))
    root = tmp_path / "plugins"
    root.mkdir()
    mgr = PluginManager(root, cfg.plugins, reg)
    reg.ctx.plugins = mgr
    return mgr, reg


def submit(mgr, name, files):
    result = mgr.create(name, files)
    assert "PENDING APPROVAL" in result, result
    return result.split()[3]


def activate(mgr, name, files):
    revision = submit(mgr, name, files)
    return mgr.approve(name, revision)


def tool_names(reg):
    return [t.name for t in reg.tools]


def write_plugin(root, name, main=HELLO_MAIN, manifest="api_version: 1\nentry: main.py\n"):
    d = root / name
    d.mkdir(parents=True)
    (d / "main.py").write_text(main, encoding="utf-8")
    (d / "plugin.yaml").write_text(manifest, encoding="utf-8")
    return d


def test_loads_plugin_and_registers_tool(tmp_path):
    mgr, reg = make(tmp_path)
    write_plugin(mgr.root, "hello")
    assert "1 loaded, 0 failed" in mgr.load_all()
    assert "roll_dice" in tool_names(reg)
    out = asyncio.run(reg.dispatch("roll_dice", {"dice": "2d6"}, is_admin=True))
    assert out == "rolled: 2d6"


def test_tool_name_collision_refused(tmp_path):
    mgr, reg = make(tmp_path)
    write_plugin(mgr.root, "hello")
    assert mgr.load("hello").startswith("loaded")
    write_plugin(mgr.root, "clone")
    msg = mgr.load("clone")
    assert "ERROR" in msg and "already exists" in msg
    assert "clone" not in mgr.loaded


def test_syntax_error_is_reported_not_fatal(tmp_path):
    mgr, reg = make(tmp_path)
    write_plugin(mgr.root, "broken", main=BAD_MAIN)
    assert "1 failed" in mgr.load_all()
    assert "SyntaxError" in mgr.errors["broken"]
    assert tool_names(reg) == []


def test_api_version_mismatch_refused(tmp_path):
    mgr, _ = make(tmp_path)
    write_plugin(mgr.root, "future", manifest="api_version: 99\nentry: main.py\n")
    assert "api_version" in mgr.load("future")
    assert "future" not in mgr.loaded


def test_create_and_delete_roundtrip(tmp_path):
    mgr, reg = make(tmp_path)
    assert activate(mgr, "dice", {"main.py": HELLO_MAIN}).startswith("loaded plugin 'dice'")
    assert "roll_dice" in tool_names(reg)
    assert "api_version: 1" in mgr.read("dice", "plugin.yaml")
    assert mgr.delete("dice") == "deleted plugin 'dice'"
    assert not (mgr.root / "dice").exists()
    assert "roll_dice" not in tool_names(reg)


def test_edit_keeps_active_version_across_reload_and_restart(tmp_path):
    mgr, reg = make(tmp_path)
    first = submit(mgr, "dice", {"main.py": HELLO_MAIN, "notes.md": "Preserve me"})
    assert mgr.approve("dice", first).startswith("loaded")
    draft = submit(mgr, "dice", {"main.py": HELLO_MAIN.replace("rolled:", "rolled2:")})
    assert first != draft
    assert "Preserve me" in mgr.read("dice", "notes.md", draft)
    assert first in mgr.list() and draft in mgr.list()
    assert mgr.reload("dice").startswith("loaded")
    assert asyncio.run(reg.dispatch("roll_dice", {}, is_admin=False)) == "rolled: 1d6"

    fresh = PluginManager(mgr.root, mgr.cfg, reg)
    mgr.unload("dice")
    assert fresh.load_all().startswith("1 loaded")
    assert asyncio.run(reg.dispatch("roll_dice", {}, is_admin=False)) == "rolled: 1d6"
    assert fresh.approve("dice", draft).startswith("loaded")
    fresh.unload("dice")
    assert PluginManager(mgr.root, mgr.cfg, reg).load_all().startswith("1 loaded")
    assert asyncio.run(reg.dispatch("roll_dice", {}, is_admin=False)) == "rolled2: 1d6"



def test_edit_of_installed_plugin_preserves_its_code_until_approval(tmp_path):
    mgr, reg = make(tmp_path)
    installed = write_plugin(mgr.root, "hello")
    assert mgr.load("hello").startswith("loaded")
    draft = submit(mgr, "hello", {"main.py": HELLO_MAIN.replace("rolled:", "new:")})
    assert (installed / "main.py").read_text() == HELLO_MAIN
    mgr.unload("hello")
    fresh = PluginManager(mgr.root, mgr.cfg, reg)
    assert fresh.load_all().startswith("1 loaded")
    assert asyncio.run(reg.dispatch("roll_dice", {}, is_admin=False)) == "rolled: 1d6"
    assert fresh.approve("hello", draft).startswith("loaded")
    assert (installed / "main.py").read_text() == HELLO_MAIN
    assert asyncio.run(reg.dispatch("roll_dice", {}, is_admin=False)) == "new: 1d6"


def test_create_validations(tmp_path):
    mgr, _ = make(tmp_path)
    assert "invalid plugin name" in mgr.create("Bad!", {"main.py": HELLO_MAIN})
    assert "invalid file path" in mgr.create("evil", {"../x.py": "1"})
    assert "unsupported type" in mgr.create("evil", {"x.sh": "1"})
    assert "SyntaxError" in mgr.create("broken", {"main.py": BAD_MAIN})


def test_create_size_and_count_caps(tmp_path):
    mgr, _ = make(tmp_path, max_files=1, max_file_bytes=50)
    assert "too many files" in mgr.create("big", {"a.py": "1", "b.py": "2"})
    assert "max_file_bytes" in mgr.create("big", {"a.py": "x" * 100})


def test_pending_new_plugin_never_imported_before_approval(tmp_path):
    mgr, reg = make(tmp_path)
    sentinel = tmp_path / "imported"
    main = f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n" + HELLO_MAIN
    rev = submit(mgr, "dice", {"main.py": main})
    assert "roll_dice" not in tool_names(reg)
    assert not (mgr.root / "dice").exists()
    assert mgr.reload("dice").startswith("SKIP")
    assert mgr.reload_all().startswith("0 loaded")
    # A runtime-data directory cannot become the approved source of a draft.
    write_plugin(mgr.root, "dice", main)
    fresh = PluginManager(mgr.root, mgr.cfg, reg)
    assert fresh.load_all().startswith("0 loaded")
    assert rev in fresh.list()
    assert not sentinel.exists()
    assert fresh.approve("dice", rev).startswith("loaded plugin 'dice'")
    assert sentinel.exists()
    assert "roll_dice" in tool_names(reg)


def test_stale_approval_cannot_activate_a_different_revision(tmp_path):
    mgr, reg = make(tmp_path)
    first = submit(mgr, "dice", {"main.py": HELLO_MAIN})
    second = submit(mgr, "dice", {"details.txt": "updated"})
    assert first != second
    assert not mgr.read("dice", "details.txt", first).startswith("1|")
    assert mgr.approve("dice", first).startswith("ERROR")
    assert not tool_names(reg)
    assert mgr.approve("dice", second).startswith("loaded")
    assert mgr.approve("dice", second).startswith("ERROR")


def test_disabled_plugin_skipped(tmp_path):
    mgr, _ = make(tmp_path, disabled=["hello"])
    write_plugin(mgr.root, "hello")
    assert mgr.load("hello").startswith("SKIP")
    assert "disabled by config" in mgr.list()


def test_reload_runs_teardown_then_loads(tmp_path):
    mgr, reg = make(tmp_path)
    activate(mgr, "ticker", {"main.py": TICKER_MAIN})
    assert mgr.reload("ticker").startswith("loaded")
    assert (mgr.root / "ticker" / "teardown.flag").is_file()
    assert (mgr.root / "ticker" / "setup.flag").is_file()
    listing = mgr.read("ticker")
    assert "main.py" in listing and "setup.flag" not in listing


CORO_TASKS_MAIN = '''\
"""Plugin returning already-created coroutines from tasks()."""
import asyncio

from bot.plugin_api import Plugin as BasePlugin


class Plugin(BasePlugin):
    def tasks(self):
        return [self._tick()]

    async def _tick(self):
        while True:
            (self.ctx.dir / "coro.flag").write_text("1")
            await asyncio.sleep(0.01)
'''

BAD_TASKS_MAIN = '''\
"""Plugin whose tasks() yields something that is neither a callable nor a coroutine."""
from bot.plugin_api import Plugin as BasePlugin


class Plugin(BasePlugin):
    def tasks(self):
        return [42]
'''


def test_tasks_may_return_bare_coroutines(tmp_path):
    mgr, _ = make(tmp_path)
    write_plugin(mgr.root, "coro", main=CORO_TASKS_MAIN)
    assert "loaded plugin 'coro'" in mgr.load("coro")

    async def drive():
        mgr.start_all_tasks()
        await asyncio.sleep(0.05)
        assert (mgr.root / "coro" / "coro.flag").is_file()
        assert mgr.loaded["coro"].tasks and mgr.loaded["coro"].tasks[0].done() is False
        await mgr.stop_all_tasks()

    asyncio.run(drive())


def test_bad_task_entry_does_not_break_loading(tmp_path, caplog):
    mgr, _ = make(tmp_path)
    write_plugin(mgr.root, "nosy", main=BAD_TASKS_MAIN)
    assert "loaded plugin 'nosy'" in mgr.load("nosy")
    with caplog.at_level("ERROR"):
        async def drive():
            mgr.start_all_tasks()
            await asyncio.sleep(0)
            await mgr.stop_all_tasks()
        asyncio.run(drive())
    assert "starting task of plugin" in caplog.text
    assert mgr.loaded["nosy"].tasks == []


def test_tasks_and_on_message_hook(tmp_path):
    mgr, reg = make(tmp_path)
    activate(mgr, "ticker", {"main.py": TICKER_MAIN})

    async def drive():
        mgr.start_all_tasks()
        mgr.emit_message("momoka", "hi")
        await asyncio.sleep(0.05)
        await mgr.stop_all_tasks()

    asyncio.run(drive())
    assert (mgr.root / "ticker" / "tick.flag").read_text() != ""
    assert "momoka: hi" in (mgr.root / "ticker" / "seen.txt").read_text()


def test_on_message_exception_isolated(tmp_path):
    mgr, _ = make(tmp_path)
    activate(mgr, "ticker", {"main.py": TICKER_MAIN.replace(
        'f.write(f"{author}: {text}\\n")', "raise RuntimeError('boom')")})
    mgr.emit_message("momoka", "hi")  # must not raise


def test_plugin_read_path_jail(tmp_path):
    mgr, _ = make(tmp_path)
    revision = submit(mgr, "dice", {"main.py": HELLO_MAIN})
    assert "|" in mgr.read("dice", "main.py", revision)  # numbered content
    assert "escapes" in mgr.read("dice", "../config.yaml", revision)


# ---------- draft-then-swap: a bad rewrite must never go live ----------

IMPORT_BOOM = 'raise RuntimeError("kaboom at import")\n'

SELF_TEST_MAIN = '''\
"""Plugin that refuses to load when its self_test fails."""
from bot.plugin_api import Plugin as BasePlugin, PluginTool


class Plugin(BasePlugin):
    def setup(self):
        self.ready = False

    def self_test(self):
        if not self.ready:
            raise RuntimeError("dependencies are not ready")

    def tools(self):
        return [PluginTool(name="never", description="n/a",
                           parameters={"type": "object", "properties": {}},
                           handler=self._h)]

    async def _h(self, args, session):
        return "never"
'''

GOOD_SELF_TEST_MAIN = SELF_TEST_MAIN.replace("if not self.ready:", "if False:")


def test_broken_reload_keeps_the_running_version(tmp_path):
    mgr, reg = make(tmp_path)
    write_plugin(mgr.root, "dice")
    mgr.load("dice")
    (mgr.root / "dice" / "main.py").write_text(IMPORT_BOOM, encoding="utf-8")
    msg = mgr.reload("dice")
    assert msg.startswith("ERROR") and "kaboom" in msg
    # the old version is still the one serving the tool
    assert "dice" in mgr.loaded
    assert "roll_dice" in tool_names(reg)
    out = asyncio.run(reg.dispatch("roll_dice", {"dice": "3d8"}, is_admin=True))
    assert out == "rolled: 3d8"


def test_failed_approval_leaves_previous_revision_active(tmp_path):
    mgr, reg = make(tmp_path)
    first = submit(mgr, "dice", {"main.py": HELLO_MAIN})
    mgr.approve("dice", first)
    draft = submit(mgr, "dice", {"main.py": IMPORT_BOOM})
    reg.rebuild()
    msg = mgr.approve("dice", draft)
    assert msg.startswith("ERROR") and "kaboom" in msg
    assert mgr.read("dice", "main.py") == mgr.read("dice", "main.py", first)
    assert draft in mgr.list() and "PENDING APPROVAL" in mgr.list()
    assert asyncio.run(reg.dispatch("roll_dice", {}, is_admin=True)).startswith("rolled:")


def test_failing_approval_self_test_does_not_activate_first_revision(tmp_path):
    mgr, reg = make(tmp_path)
    revision = submit(mgr, "needy", {"main.py": SELF_TEST_MAIN})
    assert "not activated" in mgr.approve("needy", revision)
    assert not tool_names(reg)
    assert "PENDING APPROVAL" in mgr.list()


def test_self_test_failure_keeps_running_version(tmp_path):
    mgr, reg = make(tmp_path)
    write_plugin(mgr.root, "needy", main=GOOD_SELF_TEST_MAIN)
    assert mgr.load("needy").startswith("loaded")
    # a rewrite whose smoke test fails must not replace the working version
    (mgr.root / "needy" / "main.py").write_text(SELF_TEST_MAIN, encoding="utf-8")
    msg = mgr.reload("needy")
    assert msg.startswith("ERROR") and "self_test" in msg and "kept" in msg
    assert mgr.loaded["needy"].self_test_error == ""
    assert "never" in tool_names(reg)
    assert asyncio.run(reg.dispatch("never", {}, is_admin=True)) == "never"


def test_self_test_failure_on_first_load_loads_with_warning(tmp_path):
    # first boot with a flaky dependency: keep the tools, record the error
    mgr, reg = make(tmp_path)
    write_plugin(mgr.root, "needy", main=SELF_TEST_MAIN)
    msg = mgr.load("needy")
    assert msg.startswith("loaded") and "WARNING: self_test failed" in msg
    assert "never" in tool_names(reg)
    assert "self_test failed" in mgr.errors["needy"]


def test_passing_self_test_loads(tmp_path):
    mgr, reg = make(tmp_path)
    write_plugin(mgr.root, "fine", main=GOOD_SELF_TEST_MAIN)
    assert mgr.load("fine").startswith("loaded")
    assert "never" in tool_names(reg)


def test_reload_all_survives_one_broken_plugin(tmp_path):
    mgr, reg = make(tmp_path)
    activate(mgr, "dice", {"main.py": HELLO_MAIN})
    write_plugin(mgr.root, "ticker", main=TICKER_MAIN)
    mgr.load("ticker")
    (mgr.root / "ticker" / "main.py").write_text(IMPORT_BOOM, encoding="utf-8")
    out = mgr.reload_all()
    assert "1 loaded, 1 failed" in out
    assert "dice" in mgr.loaded and "ticker" in mgr.loaded  # broken one kept serving
    assert "roll_dice" in tool_names(reg)
