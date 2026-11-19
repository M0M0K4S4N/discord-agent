"""Identity files: SYSTEM.md (system prompt) and SOUL.md (persona)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("identity")


@dataclass
class Identity:
    system_md: str = ""  # raw SYSTEM.md text ("" = not set -> config default)
    soul_md: str = ""  # raw SOUL.md text ("" = not set)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError as e:
        log.warning("could not read %s: %s", path, e)
        return ""


class IdentityStore:
    """Reads SYSTEM.md / SOUL.md from configurable paths; /reload re-reads them."""

    def __init__(self, system_path: Path, soul_path: Path):
        self.system_path = system_path
        self.soul_path = soul_path
        self.current = Identity()
        self.reload()

    def reload(self) -> Identity:
        self.current = Identity(system_md=_read(self.system_path), soul_md=_read(self.soul_path))
        parts = []
        if self.current.system_md:
            parts.append("SYSTEM.md")
        if self.current.soul_md:
            parts.append("SOUL.md")
        log.info("identity: %s", " + ".join(parts) if parts else "defaults")
        return self.current

    @property
    def label(self) -> str:
        parts = []
        if self.current.system_md:
            parts.append("SYSTEM")
        if self.current.soul_md:
            parts.append("SOUL")
        return "+".join(parts) or "defaults"
