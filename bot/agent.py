"""Agent loop: LLM <-> tools, per-channel in-memory session history."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .config import AgentCfg
from .history import History
from .identity import IdentityStore
from .llm import LLMClient, LLMResult
from .skills import SkillRegistry
from .stats import Stats
from .tools import ToolRegistry

log = logging.getLogger("agent")


class Agent:
    def __init__(self, cfg: AgentCfg, llm: LLMClient, skills: SkillRegistry, registry: ToolRegistry,
                 identity: IdentityStore | None = None, state_dir: Path | None = None,
                 stats: "Stats | None" = None, history: "History | None" = None):
        self.cfg = cfg
        self.llm = llm
        self.skills = skills
        self.registry = registry
        self.identity = identity
        self.state_dir = state_dir  # None = sessions are memory-only
        self.stats = stats
        self.history = history  # None = no permanent log
        self.sessions: dict[str, list[dict]] = {}
        self._restored: set[str] = set()

    @staticmethod
    def _safe_key(key: str) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:80]

    def _session_file(self, key: str) -> Path | None:
        if self.state_dir is None:
            return None
        return self.state_dir / f"{self._safe_key(key)}.json"

    def _session(self, key: str) -> list[dict]:
        if key not in self._restored:
            self._restored.add(key)
            f = self._session_file(key)
            if f is not None and f.exists():
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    if isinstance(data, list) and data:
                        self.sessions[key] = data
                        log.info("restored session %s (%d messages)", key, len(data))
                except Exception:
                    log.warning("could not restore session %s; starting fresh", key)
        return self.sessions.setdefault(key, [])

    def _save(self, key: str) -> None:
        f = self._session_file(key)
        if f is None or key not in self.sessions or not self.sessions[key]:
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(self.sessions[key], ensure_ascii=False), encoding="utf-8")

    def _log_msg(self, key: str, m: dict) -> None:
        """Append one conversation message to the permanent history log (if enabled)."""
        if self.history is None:
            return
        content = m.get("content")
        if m.get("tool_calls"):
            names = ", ".join(t["function"]["name"] for t in m["tool_calls"])
            content = f"{content or ''}\n[tool calls: {names}]"
        self.history.append(key, m.get("role", ""), content)

    def reset(self, key: str) -> None:
        self.sessions.pop(key, None)
        self._restored.discard(key)
        f = self._session_file(key)
        if f is not None and f.exists():
            f.unlink()

    def _system_prompt(self) -> str:
        base = self.cfg.system_prompt
        soul = ""
        if self.identity is not None:
            if self.identity.current.system_md:
                base = self.identity.current.system_md  # SYSTEM.md replaces the default
            soul = self.identity.current.soul_md
        catalog = self.skills.catalog()
        skills_block = (
            "Available skill packs — load full instructions on demand with the `read_skill` tool "
            "whenever the user's request matches one:\n" + catalog
            if catalog else "No skill packs installed."
        )
        prompt = (
            f"{base.strip()}\n\n"
            "You are chatting on Discord. Write plain Discord markdown, keep each reply under "
            "~1800 characters (long replies are split automatically). Answer directly; call tools "
            "only when they genuinely help.\n\n"
            f"# Skills\n{skills_block}"
        )
        if soul.strip():
            prompt += f"\n\n# Who you are (soul)\n{soul.strip()}"

        mem = self.registry.ctx.cfg.memory
        if mem.enabled:
            path = self.registry.ctx.workspace / mem.file
            text = ""
            if path.exists():
                text = path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                shown = text[: mem.max_prompt_chars]
                more = "\n(truncated — use memory_read for the full file)" if len(text) > len(shown) else ""
                prompt += (f"\n\n# Long-term memory (shared across all conversations)\n{shown}{more}\n"
                           "Update it with memory_write when you learn durable facts or preferences; keep it compact.")
            else:
                prompt += ("\n\n# Long-term memory (shared across all conversations)\n"
                           "(empty — use memory_write to save durable facts or preferences; keep it compact)")
        return prompt

    async def run(self, session_key: str, user_text: str | list, is_admin: bool = False) -> str:
        msgs = self._session(session_key)
        cs = self.stats.for_channel(session_key) if self.stats is not None else None
        if cs is not None:
            cs.messages += 1
        # Re-sync the system prompt every turn: SYSTEM.md/SOUL.md/skill edits apply
        # to live conversations without /reset.
        sys_prompt = self._system_prompt()
        if msgs and msgs[0].get("role") == "system":
            msgs[0]["content"] = sys_prompt
        else:
            msgs.insert(0, {"role": "system", "content": sys_prompt})
        msgs.append({"role": "user", "content": user_text})
        self._log_msg(session_key, msgs[-1])
        self._trim(msgs)
        tools = self.registry.openai_schema()

        for _ in range(self.cfg.max_tool_iterations):
            result = await self.llm.chat(msgs, tools)
            if cs is not None:
                cs.llm_calls += 1
                cs.usage(result.prompt_tokens, result.completion_tokens)
            if not result.tool_calls:
                reply = result.content.strip()
                msgs.append({"role": "assistant", "content": reply})
                self._log_msg(session_key, msgs[-1])
                self._trim(msgs)
                self._save(session_key)
                if cs is not None:
                    cs.replies += 1
                    self.stats.save(session_key)
                return reply or "(empty reply)"
            am = self._assistant_tool_msg(result)
            msgs.append(am)
            self._log_msg(session_key, am)
            for tc in result.tool_calls:
                log.info("tool call: %s(%s)", tc.name, json.dumps(tc.arguments)[:200])
                out = await self.registry.dispatch(tc.name, tc.arguments, is_admin)
                if cs is not None:
                    cs.tool(tc.name)
                tool_msg = {"role": "tool", "tool_call_id": tc.id,
                            "content": out[: self.cfg.max_tool_output_chars]}
                msgs.append(tool_msg)
                self._log_msg(session_key, tool_msg)
        self._save(session_key)
        if cs is not None:
            self.stats.save(session_key)
        return "(stopped: too many tool iterations)"

    def _assistant_tool_msg(self, result: LLMResult) -> dict:
        return {
            "role": "assistant",
            "content": result.content,
            "tool_calls": [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                for tc in result.tool_calls
            ],
        }

    def _trim(self, msgs: list[dict]) -> None:
        limit = self.cfg.max_history
        if len(msgs) <= limit:
            return
        has_system = bool(msgs) and msgs[0]["role"] == "system"
        rest = msgs[1:] if has_system else msgs
        keep = rest[-(limit - 1 if has_system else limit):]
        msgs[:] = ([msgs[0]] if has_system else []) + keep
