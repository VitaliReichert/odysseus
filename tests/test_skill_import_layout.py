"""Skill URL importer — which SKILL.md wins and where its assets land."""
import os

import pytest

from services.memory.skill_importer import SkillImportError, pick_skill_md
from services.memory.skills import SkillsManager

SKILL_MD = """---
name: ui-ux-pro-max
description: "Design intelligence."
---

# UI/UX Pro Max

Run `scripts/search.py` from this skill's own directory.
"""


def _bundle(prefix: str = ".claude/skills/ui-ux-pro-max") -> dict:
    return {
        f"{prefix}/SKILL.md": SKILL_MD,
        f"{prefix}/scripts/search.py": "print('hi')\n",
        f"{prefix}/data/colors.csv": "name,hex\n",
        f"{prefix}/references/pro-rules.md": "# rules\n",
    }


def test_pick_skill_md_prefers_shallowest():
    files = {
        "SKILL.md": SKILL_MD,
        "examples/demo/SKILL.md": "# nested\n",
    }
    rel, content = pick_skill_md(files)
    assert rel == "SKILL.md"
    assert content == SKILL_MD


def test_pick_skill_md_rejects_multi_skill_repo():
    files = {
        ".claude/skills/banner-design/SKILL.md": "# banner\n",
        ".claude/skills/brand/SKILL.md": "# brand\n",
        ".claude/skills/ui-ux-pro-max/SKILL.md": SKILL_MD,
    }
    with pytest.raises(SkillImportError, match="several skills"):
        pick_skill_md(files)


def test_pick_skill_md_requires_one():
    with pytest.raises(SkillImportError, match="no SKILL.md"):
        pick_skill_md({"README.md": "# nope\n"})


def test_import_reroots_bundle_at_skill_dir(tmp_path):
    sm = SkillsManager(str(tmp_path))
    entry = sm.import_bundle_from_files(_bundle(), owner="admin")

    skill_dir = os.path.join(str(tmp_path), "skills", "imported", "ui-ux-pro-max")
    assert entry["name"] == "ui-ux-pro-max"
    # Assets sit directly under the skill dir, exactly as the SKILL.md
    # references them — not behind a `.claude/skills/<name>/` tail.
    assert os.path.isfile(os.path.join(skill_dir, "scripts", "search.py"))
    assert os.path.isfile(os.path.join(skill_dir, "data", "colors.csv"))
    assert os.path.isfile(os.path.join(skill_dir, "references", "pro-rules.md"))
    assert not os.path.exists(os.path.join(skill_dir, ".claude"))


def test_import_drops_files_outside_the_skill_dir(tmp_path):
    sm = SkillsManager(str(tmp_path))
    files = _bundle()
    files["README.md"] = "# repo readme\n"
    files[".claude-plugin/plugin.json"] = "{}\n"
    sm.import_bundle_from_files(files, owner="admin")

    skill_dir = os.path.join(str(tmp_path), "skills", "imported", "ui-ux-pro-max")
    assert not os.path.exists(os.path.join(skill_dir, "README.md"))
    assert not os.path.exists(os.path.join(skill_dir, ".claude-plugin"))


def test_import_keeps_flat_root_bundle(tmp_path):
    sm = SkillsManager(str(tmp_path))
    sm.import_bundle_from_files(
        {"SKILL.md": SKILL_MD, "references/pro-rules.md": "# rules\n"},
        owner="admin",
    )

    skill_dir = os.path.join(str(tmp_path), "skills", "imported", "ui-ux-pro-max")
    assert os.path.isfile(os.path.join(skill_dir, "references", "pro-rules.md"))


def test_import_normalizes_skill_md_frontmatter(tmp_path):
    sm = SkillsManager(str(tmp_path))
    sm.import_bundle_from_files(
        _bundle(), owner="admin", source_url="https://github.com/o/r"
    )

    path = os.path.join(
        str(tmp_path), "skills", "imported", "ui-ux-pro-max", "SKILL.md"
    )
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    assert "owner: admin" in text
    assert "Imported from https://github.com/o/r" in text
