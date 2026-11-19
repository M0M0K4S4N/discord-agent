from pathlib import Path

from bot.skills import SkillRegistry


def _write_skill(root: Path, folder: str, name: str | None, desc: str, body: str = "do things") -> None:
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    fm = f"name: {name}\ndescription: {desc}" if name else f"description: {desc}"
    (d / "SKILL.md").write_text(f"---\n{fm}\n---\n\n{body}\n", encoding="utf-8")


def test_parse_and_catalog(tmp_path):
    root = tmp_path / "skills"
    _write_skill(root, "notes", "notes", "Save notes for later", body="THE-BODY")
    reg = SkillRegistry([root])
    assert reg.reload() == 1
    assert "notes" in reg.catalog()
    assert reg.get("notes").startswith("# skill: notes")
    assert "THE-BODY" in reg.get("notes")
    assert reg.get("missing") is None


def test_folder_name_fallback_and_plain_markdown(tmp_path):
    root = tmp_path / "skills"
    d = root / "plain"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("Just instructions, no frontmatter.", encoding="utf-8")
    reg = SkillRegistry([root])
    assert reg.reload() == 1
    assert reg.skills["plain"].body.startswith("Just instructions")


def test_hot_reload(tmp_path):
    root = tmp_path / "skills"
    _write_skill(root, "a", "alpha", "A")
    reg = SkillRegistry([root])
    assert reg.reload() == 1
    _write_skill(root, "b", "beta", "B")
    assert reg.reload() == 2
    assert reg.names() == ["alpha", "beta"]
