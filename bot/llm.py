"""Thin wrapper over any OpenAI-compatible /v1/chat/completions endpoint with tool calling."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from openai import AsyncOpenAI

from .config import LLMCfg


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class LLMClient:
    def __init__(self, cfg: LLMCfg, http_client=None):
        self.cfg = cfg
        kwargs: dict = {}
        if http_client is not None:
            kwargs["http_client"] = http_client
        self.client = AsyncOpenAI(base_url=cfg.base_url, api_key=cfg.api_key or "none", **kwargs)

    async def chat(self, messages: list[dict], tools: list[dict] | None) -> LLMResult:
        kwargs: dict = {"model": self.cfg.model, "messages": messages}
        if self.cfg.temperature is not None:
            kwargs["temperature"] = self.cfg.temperature
        if self.cfg.max_tokens is not None:
            kwargs["max_tokens"] = self.cfg.max_tokens
        if tools:
            kwargs["tools"] = tools
        resp = await self.client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message
        calls: list[ToolCall] = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(id=tc.id or "", name=tc.function.name or "", arguments=args))
        usage = getattr(resp, "usage", None)
        return LLMResult(
            content=msg.content or "",
            tool_calls=calls,
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
        )
