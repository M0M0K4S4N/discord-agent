"""Track cancellable Discord turns outside the agent's session lock."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass


STOP_ACK = "หยุดแล้ว"
NO_ACTIVE_TURN = "ไม่มีงานที่หยุดได้ในห้องนี้"
_STOP_REQUEST = re.compile(
    r"(?:stop(?: now| please)?|หยุด(?:เลย|ก่อน|นะ(?:คะ)?|ครับ|ค่ะ|ได้แล้ว)?|พอแล้ว)[.!?…]*",
    re.IGNORECASE,
)


def is_stop_request(text: str, bot_id: int) -> bool:
    text = text.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "").strip()
    return _STOP_REQUEST.fullmatch(text) is not None


@dataclass
class _Turn:
    user_id: int | None
    stopped: bool = False


class SessionTurns:
    def __init__(self) -> None:
        self._sessions: dict[str, dict[asyncio.Task, _Turn]] = {}

    @contextmanager
    def track(self, key: str, user_id: int | None = None) -> Iterator[None]:
        task = asyncio.current_task()
        assert task is not None
        turns = self._sessions.setdefault(key, {})
        turn = turns[task] = _Turn(user_id)
        try:
            yield
        except asyncio.CancelledError:
            # Do not swallow a separate cancellation (for example, shutdown).
            if not turn.stopped or task.cancelling() != 1:
                raise
            task.uncancel()
        finally:
            del turns[task]
            if not turns:
                del self._sessions[key]

    def stop(self, key: str, user_id: int, *, is_admin: bool) -> bool:
        stopped = False
        for task, turn in self._sessions.get(key, {}).items():
            if (not turn.stopped and not task.cancelling()
                    and (is_admin or turn.user_id == user_id)):
                turn.stopped = task.cancel()
                stopped |= turn.stopped
        return stopped
