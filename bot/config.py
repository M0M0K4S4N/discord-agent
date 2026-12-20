"""YAML config loading. Everything tunable lives in config.yaml + env vars."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful AI assistant living in a Discord server. "
    "Be concise, friendly and direct."
)


@dataclass
class DiscordCfg:
    require_mention: bool = True
    auto_thread: bool = True
    transparent: bool = True  # live tool-progress trail while the model works
    reactions: bool = True    # react on the user's message: working -> done/error
    react_working: str = "👀"  # reaction while a reply is being prepared
    react_done: str = "✅"     # reaction once the reply has landed
    react_error: str = "⚠️"    # reaction when the turn ends in an error
    message_content_intent: bool = True
    allow_guilds: list[str] = field(default_factory=list)
    allow_users: list[str] = field(default_factory=list)
    admin_users: list[str] = field(default_factory=list)
    # slash commands only admin_users may run; see SLASH_COMMANDS for valid names
    admin_commands: list[str] = field(
        default_factory=lambda: ["stats", "search", "compact", "plugins", "reload"])
    max_image_mb: int = 8  # larger image attachments are skipped (filename only)
    max_images: int = 3    # images beyond this per message are skipped (filename only)
    change_notice_channel_id: str = ""  # Admin saves only; blank disables these notices


# Every slash command the gateway registers; discord.admin_commands is a subset.
SLASH_COMMANDS: tuple[str, ...] = (
    "skills", "tools", "reset", "stats", "search", "compact", "plugins", "reload",
)


def resolve_admin_commands(raw) -> list[str]:
    """Normalize discord.admin_commands and reject names the bot never registers."""
    if raw is None:
        raw = []
    if isinstance(raw, str):
        raw = [p for p in raw.replace(",", " ").split() if p]
    names = [str(c).strip().lower() for c in raw if str(c).strip()]
    bad = [c for c in names if c not in SLASH_COMMANDS]
    if bad:
        raise ValueError(
            "discord.admin_commands: unknown command(s) " + ", ".join(bad)
            + "; valid: " + ", ".join(SLASH_COMMANDS))
    return list(dict.fromkeys(names))


@dataclass
class LLMCfg:
    base_url: str = "http://localhost:20128/v1"
    api_key: str = ""
    model: str = "auto"
    temperature: float | None = 0.7
    max_tokens: int | None = None


@dataclass
class AgentCfg:
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    max_history: int = 40
    max_tool_iterations: int = 8
    max_concurrent_turns: int = 8  # restart to apply
    tool_timeout_s: float = 90
    max_tool_output_chars: int = 8000

    def __post_init__(self) -> None:
        if type(self.max_concurrent_turns) is not int or self.max_concurrent_turns < 1:
            raise ValueError("agent.max_concurrent_turns must be a positive integer")


@dataclass
class ToolsCfg:
    web_fetch: bool = True
    web_search: bool = True
    files: bool = True
    shell: bool = False
    send_file: bool = True  # attach workspace files (e.g. MCP screenshots) to the channel
    ask_secret: bool = True  # ask_secret tool: private Discord popup for secrets
    ask_secret_timeout: int = 120  # seconds the user has to click + submit the popup
    ask_user: bool = True  # ask_user tool: open buttons/modal question mid-task
    ask_user_timeout: int = 180  # seconds the user has to answer an ask_user prompt
    approve_tools: list[str] = field(default_factory=list)  # tool names needing per-call user approval ([] = off)
    approve_timeout: int = 120  # seconds the user has to approve a gated tool call
    secret_ttl: int = 600  # seconds a stored secret stays valid (single use; restart to apply)


@dataclass
class IdentityCfg:
    system_path: Path = Path("SYSTEM.md")
    soul_path: Path = Path("SOUL.md")


@dataclass
class MemoryCfg:
    enabled: bool = True
    file: str = "MEMORY.md"  # relative to workspace
    max_prompt_chars: int = 4000


@dataclass
class SessionsCfg:
    enabled: bool = True
    dir: str = "state"  # relative to config root; one JSON file per channel


@dataclass
class StatsCfg:
    enabled: bool = True
    db: str = "state/stats.db"  # relative to config root; SQLite, one row per channel


@dataclass
class WebUICfg:
    enabled: bool = False
    host: str = "127.0.0.1"  # keep loopback unless you also set a token
    port: int = 8321
    token: str = ""  # when set, /api calls need the X-Auth header


@dataclass
class HistoryCfg:
    enabled: bool = True
    db: str = "state/history.db"  # relative to config root; SQLite + FTS5 log for /search


@dataclass
class CompressionCfg:
    enabled: bool = True
    threshold: float = 0.5        # compact when prompt tokens >= threshold * context_length
    context_length: int = 128000  # set to your model's real context window
    protect_last_n: int = 20      # recent messages always kept verbatim
    max_summary_input_chars: int = 100000  # cap on what is sent to the summarizer


@dataclass
class CatchupCfg:
    enabled: bool = False         # digest messages posted while the bot was offline
    max_per_channel: int = 50     # oldest first; the rest wait for the next catch-up


@dataclass
class RemindersCfg:
    enabled: bool = True
    db: str = "state/reminders.db"  # relative to config root; pending reminders survive restarts
    tz: str = "Asia/Bangkok"      # localizes bare datetimes the model passes to remind
    max_pending: int = 20         # cap on stored reminders; further remind calls fail
    poll_s: int = 20              # scheduler wake-up granularity in seconds
    fire_template: str = "⏰ {mention} {text}"  # {mention} = <@user> or empty
    late_prefix: str = "(late — fired after restart) "


@dataclass
class PluginsCfg:
    enabled: bool = True
    dir: str = "plugins"         # relative to config root; plugin packages live here
    auto_approve: bool = True    # false: agent-created plugins wait for /plugins approve
    disabled: list[str] = field(default_factory=list)
    max_files: int = 20          # files accepted per plugin_create call
    max_file_bytes: int = 65536  # per-file size cap
    config: dict = field(default_factory=dict)  # per-plugin settings, key = plugin name


@dataclass
class KnowledgeCfg:
    enabled: bool = True
    db: str = "state/knowledge.db"       # relative to config root; SQLite + FTS5 (trigram)
    import_dirs: list[str] = field(default_factory=lambda: ["knowledge"])
    max_doc_chars: int = 200_000         # per-doc size cap on ingest
    max_upload_mb: int = 8               # upload cap for the webui knowledge tab
    search_limit: int = 5                # default results returned by kb_search


@dataclass
class DashboardCfg:
    enabled: bool = True                 # /dash page + dash_* tools
    db: str = "state/dashboard.db"       # relative to config root; SQLite
    max_widgets: int = 40                # cap on stored widgets
    notify_keep: int = 100               # notifications kept for the bell list
    live_refresh_s: int = 15             # live feeds recompute + push interval (s)
    agent_edit: bool = True              # expose dash_* tools to the model
    max_payload_chars: int = 16000       # per-widget JSON cap


@dataclass
class Config:
    bot_token: str
    discord: DiscordCfg
    llm: LLMCfg
    agent: AgentCfg
    tools: ToolsCfg
    identity: IdentityCfg
    memory: MemoryCfg
    sessions: SessionsCfg
    state_dir: Path
    stats: StatsCfg
    stats_db: Path
    webui: WebUICfg
    skills_dirs: list[Path]
    mcp_servers: dict[str, dict]
    workspace: Path
    config_root: Path = Path(".")
    history: HistoryCfg = field(default_factory=HistoryCfg)
    compression: CompressionCfg = field(default_factory=CompressionCfg)
    catchup: CatchupCfg = field(default_factory=CatchupCfg)
    reminders: RemindersCfg = field(default_factory=RemindersCfg)
    plugins: PluginsCfg = field(default_factory=PluginsCfg)
    knowledge: KnowledgeCfg = field(default_factory=KnowledgeCfg)
    knowledge_db: Path = Path("state/knowledge.db")
    dashboard: DashboardCfg = field(default_factory=DashboardCfg)
    dashboard_db: Path = Path("state/dashboard.db")


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key) or {}
    return value if isinstance(value, dict) else {}


def _pick(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    """Keep only keys that match the dataclass fields (ignore unknown/extra keys)."""
    fields = cls.__dataclass_fields__
    return {k: v for k, v in data.items() if k in fields}


def load_config(path: str | Path) -> Config:
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    root = path.parent

    d_data = _section(data, "discord")
    l_data = _section(data, "llm")
    a_data = _section(data, "agent")
    t_data = _section(data, "tools")

    token = os.environ.get(str(d_data.get("token_env") or "DISCORD_BOT_TOKEN"), "").strip()
    if not token:
        raise SystemExit(
            "bot token missing: set the env var named in discord.token_env "
            "(default DISCORD_BOT_TOKEN). See .env.example"
        )

    api_key = ""
    key_env = l_data.get("api_key_env")
    if key_env:
        api_key = os.environ.get(str(key_env), "").strip()

    skills_dirs = [root / str(p) for p in (data.get("skills") or ["skills"])]
    workspace = root / str(data.get("workspace") or "workspace")
    mcp_servers = _section(data, "mcp").get("servers") or {}
    i_data = _section(data, "identity")
    mem_data = _section(data, "memory")
    sess = SessionsCfg(**_pick(SessionsCfg, _section(data, "sessions")))
    st = StatsCfg(**_pick(StatsCfg, _section(data, "stats")))
    wui = WebUICfg(**_pick(WebUICfg, _section(data, "webui")))
    hist = HistoryCfg(**_pick(HistoryCfg, _section(data, "history")))
    comp = CompressionCfg(**_pick(CompressionCfg, _section(data, "compression")))
    catch = CatchupCfg(**_pick(CatchupCfg, _section(data, "catchup")))
    rem = RemindersCfg(**_pick(RemindersCfg, _section(data, "reminders")))
    plug = PluginsCfg(**_pick(PluginsCfg, _section(data, "plugins")))
    know = KnowledgeCfg(**_pick(KnowledgeCfg, _section(data, "knowledge")))
    dash = DashboardCfg(**_pick(DashboardCfg, _section(data, "dashboard")))
    discord = DiscordCfg(**_pick(DiscordCfg, d_data))
    discord.admin_commands = resolve_admin_commands(discord.admin_commands)
    channel_id = discord.change_notice_channel_id
    if channel_id is None:
        channel_id = ""
    if type(channel_id) is int:
        channel_id = str(channel_id)
    if not isinstance(channel_id, str) or (channel_id and (
        not channel_id.isascii() or not channel_id.isdecimal()
        or len(channel_id) > 20 or not 0 < int(channel_id) < 2**64
    )):
        raise ValueError("discord.change_notice_channel_id must be blank or a numeric Discord ID")
    discord.change_notice_channel_id = channel_id

    return Config(
        bot_token=token,
        discord=discord,
        llm=LLMCfg(**_pick(LLMCfg, {**l_data, "api_key": api_key})),
        agent=AgentCfg(**_pick(AgentCfg, a_data)),
        tools=ToolsCfg(**_pick(ToolsCfg, t_data)),
        identity=IdentityCfg(
            system_path=root / str(i_data.get("system_file") or "SYSTEM.md"),
            soul_path=root / str(i_data.get("soul_file") or "SOUL.md"),
        ),
        memory=MemoryCfg(**_pick(MemoryCfg, mem_data)),
        sessions=sess,
        state_dir=root / sess.dir,
        stats=st,
        stats_db=root / st.db,
        webui=wui,
        skills_dirs=skills_dirs,
        mcp_servers=mcp_servers,
        workspace=workspace,
        config_root=root,
        history=hist,
        compression=comp,
        catchup=catch,
        reminders=rem,
        plugins=plug,
        knowledge=know,
        knowledge_db=root / know.db,
        dashboard=dash,
        dashboard_db=root / dash.db,
    )
