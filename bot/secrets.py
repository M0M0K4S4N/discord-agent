"""Transient secrets collected from the user through a Discord prompt.

Values live in memory only (never persisted, never logged) and are consumed
by the first tool call that references them. The LLM only ever sees the
``{{secret:name}}`` placeholder in its context; the raw value travels from
the popup straight into the store and straight into the dispatched tool
arguments.
"""

import json
import re
import time
from typing import Any

# Name charset mirrors the validation in bot/tools.py (_ask_secret).
SECRET_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,40}")
# Placeholder the model writes into tool arguments: {{secret:name}}
SECRET_PLACEHOLDER_RE = re.compile(r"\{\{secret:([A-Za-z0-9_.-]{1,40})\}\}")


class SecretStore:
    """In-memory name -> value map with a TTL and single-use consumption."""

    def __init__(self, ttl: float = 600.0, clock=time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._vals: dict[str, tuple[float, str]] = {}
        self._closed = False

    def new_scope(self) -> "SecretStore":
        return SecretStore(ttl=self._ttl, clock=self._clock)

    def close(self) -> None:
        self._closed = True
        self._vals.clear()

    def put(self, name: str, value: str) -> bool:
        if self._closed:
            return False
        self._vals[name] = (self._clock() + self._ttl, value)
        return True

    def peek(self, name: str) -> str | None:
        """Read without consuming; None when unknown/expired."""
        item = self._vals.get(name)
        if item is None:
            return None
        expires, value = item
        if expires < self._clock():
            return None
        return value

    def take(self, name: str) -> str | None:
        """Pop the value, or None when unknown/expired. One read consumes it."""
        item = self._vals.pop(name, None)
        if item is None:
            return None
        expires, value = item
        if expires < self._clock():
            return None
        return value

    def __len__(self) -> int:
        now = self._clock()
        return sum(1 for expires, _ in self._vals.values() if expires >= now)


def expand_secrets(args: dict, store: SecretStore | None) -> tuple[dict, list[str]]:
    """Return (args, missing): placeholders replaced by stored values.

    Missing/expired names keep their placeholder in the returned args and are
    listed in ``missing`` so the caller can refuse the dispatch without ever
    logging a value. Untouched args are passed through by reference.
    """
    try:
        if "{{secret:" not in json.dumps(args, ensure_ascii=False):
            return args, []
    except (TypeError, ValueError):
        return args, []

    missing: list[str] = []
    found: dict[str, str] = {}  # per-call cache: every occurrence gets the same value

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            def sub(match: re.Match) -> str:
                name = match.group(1)
                if name not in found and name not in missing:
                    resolved = store.peek(name) if store is not None else None
                    if resolved is None:
                        missing.append(name)
                    else:
                        found[name] = resolved
                return found[name] if name in found else match.group(0)
            return SECRET_PLACEHOLDER_RE.sub(sub, value)
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    out = walk(args)
    if store is not None:
        for name in found:
            store.take(name)  # the whole call consumed its names once
    return out, sorted(set(missing))
