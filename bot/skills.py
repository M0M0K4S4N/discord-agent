"""Skills = folders with SKILL.md (YAML frontmatter + markdown body), hot-reloadable.

The catalog (name + description) is injected into the system prompt; the agent loads
the full body on demand through the `read_skill` tool (progressive disclosure).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

log = logging.getLogger("skills")

FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)


@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: Path


class SkillRegistry:
    def __init__(self, dirs: list[Path]):
        self.dirs = [Path(d) for d in dirs]
        self.skills: dict[str, Skill] = {}

    def reload(self) -> int:
        skills: dict[str, Skill] = {}
        for d in self.dirs:
            if not d.exists():
                continue
            candidates = sorted(d.glob("*/SKILL.md")) + sorted(d.glob("SKILL.md"))
            for path in candidates:
                skill = self._parse(path)
                if skill:
                    skills[skill.name] = skill
        self.skills = skills
        log.info("loaded %d skills", len(skills))
        return len(skills)

    def _parse(self, path: Path) -> Skill | None:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            log.warning("cannot read %s: %s", path, e)
            return None
        meta: dict = {}
        body = text
        m = FRONTMATTER.match(text)
        if m:
            try:
                loaded = yaml.safe_load(m.group(1)) or {}
                if isinstance(loaded, dict):
                    meta = loaded
            except yaml.YAMLError as e:
                log.warning("bad frontmatter in %s: %s", path, e)
            body = text[m.end():]
        raw_name = meta.get("name")
        if not raw_name:
            raw_name = path.parent.name if path.parent != path else path.stem
        name = str(raw_name).strip()
        if not name:
            return None
        description = str(meta.get("description") or "").strip()
        return Skill(name=name, description=description, body=body.strip(), path=path)

    def catalog(self) -> str:
        return "\n".join(f"- **{s.name}** — {s.description}" for s in self.skills.values())

    def get(self, name: str) -> str | None:
        s = self.skills.get(name)
        return f"# skill: {s.name}\n\n{s.body}" if s else None

    def names(self) -> list[str]:
        return list(self.skills)
