"""Recover tool calls that a model emitted as plain text instead of a tool-call.

Some endpoints (DeepSeek family in particular) occasionally serialise a tool call
into the assistant *content* as markup:

    <｜｜DSML｜｜ tool_calls>
    <｜｜DSML｜｜ invoke name="redmine_status">
    <｜｜DSML｜｜ parameter name="project" string="true">agile</｜｜DSML｜｜ parameter>
    </｜｜DSML｜｜ invoke>
    </｜｜DSML｜｜ tool_calls>

The model then stops, because nothing executed. Recovering the call from the text
keeps the turn alive instead of showing markup to the user in Discord.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field

from .llm import ToolCall

_BARS = r"[|｜]{1,2}"


def _tag(name: str) -> str:
    # Matches <｜｜DSML｜｜ name ...> and </｜｜DSML｜｜ name> (bars/space variants included).
    return rf"<\s*/?\s*{_BARS}\s*DSML\s*{_BARS}\s*{name}\b"


_INVOKE = re.compile(
    _tag("invoke") + r"(?P<attrs>[^>]*)>(?P<body>.*?)" + _tag("invoke") + r"\s*>",
    re.S | re.I,
)
_PARAM = re.compile(
    _tag("parameter") + r"(?P<attrs>[^>]*?)(?:/>|>(?P<body>.*?)" + _tag("parameter") + r"\s*>)",
    re.S | re.I,
)
_ATTR_NAME = re.compile(r"""name\s*=\s*["']([^"']*)["']""")
_ATTR_STRING = re.compile(r"""string\s*=\s*["'](true|false)["']""", re.I)
_ANY_TAG = re.compile(rf"<\s*/?\s*{_BARS}\s*DSML\s*{_BARS}[^>]*>", re.I)
# Qwen-style <tool_call>{"name": .., "arguments": {..}}</tool_call>
_JSON_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S | re.I)
_TOOL_CALL_TAG = re.compile(r"</?tool_call>", re.I)


@dataclass
class Recovered:
    calls: list[ToolCall] = field(default_factory=list)
    text: str = ""


def has_markup(text: str) -> bool:
    """True when the text contains serialised tool-call markup."""
    return bool(text) and bool(_ANY_TAG.search(text) or _TOOL_CALL_TAG.search(text))


def strip_markup(text: str) -> str:
    """Remove tool-call markup so a raw tag never reaches the user."""
    if not text:
        return text
    text = _INVOKE.sub("", text)
    text = _JSON_CALL.sub("", text)
    text = _ANY_TAG.sub("", text)
    text = _TOOL_CALL_TAG.sub("", text)
    # A truncated call (no closing invoke) still must not leak parameter bodies.
    text = re.sub(_tag("invoke") + r"[^\n]*$", "", text, flags=re.I)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _coerce(raw: str, attrs: str) -> object:
    flag = _ATTR_STRING.search(attrs)
    if flag and flag.group(1).lower() == "true":
        return raw
    stripped = raw.strip()
    if not stripped:
        return ""
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return stripped


def _arguments(body: str) -> dict:
    body = body.strip()
    if body.startswith("{"):
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    args: dict = {}
    for m in _PARAM.finditer(body):
        name = _ATTR_NAME.search(m.group("attrs") or "")
        if not name:
            continue
        args[name.group(1)] = _coerce(m.group("body") or "", m.group("attrs") or "")
    return args


def recover(content: str, known: Collection[str] | None = None) -> Recovered:
    """Extract text-serialised tool calls; keep the surrounding prose.

    ``known`` is the set of callable names — anything else is not executed, so a
    hallucinated name can never trigger a tool.
    """
    if not content or ("DSML" not in content and "<tool_call>" not in content.lower()):
        return Recovered(text=content or "")

    calls: list[ToolCall] = []
    for m in _INVOKE.finditer(content):
        name_m = _ATTR_NAME.search(m.group("attrs") or "")
        if not name_m:
            continue
        name = name_m.group(1).strip()
        if known is not None and name not in known:
            continue
        calls.append(ToolCall(id=f"call_{uuid.uuid4().hex[:12]}", name=name,
                              arguments=_arguments(m.group("body") or "")))

    for m in _JSON_CALL.finditer(content):
        try:
            obj = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        name = str(obj.get("name") or "").strip()
        if not name or (known is not None and name not in known):
            continue
        args = obj.get("arguments", obj.get("parameters", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        calls.append(ToolCall(id=f"call_{uuid.uuid4().hex[:12]}", name=name,
                              arguments=args if isinstance(args, dict) else {}))

    return Recovered(calls=calls, text=strip_markup(content))
