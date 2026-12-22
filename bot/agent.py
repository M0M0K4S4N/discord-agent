"""Agent loop: LLM <-> tools, per-channel in-memory session history."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable
from weakref import WeakValueDictionary

from .config import AgentCfg, CompressionCfg
from .history import History, flatten_content
from .identity import IdentityStore
from .llm import LLMClient, LLMResult
from .secrets import SecretStore, expand_secrets
from .skills import SkillRegistry
from .stats import Stats
from .tooltext import has_markup, recover, strip_markup
from .tools import ToolRegistry, ToolSession, reset_tool_session, set_tool_session

log = logging.getLogger("agent")

MARKUP_NUDGE = (
    "Your previous message contained tool-call markup as plain text. It was NOT executed. "
    "Call tools through the function-calling API only, and never write tags such as "
    "<DSML invoke> or <tool_call> in your reply."
)
COMPACTION_MARKER = "[CONTEXT SUMMARY — older conversation folded into this summary]"

_IMAGE_MARKER_RE = re.compile(r"\[image saved: ([^\]]+)\]")
_MAX_TOOL_IMAGES = 3            # images injected back into the prompt per tool call
_MAX_TOOL_IMAGE_BYTES = 8 * 1024 * 1024


def _image_paths(tool_output: str) -> list[str]:
    """Extract image paths from [image saved: …] markers the bridge leaves in tool output.

    At most _MAX_TOOL_IMAGES paths, each capped at _MAX_TOOL_IMAGE_BYTES; missing
    files are skipped, not errors. Paths only — bytes stay on disk.
    """
    out: list[str] = []
    for marked in _IMAGE_MARKER_RE.findall(tool_output)[:_MAX_TOOL_IMAGES]:
        raw = marked.rsplit(" (", 1)[0]  # drop the "(N bytes)" suffix the bridge appends
        p = Path(raw)
        try:
            if not p.is_file() or p.stat().st_size > _MAX_TOOL_IMAGE_BYTES:
                continue
        except OSError:
            continue
        out.append(str(p))
    return out


def _parts_from_paths(paths: list[str]) -> list[dict]:
    """Turn image files into OpenAI image_url parts (base64) — prompt-time only."""
    out: list[dict] = []
    for raw in paths[:_MAX_TOOL_IMAGES]:
        p = Path(raw)
        try:
            if not p.is_file() or p.stat().st_size > _MAX_TOOL_IMAGE_BYTES:
                continue
            mime = mimetypes.guess_type(p.name)[0] or "image/png"
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        except OSError:
            continue
        out.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    return out


_SUMMARY_INSTR = (
    "Summarize the following slice of a conversation so an assistant can continue "
    "seamlessly without seeing it. Use short sections: Goal, Constraints, Progress, "
    "Key Decisions, In Progress / Blocked, Critical Context. Keep concrete identifiers "
    "verbatim (paths, commands, numbers, ids, error strings) and preserve user requests "
    "as exactly as possible. If a previous summary is provided, update it in place "
    "(move finished items to Progress, drop obsolete detail) instead of starting over. "
    "Replace any credentials with [REDACTED]."
)


def _clip(text: str, n: int = 160) -> str:
    """One collapsed single line, capped at n chars (progress-trail safe)."""
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _args_brief(arguments: dict) -> str:
    try:
        raw = json.dumps(arguments, ensure_ascii=False)
    except (TypeError, ValueError):
        raw = str(arguments)
    return _clip(raw, 80)


def _result_brief(out: str) -> str:
    return _clip(strip_markup(out).split("\n", 1)[0], 60)


ANSWER_RETRY_SECONDS = 600


@dataclass(frozen=True)
class AnswerCheckpoint:
    session_key: str
    user_id: str
    completed: int
    expires_at: float


class AnswerUnavailable(RuntimeError):
    def __init__(self, checkpoint: AnswerCheckpoint):
        super().__init__("model failed after collecting tool results")
        self.checkpoint = checkpoint


class IncompleteToolBatch(RuntimeError):
    def __init__(self, tool_name: str, completed: int, pending: int):
        super().__init__("tool batch interrupted")
        self.tool_name = tool_name
        self.completed = completed
        self.pending = pending


class Agent:
    def __init__(self, cfg: AgentCfg, llm: LLMClient, skills: SkillRegistry, registry: ToolRegistry,
                 identity: IdentityStore | None = None, state_dir: Path | None = None,
                 stats: "Stats | None" = None, history: "History | None" = None,
                 compression: "CompressionCfg | None" = None):
        self.cfg = cfg
        self.llm = llm
        self.skills = skills
        self.registry = registry
        self.identity = identity
        self.state_dir = state_dir  # None = sessions are memory-only
        self.stats = stats
        self.history = history  # None = no permanent log
        self.compression = compression  # None = no auto-compaction
        self.sessions: dict[str, list[dict]] = {}
        self._restored: set[str] = set()
        self._last_usage: dict[str, int] = {}  # real prompt tokens from the last LLM call
        # Only active/queued operations retain locks, not idle sessions.
        self._session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._turn_slots = asyncio.Semaphore(cfg.max_concurrent_turns)
        # Discord views own the checkpoints. No extra transcript or secret scope.
        self._answer_checkpoints: WeakValueDictionary[str, AnswerCheckpoint] = WeakValueDictionary()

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
                        if self._strip_legacy_images(data):
                            log.info("stripped embedded base64 images from restored session %s", key)
                        self.sessions[key] = data
                        log.info("restored session %s (%d messages)", key, len(data))
                except Exception:
                    log.warning("could not restore session %s; starting fresh", key)
        return self.sessions.setdefault(key, [])

    @staticmethod
    def _repair_tool_history(msgs: list[dict]) -> bool:
        """Recover old/interrupted batches without replaying their tools."""
        repaired: list[dict] = []
        i = 0
        while i < len(msgs):
            m = msgs[i]
            i += 1
            if m.get("role") == "tool":
                continue  # orphan left by an older history trim
            calls = m.get("tool_calls") if m.get("role") == "assistant" else None
            if not calls:
                repaired.append(m)
                continue

            replies: list[dict] = []
            images: list[dict] = []
            while i < len(msgs):
                item = msgs[i]
                if item.get("role") == "tool":
                    replies.append(item)
                elif (item.get("role") == "user" and item.get("image_paths")
                      and isinstance(item.get("content"), str)
                      and item["content"].startswith("[images returned by ")
                      and item["content"].endswith(" — attached so you can see them]")):
                    images.append(item)
                else:
                    break
                i += 1

            ids = {c.get("id") for c in calls}
            reply_ids = {r.get("tool_call_id") for r in replies}
            if None not in ids and "" not in ids and len(calls) == len(replies) == len(ids) and ids == reply_ids:
                repaired.extend([m, *replies])
            elif m.get("content"):
                repaired.append({k: v for k, v in m.items() if k != "tool_calls"})
            repaired.extend(images)

        if repaired == msgs:
            return False
        msgs[:] = repaired
        return True

    @staticmethod
    def _strip_legacy_images(msgs: list[dict]) -> bool:
        """Older builds embedded base64 image_url parts in session history —
        each one is ~MB of dead weight in RAM, on disk and in every prompt.
        Replace them with a text note (the pixels are unrecoverable from a
        data URL we choose to drop, so capture again to view)."""
        changed = False
        for m in msgs:
            c = m.get("content")
            if not isinstance(c, list):
                continue
            imgs = [p for p in c if isinstance(p, dict) and p.get("type") == "image_url"]
            if not imgs:
                continue
            texts = [p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text"]
            text = "\n".join(t for t in texts if t)
            m["content"] = (text + "\n" if text else "") + \
                f"[{len(imgs)} image(s) removed from history — run the tool again to see them]"
            m.pop("image_paths", None)
            changed = True
        return changed

    def _save(self, key: str) -> None:
        f = self._session_file(key)
        if f is None or key not in self.sessions or not self.sessions[key]:
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(self.sessions[key], ensure_ascii=False), encoding="utf-8")

    def _hydrate(self, msgs: list[dict]) -> list[dict]:
        """Prompt payload for the LLM: re-attach image FILES for the most recent
        image-bearing message only. The session keeps paths, never bytes, so a
        screenshot costs RAM once — at capture time — instead of living in every
        later prompt; older image messages age into their text note."""
        idx = max((i for i, m in enumerate(msgs) if m.get("image_paths")), default=None)
        if idx is None:
            return msgs
        parts = _parts_from_paths(msgs[idx]["image_paths"])
        if not parts:
            return msgs
        h = dict(msgs[idx])
        h["content"] = [{"type": "text", "text": msgs[idx]["content"]}] + parts
        h.pop("image_paths", None)
        out = list(msgs)
        out[idx] = h
        return out

    def _store_user_images(self, user_text: str | list) -> tuple[str | list, list[str]]:
        """Split multimodal user content into (text, saved-image-paths). Base64
        never enters the session: bytes go to workspace/uploads and the message
        keeps only their paths. Without a workspace (minimal fakes) the parts
        pass through inline — the legacy behavior."""
        if not isinstance(user_text, list):
            return user_text, []
        ws = getattr(getattr(self.registry, "ctx", None), "workspace", None)
        if ws is None:
            return user_text, []
        texts: list[str] = []
        paths: list[str] = []
        for i, part in enumerate(user_text):
            if not isinstance(part, dict):
                texts.append(str(part))
                continue
            if part.get("type") == "text":
                texts.append(part.get("text", ""))
                continue
            if part.get("type") != "image_url":
                continue
            url = (part.get("image_url") or {}).get("url", "")
            if not url.startswith("data:"):
                continue
            try:
                head, b64 = url.split(",", 1)
                mime = head[5:].split(";", 1)[0] or "image/png"
                ext = mimetypes.guess_extension(mime) or ".png"
                saved = ws / "uploads"
                saved.mkdir(parents=True, exist_ok=True)
                path = saved / f"{time.strftime('%Y%m%d-%H%M%S')}_attached_{i}{ext}"
                path.write_bytes(base64.b64decode(b64))
                paths.append(str(path))
            except Exception:
                log.warning("could not preserve an attached image")
        text = "\n".join(t for t in texts if t) or ("(images attached)" if paths else "")
        return text, paths

    def _log_msg(self, key: str, m: dict) -> None:
        """Append one conversation message to the permanent history log (if enabled)."""
        if self.history is None:
            return
        content = m.get("content")
        if isinstance(content, list):
            content = flatten_content(content)
        if m.get("tool_calls"):
            names = ", ".join(t["function"]["name"] for t in m["tool_calls"])
            content = f"{content or ''}\n[tool calls: {names}]"
        self.history.append(key, m.get("role", ""), content)

    # ---- session concurrency -------------------------------------------------

    @asynccontextmanager
    async def _session_guard(self, key: str) -> AsyncIterator[None]:
        lock = self._session_locks.get(key)
        if lock is None:
            lock = self._session_locks[key] = asyncio.Lock()
        async with lock:
            yield

    # ---- context compaction --------------------------------------------------

    @staticmethod
    def _estimate_tokens(msgs: list[dict]) -> int:
        """Rough chars/4 estimate, used until the first real usage arrives.

        Image-bearing messages count their file bytes (base64 inflates them
        ~4/3x, tokens ~= bytes/3), otherwise a prompt full of screenshots would
        look tiny to the estimator and never trigger compaction.
        """
        chars = 0
        img_idx = max((i for i, m in enumerate(msgs) if m.get("image_paths")), default=-1)
        for i, m in enumerate(msgs):
            c = m.get("content")
            chars += len(c) if isinstance(c, str) else len(flatten_content(c))
            if i == img_idx:
                for p in m.get("image_paths", []):
                    try:
                        chars += Path(p).stat().st_size * 4 // 3
                    except OSError:
                        pass
        return chars // 4

    @staticmethod
    def _dump_msg(m: dict) -> str:
        c = m.get("content")
        text = c if isinstance(c, str) else flatten_content(c)
        if m.get("tool_calls"):
            names = ", ".join(t["function"]["name"] for t in m["tool_calls"])
            text = f"{text or ''}\n[tool calls: {names}]"
        return f'{m.get("role")}: {text}'

    async def _maybe_compact(self, key: str, msgs: list[dict]) -> None:
        """Fire the compactor once the prompt passes threshold * context_length.

        Prefers the larger of the real prompt-token count reported by the API
        on the previous call and the local estimate: vision endpoints often
        undercount image bytes, which would let a screenshot-heavy session
        dodge compaction forever.
        """
        cfg = self.compression
        if len(msgs) < 6:
            return
        usage = max(self._last_usage.get(key) or 0, self._estimate_tokens(msgs))
        if usage < cfg.threshold * cfg.context_length:
            return
        await self._compact(key, msgs)

    async def _compact(self, key: str, msgs: list[dict]) -> bool:
        """Fold the middle of the conversation into one cumulative summary.

        Keeps: the system prompt, the opening user/assistant exchange, a
        verbatim tail of >= `protect_last_n` messages (a tool-call group is
        never split, and at least one real user message survives) and a single
        summary message that is *updated* on every subsequent compaction.
        """
        cfg = self.compression
        before = len(msgs)
        rest = list(msgs)
        self._repair_tool_history(rest)
        keep_head: list[dict] = []
        if rest and rest[0].get("role") == "system":
            keep_head.append(rest.pop(0))
        if (len(rest) >= 2 and rest[0].get("role") == "user" and rest[1].get("role") == "assistant"
                and not (isinstance(rest[0].get("content"), str)
                         and rest[0]["content"].startswith(COMPACTION_MARKER))):
            end = 2
            while end < len(rest) and rest[end].get("role") == "tool":
                end += 1  # preserve the opening assistant's whole tool batch
            keep_head += rest[:end]
            rest = rest[end:]
        cut = max(0, len(rest) - max(int(cfg.protect_last_n), 4))
        while cut < len(rest) and rest[cut].get("role") == "tool":
            cut += 1  # fold the entire batch rather than leaving orphan results
        if not any(m.get("role") == "user" for m in rest[cut:]):
            users = [i for i, m in enumerate(rest) if m.get("role") == "user"]
            if users:
                cut = users[-1]
        middle, tail = rest[:cut], rest[cut:]
        if not middle:
            return False

        # pull out the previous cumulative summary so it is updated, not duplicated
        prev = ""
        folded: list[dict] = []
        for m in middle:
            if (m.get("role") == "user" and isinstance(m.get("content"), str)
                    and m["content"].startswith(COMPACTION_MARKER)):
                prev = m["content"]
            else:
                folded.append(m)
        if not folded:
            return False

        transcript = "\n".join(self._dump_msg(m) for m in folded)
        if len(transcript) > cfg.max_summary_input_chars:
            keep = cfg.max_summary_input_chars // 2
            transcript = transcript[:keep] + "\n…[middle elided]…\n" + transcript[-keep:]

        sm = [
            {"role": "system", "content": _SUMMARY_INSTR},
            {"role": "user", "content": (
                (f"Previous summary:\n{prev}\n\n" if prev else "")
                + f"Conversation to summarize:\n\n{transcript}")},
        ]
        result = await self.llm.chat(sm, None)
        summary = (result.content or "").strip()
        cs = self.stats.for_channel(key) if self.stats is not None else None
        if cs is not None:
            cs.llm_calls += 1
            cs.usage(result.prompt_tokens, result.completion_tokens)
        if not summary:
            log.warning("compaction: summarizer returned nothing; session left unchanged")
            return False

        summary_msg = {"role": "user", "content": f"{COMPACTION_MARKER}\n{summary}"}
        msgs[:] = keep_head + [summary_msg] + tail
        self._last_usage[key] = self._estimate_tokens(msgs)
        if cs is not None:
            cs.compactions += 1
            self.stats.save(key)
        self._save(key)
        log.info("compacted %s: %d -> %d messages", key, before, len(msgs))
        return True

    async def compact_now(self, key: str) -> str:
        """Manual compaction for /compact, serialized with chat turns."""
        async with self._session_guard(key), self._turn_slots:
            return await self._compact_now(key)

    async def _compact_now(self, key: str) -> str:
        if self.compression is None:
            return "compression disabled — set `compression.enabled: true` in config.yaml"
        msgs = self._session(key)
        if len(msgs) < 6:
            return f"nothing to compact ({len(msgs)} messages)"
        before = len(msgs)
        if await self._compact(key, msgs):
            self._answer_checkpoints.pop(key, None)
            return f"compacted: {before} -> {len(msgs)} messages"
        return f"compaction failed — session unchanged ({before} messages)"

    async def reset(self, key: str) -> None:
        async with self._session_guard(key):
            self._reset(key)

    def _reset(self, key: str) -> None:
        self._answer_checkpoints.pop(key, None)
        self.sessions.pop(key, None)
        self._last_usage.pop(key, None)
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

    async def run(self, session_key: str, user_text: str | list, is_admin: bool = False,
                  user_id: str | None = None, *,
                  progress: Callable[[dict], Awaitable[None]] | None = None) -> str:
        # Acquire session lock first: queued turns in one channel must not
        # consume slots that other channels could use.
        async with self._session_guard(session_key), self._turn_slots:
            self._answer_checkpoints.pop(session_key, None)
            template = self.registry.ctx.secrets
            secrets = template.new_scope() if template is not None else None
            token = set_tool_session(ToolSession(session_key, user_id, secrets))
            try:
                return await self._run(session_key, user_text, is_admin, progress, secrets, user_id)
            except asyncio.CancelledError:
                # Tool results already observed remain available; cancellation is not rollback.
                self._answer_checkpoints.pop(session_key, None)
                try:
                    self._save(session_key)
                except OSError:
                    log.exception("could not persist stopped turn for session %s", session_key)
                raise
            finally:
                if secrets is not None:
                    secrets.close()
                reset_tool_session(token)

    async def retry_answer(self, checkpoint: AnswerCheckpoint, *,
                           session_key: str, user_id: str) -> str | None:
        """Answer from the current checkpoint, without dispatching any tools."""
        if checkpoint.session_key != session_key or checkpoint.user_id != user_id:
            return None
        async with self._session_guard(session_key):
            if self._answer_checkpoints.get(session_key) is not checkpoint:
                return None
            async with self._turn_slots:
                if time.monotonic() >= checkpoint.expires_at:
                    return None
                msgs = self._session(session_key)
                # Keep tool batches intact and leave the original history unchanged.
                instruction = (
                    "Answer the last real user request using only the tool results already "
                    "in this conversation. No tools are available. Do not claim that "
                    "unfinished actions were completed. Explain anything still missing.")
                prompt = [{"role": "system", "content": msgs[0]["content"] + "\n\n" + instruction}]
                prompt.extend(m for m in msgs[1:] if m != {"role": "system", "content": MARKUP_NUDGE})
                try:
                    result = await self.llm.chat(self._hydrate(prompt), None)
                except asyncio.CancelledError:
                    self._answer_checkpoints.pop(session_key, None)
                    raise
                reply = strip_markup(result.content).strip()
                if result.tool_calls or not reply:
                    raise RuntimeError("model did not return an answer without tools")
                self._answer_checkpoints.pop(session_key, None)
                self._record_usage(session_key, result)
                return self._finish_reply(session_key, msgs, reply)

    def _record_usage(self, key: str, result: LLMResult) -> None:
        if result.prompt_tokens is not None:
            self._last_usage[key] = result.prompt_tokens
        if self.stats is not None:
            cs = self.stats.for_channel(key)
            cs.llm_calls += 1
            cs.usage(result.prompt_tokens, result.completion_tokens)

    def _finish_reply(self, key: str, msgs: list[dict], reply: str) -> str:
        msgs.append({"role": "assistant", "content": reply})
        self._log_msg(key, msgs[-1])
        self._trim(msgs)
        self._save(key)
        if self.stats is not None:
            self.stats.for_channel(key).replies += 1
            self.stats.save(key)
        return reply or "(empty reply)"

    async def _run(self, session_key: str, user_text: str | list, is_admin: bool,
                   progress: Callable[[dict], Awaitable[None]] | None,
                   secrets: SecretStore | None, user_id: str | None) -> str:
        async def emit(kind: str, line: str) -> None:
            nonlocal progress
            if progress is not None:
                try:
                    await progress({"kind": kind, "line": line})
                except Exception as e:
                    log.warning("progress callback failed (%s) — disabling for this turn", e)
                    progress = None

        msgs = self._session(session_key)
        if self._repair_tool_history(msgs):
            log.info("repaired invalid tool history for session %s", session_key)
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
        content, img_paths = self._store_user_images(user_text)
        um: dict = {"role": "user", "content": content}
        if img_paths:
            um["image_paths"] = img_paths
        msgs.append(um)
        self._log_msg(session_key, msgs[-1])
        self._trim(msgs)
        if self.compression is not None:
            await self._maybe_compact(session_key, msgs)
        tools = self.registry.openai_schema()
        nudged = False
        completed = 0

        async def chat(schema: list[dict] | None) -> LLMResult:
            try:
                result = await self.llm.chat(self._hydrate(msgs), schema)
            except Exception as exc:
                if not completed or user_id is None:
                    raise
                checkpoint = AnswerCheckpoint(
                    session_key, user_id, completed, time.monotonic() + ANSWER_RETRY_SECONDS)
                self._answer_checkpoints[session_key] = checkpoint
                raise AnswerUnavailable(checkpoint) from exc
            self._record_usage(session_key, result)
            return result

        for _ in range(self.cfg.max_tool_iterations):
            result = await chat(tools)
            if not result.tool_calls and tools:
                # Some endpoints serialise the call into the content as text
                # (<｜｜DSML｜｜ invoke …>). Execute it instead of showing markup.
                found = recover(result.content, known={t.name for t in self.registry.tools})
                if found.calls:
                    log.warning("llm: recovered %d text tool call(s): %s",
                                len(found.calls), ", ".join(c.name for c in found.calls))
                    result.tool_calls = found.calls
                    result.content = found.text
                elif has_markup(result.content) and not nudged:
                    # Markup naming a tool we do not have: one nudge, then give up
                    # rather than looping on the same mistake.
                    nudged = True
                    log.warning("llm: text tool call markup with no usable tool — retrying once")
                    msgs.append({"role": "system", "content": MARKUP_NUDGE})
                    continue
            if not result.tool_calls:
                reply = strip_markup(result.content).strip()
                return self._finish_reply(session_key, msgs, reply)
            am = self._assistant_tool_msg(result)
            msgs.append(am)
            self._log_msg(session_key, am)
            image_messages: list[dict] = []
            batch_done = 0
            in_dispatch = False
            try:
                for tc in result.tool_calls:
                    args_brief = ("[redacted]" if tc.name in {"memory_write", "plugin_create"}
                                  else _args_brief(tc.arguments))
                    log.info("tool call: %s(%s)", tc.name, args_brief)
                    await emit("call", f"🔧 {tc.name}({args_brief}) …")
                    args, missing = expand_secrets(tc.arguments, secrets)
                    if missing:
                        out = ("ERROR: secret(s) not found or expired (ask again "
                               "with ask_secret): " + ", ".join(missing))
                    else:
                        in_dispatch = True
                        out = await self.registry.dispatch(tc.name, args, is_admin)
                        in_dispatch = False
                    if cs is not None:
                        cs.tool(tc.name)
                    tool_msg = {"role": "tool", "tool_call_id": tc.id,
                                "content": out[: self.cfg.max_tool_output_chars]}
                    msgs.append(tool_msg)
                    self._log_msg(session_key, tool_msg)
                    batch_done += 1
                    completed += 1
                    paths = _image_paths(out)
                    if paths:
                        image_messages.append({"role": "user",
                                               "content": f"[images returned by {tc.name} — attached so you can see them]",
                                               "image_paths": paths})
                    mark = "⚠️" if out.startswith("ERROR") else "✅"
                    brief = ("[redacted]" if tc.name in {"memory_read", "plugin_read", "plugin_create"}
                             else _result_brief(out))
                    await emit("result", f"🔧 {tc.name}({args_brief}) {mark} {brief}")
            except (Exception, asyncio.CancelledError) as exc:
                remaining = result.tool_calls[batch_done:]
                for index, pending in enumerate(remaining):
                    tool_msg = {"role": "tool", "tool_call_id": pending.id, "content": (
                        "ERROR: tool interrupted; outcome unknown, do not assume it failed."
                        if index == 0 and in_dispatch else "ERROR: tool not run after batch interruption.")}
                    msgs.append(tool_msg)
                    self._log_msg(session_key, tool_msg)
                if not isinstance(exc, asyncio.CancelledError) and in_dispatch:
                    raise IncompleteToolBatch(remaining[0].name, completed, len(remaining) - 1) from exc
                raise
            finally:
                # User-role image attachments cannot interrupt a batch of tool results.
                msgs.extend(image_messages)
                for im in image_messages:
                    self._log_msg(session_key, im)
        # Tool budget exhausted: one final call with tools disabled so the
        # user still gets a real answer built from what was gathered.
        result = await chat(None)
        reply = (strip_markup(result.content or "").strip()
                 or "(stopped: too many tool iterations)")
        return self._finish_reply(session_key, msgs, reply)

    def _assistant_tool_msg(self, result: LLMResult) -> dict:
        return {
            "role": "assistant",
            "content": strip_markup(result.content or ""),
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
        cut = max(0, len(rest) - max(1, limit - int(has_system)))
        while cut < len(rest) and rest[cut].get("role") == "tool":
            cut += 1
        msgs[:] = ([msgs[0]] if has_system else []) + rest[cut:]
