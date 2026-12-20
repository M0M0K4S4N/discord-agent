"""Admin operations for Markdown skills in configured registry roots."""

import hashlib
import re
from pathlib import Path

import yaml

from .skills import FRONTMATTER, SkillRegistry
from .text_files import replace_text

ACTIVE = "SKILL.md"
DISABLED = ".SKILL.md.disabled"
MAX_BYTES = 256 * 1024
KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class Conflict(ValueError):
    pass


def metadata(content: str) -> tuple[str, str]:
    match = FRONTMATTER.match(content)
    if not match:
        raise ValueError("Add YAML frontmatter with name and description.")
    try:
        values = yaml.safe_load(match[1])
    except yaml.YAMLError:
        raise ValueError("Invalid YAML frontmatter.") from None
    if not isinstance(values, dict):
        raise ValueError("Frontmatter must contain name and description.")
    name, desc = values.get("name"), values.get("description")
    if not isinstance(name, str) or not name.strip() or not isinstance(desc, str) or not desc.strip():
        raise ValueError("Name and description must be non-empty strings.")
    return name.strip(), desc.strip()


class SkillAdmin:
    def __init__(self, registry: SkillRegistry):
        self.registry = registry

    @staticmethod
    def identifier(path: Path) -> str:
        return hashlib.sha256(str(path.parent / ACTIVE).encode()).hexdigest()

    def files(self) -> dict[str, Path]:
        files: dict[str, Path] = {}
        for directory in self.registry.dirs:
            root = directory.resolve()
            for folder in [root, *sorted(root.glob("*/"))]:
                if folder != root and (folder.is_symlink() or not folder.is_dir()):
                    continue
                active, disabled = folder / ACTIVE, folder / DISABLED
                for path in (active, disabled):
                    if path.is_file() and not path.is_symlink():
                        files[self.identifier(path)] = path
                        break
        return files

    @staticmethod
    def state(path: Path) -> dict:
        with path.open("rb") as file:
            raw = file.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Skill file exceeds 256 KiB.")
        content = raw.decode("utf-8")
        try:
            name, desc = metadata(content)
        except ValueError:
            name, desc = path.parent.name, ""
        return {"id": SkillAdmin.identifier(path), "name": name, "description": desc,
                "enabled": path.name == ACTIVE, "content": content,
                "revision": hashlib.sha256(path.name.encode() + b"\0" + raw).hexdigest()}

    def list(self) -> list[dict]:
        result = []
        for path in self.files().values():
            try:
                row = self.state(path)
            except (ValueError, OSError):
                row = {"id": self.identifier(path), "name": path.parent.name,
                       "description": "Cannot open this skill file.", "enabled": path.name == ACTIVE}
            row.pop("content", None)
            row.pop("revision", None)
            result.append(row)
        return sorted(result, key=lambda row: row["name"].casefold())

    def _validate(self, content: str, current: Path | None = None) -> None:
        if len(content.encode("utf-8")) > MAX_BYTES:
            raise ValueError("Skill file exceeds 256 KiB.")
        name, _ = metadata(content)
        if any(s.name == name and s.path.resolve() != current for s in self.registry.skills.values()):
            raise Conflict("An enabled skill already uses this name.")
        for path in self.files().values():
            if path == current:
                continue
            try:
                other = self.state(path)["name"]
            except (ValueError, OSError):
                continue
            if name == other:
                raise Conflict("Another skill already uses this name.")

    def create(self, key: str, content: str) -> dict:
        if not KEY.fullmatch(key):
            raise ValueError("Use 1–64 lowercase letters, digits, hyphens or underscores for the folder.")
        if not self.registry.dirs:
            raise ValueError("No skill directory configured.")
        self._validate(content)
        folder = self.registry.dirs[0].resolve() / key
        folder.parent.mkdir(parents=True, exist_ok=True)
        try:
            folder.mkdir()
        except FileExistsError:
            raise Conflict("Skill folder already exists.") from None
        path = folder / ACTIVE
        replace_text(path, content)
        self.registry.reload()
        return self.state(path)

    def update(self, path: Path, body: dict) -> dict:
        state = self.state(path)
        if body.get("revision") != state["revision"]:
            raise Conflict("Skill changed. Copy your draft before reloading.")
        if "content" in body:
            if not isinstance(body["content"], str) or "enabled" in body:
                raise ValueError("Send either content or enabled.")
            self._validate(body["content"], path)
            if body["content"] != state["content"]:
                replace_text(path, body["content"])
        elif type(body.get("enabled")) is bool:
            if body["enabled"] != state["enabled"]:
                target = path.with_name(ACTIVE if body["enabled"] else DISABLED)
                if target.exists() or target.is_symlink():
                    raise Conflict("A skill file already occupies the destination.")
                if body["enabled"]:
                    self._validate(state["content"], path)
                path.rename(target)
                path = target
        else:
            raise ValueError("Send either content or enabled.")
        self.registry.reload()
        return self.state(path)
