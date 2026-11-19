"""Agent loop: LLM <-> tools, per-channel in-memory session history."""

from __future__ import annotations

import json
import logging

from .config import AgentCfg
from .identity import IdentityStore
from .llm import LLMClient, LLMResult
from .skills import SkillRegistry
from .tools import ToolRegistry

log = logging.getLogger("agent")


class Agent:
    def __init__(self, cfg: AgentCfg, llm: LLMClient, skills: SkillRegistry, registry: ToolRegistry,
                 identity: IdentityStore | None = None):
        self.cfg = cfg
        self.llm = llm
        self.skills = skills
        self.registry = registry
        self.identity = identity
        self.sessions: dict[str, list[dict]] = {}

    def reset(self, key: str) -> None:
        self.sessions.pop(key, None)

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
        msgs = self.sessions.setdefault(session_key, [])
        # Re-sync the system prompt every turn: SYSTEM.md/SOUL.md/skill edits apply
        # to live conversations without /reset.
        sys_prompt = self._system_prompt()
        if msgs and msgs[0].get("role") == "system":
            msgs[0]["content"] = sys_prompt
        else:
            msgs.insert(0, {"role": "system", "content": sys_prompt})
        msgs.append({"role": "user", "content": user_text})
        self._trim(msgs)
        tools = self.registry.openai_schema()

        for _ in range(self.cfg.max_tool_iterations):
            result = await self.llm.chat(msgs, tools)
            if not result.tool_calls:
                reply = result.content.strip()
                msgs.append({"role": "assistant", "content": reply})
                self._trim(msgs)
                return reply or "(empty reply)"
            msgs.append(self._assistant_tool_msg(result))
            for tc in result.tool_calls:
                log.info("tool call: %s(%s)", tc.name, json.dumps(tc.arguments)[:200])
                out = await self.registry.dispatch(tc.name, tc.arguments, is_admin)
                msgs.append({"role": "tool", "tool_call_id": tc.id,
                             "content": out[: self.cfg.max_tool_output_chars]})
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
