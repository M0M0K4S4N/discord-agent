"""Usage counters for /stats: per-channel/thread, persisted as JSON files."""

from __future__ import annotations

import json
import logging
import platform
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("stats")


def _ram_mb() -> float:
    """Peak RSS of this process, in MB (stdlib only: resource module)."""
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # ru_maxrss is bytes on macOS, KiB on Linux
        scale = 1024 * 1024 if platform.system() == "Darwin" else 1024
        return rss / scale
    except Exception:
        return 0.0


def _safe_key(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:80]


@dataclass
class ChannelStats:
    """Counters for one Discord channel/thread."""

    messages: int = 0
    replies: int = 0
    errors: int = 0
    llm_calls: int = 0
    compactions: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: Counter = field(default_factory=Counter)
    first_seen: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def tool(self, name: str) -> None:
        self.tool_calls[name] += 1

    def usage(self, prompt: int | None, completion: int | None) -> None:
        if prompt is not None:
            self.prompt_tokens += prompt
        if completion is not None:
            self.completion_tokens += completion

    def merge(self, other: "ChannelStats") -> None:
        self.messages += other.messages
        self.replies += other.replies
        self.errors += other.errors
        self.llm_calls += other.llm_calls
        self.compactions += other.compactions
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.tool_calls.update(other.tool_calls)
        self.first_seen = min(self.first_seen, other.first_seen)
        self.updated_at = max(self.updated_at, other.updated_at)

    def to_json(self) -> dict:
        return {
            "messages": self.messages, "replies": self.replies, "errors": self.errors,
            "llm_calls": self.llm_calls, "compactions": self.compactions,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tool_calls": dict(self.tool_calls),
            "first_seen": self.first_seen, "updated_at": self.updated_at,
        }

    @classmethod
    def from_json(cls, data: dict) -> "ChannelStats":
        return cls(
            messages=int(data.get("messages", 0)),
            replies=int(data.get("replies", 0)),
            errors=int(data.get("errors", 0)),
            llm_calls=int(data.get("llm_calls", 0)),
            compactions=int(data.get("compactions", 0)),
            prompt_tokens=int(data.get("prompt_tokens", 0)),
            completion_tokens=int(data.get("completion_tokens", 0)),
            tool_calls=Counter(data.get("tool_calls") or {}),
            first_seen=float(data.get("first_seen") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
        )


class Stats:
    """Per-channel stats with optional JSON persistence; process-level info in render()."""

    def __init__(self, dir: Path | None = None):
        self.dir = dir  # None = keep stats in memory only
        self.started_at = time.time()
        self._channels: dict[str, ChannelStats] = {}

    def _file(self, key: str) -> Path:
        return self.dir / f"{_safe_key(key)}.json"

    def for_channel(self, key: str) -> ChannelStats:
        if key not in self._channels:
            cs = ChannelStats()
            if self.dir is not None:
                f = self._file(key)
                if f.exists():
                    try:
                        cs = ChannelStats.from_json(json.loads(f.read_text(encoding="utf-8")))
                    except Exception:
                        log.warning("could not load stats for %s; starting fresh", key)
            self._channels[key] = cs
        return self._channels[key]

    def save(self, key: str) -> None:
        if self.dir is None or key not in self._channels:
            return
        cs = self._channels[key]
        cs.updated_at = time.time()
        f = self._file(key)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(cs.to_json(), ensure_ascii=False), encoding="utf-8")

    def totals(self) -> ChannelStats:
        t = ChannelStats()
        if self.dir is not None:  # include channels not touched this session
            for f in self.dir.glob("*.json"):
                t.merge(self.for_channel(f.stem))
        else:
            for cs in self._channels.values():
                t.merge(cs)
        return t

    def channel_count(self) -> int:
        if self.dir is not None:
            return len(list(self.dir.glob("*.json")))
        return len(self._channels)

    def render(self, model: str = "?", current: str | None = None) -> str:
        ram = _ram_mb()
        ram_s = f"{ram:.1f}" if ram else "?"
        lines = [f"uptime {self.uptime()} | model `{model}` | ram {ram_s} MB (peak)"]
        if current is not None:
            cs = self.for_channel(current)
            tools = ", ".join(f"{n} ×{c}" for n, c in cs.tool_calls.most_common()) or "none"
            lines += [
                f"this channel: messages {cs.messages} | replies {cs.replies} | errors {cs.errors}",
                f"llm calls {cs.llm_calls} | compactions {cs.compactions} | tokens in {cs.prompt_tokens:,} / out {cs.completion_tokens:,}",
                f"tools: {tools}",
            ]
        t = self.totals()
        lines.append(
            f"all channels ({self.channel_count()}): messages {t.messages} | replies {t.replies} | "
            f"errors {t.errors} | llm calls {t.llm_calls} | compactions {t.compactions} | "
            f"tokens in {t.prompt_tokens:,} / out {t.completion_tokens:,}")
        return "\n".join(lines)

    def uptime(self) -> str:
        s = int(time.time() - self.started_at)
        h, rem = divmod(s, 3600)
        m, _ = divmod(rem, 60)
        return f"{h}h{m:02d}m" if h else f"{m}m{s % 60:02d}s"
