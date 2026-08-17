"""Every attached skill is injected WITH its folder path on disk.

A skill is a folder, not just its SKILL.md. Skills like ui-ux-pro-max ship
scripts/, references/ and data/, and their markdown tells the agent to run or
read them — but the pipeline only ever injected the markdown. On a real run
(ticket e8e69c9d, 2026-08-16) the coder spent roughly six rounds and 3.5 minutes
on `ls ~/.claude/skills` and `find / -maxdepth 6 -name "ui-ux-pro-max"` before it
could run the skill's own search script.

The path now comes from SkillsManager.skill_dir(), so it works for every skill
the manager can resolve — imported, user-created, or anything added later
through the skills UI — not a hardcoded list.
"""

import os

import pytest

import src.constants as constants
import src.ticket_pipeline as tp
from services.memory.skills import SkillsManager


@pytest.fixture
def skill_lib(tmp_path, monkeypatch):
    """A skill folder with a script + reference beside its SKILL.md."""
    root = tmp_path / "skills" / "imported" / "demo-skill"
    (root / "scripts").mkdir(parents=True)
    (root / "references").mkdir()
    (root / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: \"Demo.\"\n---\n\n"
        "# Demo\nRun `python scripts/search.py <query>` for the rules.\n",
        encoding="utf-8")
    (root / "scripts" / "search.py").write_text("print('hi')\n", encoding="utf-8")
    (root / "references" / "rules.md").write_text("# Rules\n", encoding="utf-8")
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    return str(tmp_path), str(root)


# ── SkillsManager.skill_dir ──────────────────────────────────────────────────
def test_skill_dir_resolves_the_folder(skill_lib):
    data_dir, root = skill_lib
    assert SkillsManager(data_dir).skill_dir("demo-skill") == root


def test_skill_dir_is_none_for_unknown_names(skill_lib):
    data_dir, _ = skill_lib
    assert SkillsManager(data_dir).skill_dir("no-such-skill") is None


def test_skill_dir_is_owner_scoped(skill_lib):
    """Same scoping as read_skill_md — a path is a disclosure too."""
    data_dir, _ = skill_lib
    sm = SkillsManager(data_dir)
    assert sm.skill_dir("demo-skill") is not None
    assert sm.skill_dir("demo-skill", owner="someone-else") is None


def test_refactor_preserved_read_and_traversal_refusal(skill_lib):
    """read_skill_md/read_skill_reference now share _find_skill_file."""
    data_dir, _ = skill_lib
    sm = SkillsManager(data_dir)
    assert "Run `python scripts/search.py" in (sm.read_skill_md("demo-skill") or "")
    assert sm.read_skill_reference("demo-skill", "references/rules.md") == "# Rules\n"
    assert sm.read_skill_reference("demo-skill", "../../../etc/passwd") is None
    assert sm.read_skill_reference("demo-skill", ".") is None
    assert sm.read_skill_md("no-such-skill") is None


# ── Injection into the stage prompts ─────────────────────────────────────────
@pytest.mark.parametrize("stage", ["coder", "reviewer"])
def test_full_text_stages_get_the_folder_path(skill_lib, stage):
    _, root = skill_lib
    block = tp._skills_context(stage, ["demo-skill"], None)
    assert root in block, f"{stage} was given the skill text without its folder path"
    assert "scripts/" in block, "nothing tells the agent the folder holds runnable files"


def test_formulator_gets_the_path_too(skill_lib):
    """It only gets names, but it can still read the folder to write a better spec."""
    _, root = skill_lib
    block = tp._skills_context("formulator", ["demo-skill"], None)
    assert "demo-skill" in block and root in block


def test_path_is_marked_read_only(skill_lib):
    """The coder has write tools; a skill is the user's asset, not its scratchpad."""
    block = tp._skills_context("coder", ["demo-skill"], None)
    assert "READ-ONLY" in block


def test_unresolvable_skill_does_not_break_injection(skill_lib):
    """A renamed or deleted skill must not take the whole block down."""
    _, root = skill_lib
    block = tp._skills_context("coder", ["demo-skill", "ghost-skill"], None)
    assert root in block, "the resolvable skill should still be injected in full"
    assert "ghost-skill" not in block


def test_no_skills_still_returns_empty(skill_lib):
    assert tp._skills_context("coder", [], None) == ""
    assert tp._skills_context("formulator", [], None) == ""


def test_works_for_any_category_not_a_hardcoded_list(tmp_path, monkeypatch):
    """Skills added later through the UI land in other category folders."""
    made = []
    for category in ("general", "imported"):
        root = tmp_path / "skills" / category / f"{category}-skill"
        root.mkdir(parents=True)
        (root / "SKILL.md").write_text(
            f"---\nname: {category}-skill\ndescription: \"D.\"\n---\n\n# X\n", encoding="utf-8")
        made.append((f"{category}-skill", str(root)))
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    block = tp._skills_context("coder", [n for n, _ in made], None)
    for name, root in made:
        assert root in block, f"{name} injected without its path"


def test_injected_path_actually_exists(skill_lib):
    """A path the agent cannot cd into is worse than none."""
    block = tp._skills_context("coder", ["demo-skill"], None)
    _, root = skill_lib
    assert os.path.isdir(root)
    assert os.path.isfile(os.path.join(root, "scripts", "search.py"))
    assert root in block
