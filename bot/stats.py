"""In-memory usage counters shown by /stats (they reset on restart)."""

from __future__ import annotations

import platform
import time
from collections import Counter
from dataclasses import dataclass, field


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


@dataclass
class Stats:
    started_at: float = field(default_factory=time.time)
    messages: int = 0
    replies: int = 0
    errors: int = 0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: Counter = field(default_factory=Counter)

    def tool(self, name: str) -> None:
        self.tool_calls[name] += 1

    def usage(self, prompt: int | None, completion: int | None) -> None:
        if prompt is not None:
            self.prompt_tokens += prompt
        if completion is not None:
            self.completion_tokens += completion

    def uptime(self) -> str:
        s = int(time.time() - self.started_at)
        h, rem = divmod(s, 3600)
        m, _ = divmod(rem, 60)
        return f"{h}h{m:02d}m" if h else f"{m}m{s % 60:02d}s"

    def render(self, model: str = "?") -> str:
        tools = ", ".join(f"{n} ×{c}" for n, c in self.tool_calls.most_common()) or "none"
        return (
            f"uptime {self.uptime()} | model `{model}` | ram {self._ram_cache()} MB (peak)\n"
            f"messages {self.messages} | replies {self.replies} | errors {self.errors}\n"
            f"llm calls {self.llm_calls} | tokens in {self.prompt_tokens:,} / out {self.completion_tokens:,}\n"
            f"tools: {tools}"
        )

    @staticmethod
    def _ram_cache() -> str:
        v = _ram_mb()
        return f"{v:.1f}" if v else "?"
