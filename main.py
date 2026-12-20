"""Entry point: uv run python main.py [config.yaml]"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from bot.agent import Agent
from bot.config import load_config
from bot.dashboard import Dashboard
from bot.gateway import AgentBot
from bot.history import History
from bot.identity import IdentityStore
from bot.knowledge import KnowledgeStore
from bot.livedata import feeds
from bot.llm import LLMClient
from bot.mcp_bridge import MCPManager
from bot.secrets import SecretStore
from bot.plugins import PluginManager
from bot.reminders import Reminders
from bot.skills import SkillRegistry
from bot.stats import Stats
from bot.tools import ToolContext, ToolRegistry

log = logging.getLogger("main")


def _load_dotenv(path: Path) -> None:
    """Tiny .env loader (no python-dotenv dependency); real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"
    _load_dotenv(Path(cfg_path).parent / ".env")

    cfg = load_config(cfg_path)

    skills = SkillRegistry(cfg.skills_dirs)
    n_skills = skills.reload()

    cfg.workspace.mkdir(parents=True, exist_ok=True)
    mcp = MCPManager(cfg.mcp_servers, tool_timeout_s=cfg.agent.tool_timeout_s,
                     image_dir=cfg.workspace / "mcp_images")
    reminders: Reminders | None = None
    if cfg.reminders.enabled:
        rem_path = cfg.config_root / cfg.reminders.db
        rem_path.parent.mkdir(parents=True, exist_ok=True)
        reminders = Reminders(rem_path, cfg.reminders)
    registry = ToolRegistry(ToolContext(cfg=cfg, workspace=cfg.workspace, skills=skills,
                                        mcp=mcp, reminders=reminders))
    knowledge: KnowledgeStore | None = None
    n_docs = 0
    if cfg.knowledge.enabled:
        kb_dirs = [cfg.config_root / str(d) for d in cfg.knowledge.import_dirs]
        for d in kb_dirs:
            d.mkdir(parents=True, exist_ok=True)
        knowledge = KnowledgeStore(cfg.knowledge_db, cfg.knowledge.max_doc_chars, kb_dirs)
        registry.ctx.knowledge = knowledge
        added, updated, _ = knowledge.import_dirs_now()
        if added or updated:
            log.info("knowledge: %d new, %d updated docs from import dirs", added, updated)
        n_docs = knowledge.count()
    plugins: PluginManager | None = None
    n_plugins = 0
    if cfg.plugins.enabled:
        plug_dir = cfg.config_root / cfg.plugins.dir
        plug_dir.mkdir(parents=True, exist_ok=True)
        plugins = PluginManager(plug_dir, cfg.plugins, registry)
        registry.ctx.plugins = plugins
        n_plugins = len(plugins.discover())
    dash: Dashboard | None = None
    n_widgets = 0
    if cfg.dashboard.enabled:
        dash = Dashboard.open(cfg.dashboard, cfg.dashboard_db)
        registry.ctx.dashboard = dash
        n_widgets = dash.store.count()
    llm = LLMClient(cfg.llm)
    identity = IdentityStore(cfg.identity.system_path, cfg.identity.soul_path)
    stats = Stats(cfg.stats_db if cfg.stats.enabled else None)
    state_dir = cfg.state_dir if cfg.sessions.enabled else None
    if state_dir is not None:
        state_dir.mkdir(parents=True, exist_ok=True)
    history = History(cfg.config_root / cfg.history.db if cfg.history.enabled else None)
    if dash is not None:
        dash.set_live_sources(feeds(
            started_at=stats.started_at,
            stats=stats,
            history_db=cfg.config_root / cfg.history.db if cfg.history.enabled else None,
            root=cfg.config_root))
    if state_dir is not None and cfg.history.enabled:
        n_hist = history.migrate_json_sessions(state_dir)
        if n_hist:
            log.info("history: imported %d messages from legacy session files", n_hist)
    agent = Agent(cfg.agent, llm, skills, registry, identity=identity, state_dir=state_dir,
                  stats=stats, history=history, compression=cfg.compression)

    bot = AgentBot(cfg, cfg_path, agent, skills, registry, mcp)
    bot.dashboard = dash
    registry.ctx.memory_notice = bot.notify_memory
    if reminders is not None:
        reminders.sender = bot.send_to_channel  # delivery once the gateway is connected
        reminders.agent = bot.run_scheduled  # action='agent' schedules run one agent turn
    registry.ctx.send_files = bot.send_file_to_channel  # send_file tool -> Discord attachments
    if cfg.tools.ask_secret:
        secret_store = SecretStore(ttl=float(cfg.tools.secret_ttl))
        registry.ctx.secrets = secret_store
        bot.secret_store = secret_store
        registry.ctx.ask_secret = bot.ask_user_secret  # ask_secret tool -> popup prompt
    if cfg.tools.ask_user:
        registry.ctx.ask_user = bot.ask_user_question  # ask_user tool -> buttons/modal
    if cfg.tools.approve_tools:
        registry.ctx.approve = bot.request_approval  # per-call approval gate
    if reminders is not None and dash is not None:
        dash.attach_schedules(reminders)  # dashboard panel + push on every change
    log.info(
        "starting: %d skills, %d mcp servers, %d plugins, %d knowledge docs, %d dashboard widgets, "
        "model=%s @ %s",
        n_skills, len(cfg.mcp_servers), n_plugins, n_docs, n_widgets, cfg.llm.model, cfg.llm.base_url,
    )
    bot.run(cfg.bot_token, log_handler=None)


if __name__ == "__main__":
    main()
