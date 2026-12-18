"""Discovering and loading skills: SKILL.md files across the bundled/personal/project roots."""

import pytest

from seedagent import skills, state
from seedagent.common import ToolError


def make_skill(root, folder_name, *, name=None, description="a skill", body="Do the thing."):
    folder = root / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    header = f"name: {name}\n" if name else ""
    (folder / "SKILL.md").write_text(f"---\n{header}description: {description}\n---\n\n{body}", encoding="utf-8")
    return folder


@pytest.fixture
def roots(workspace, monkeypatch, tmp_path):
    """Empty bundled/personal/project skill roots, wired the way skill_roots() looks them up."""
    bundled, personal = tmp_path / "bundled-skills", tmp_path / "personal-skills"
    bundled.mkdir()
    personal.mkdir()
    monkeypatch.setattr(skills, "BUNDLED_SKILLS", bundled)
    monkeypatch.setattr(skills, "PERSONAL_SKILLS", personal)
    monkeypatch.setattr(state, "skills", {})
    project = state.workspace / ".agent" / "skills"
    project.mkdir(parents=True)
    return bundled, personal, project


def test_discover_skills_across_roots_with_override_precedence(roots):
    bundled, personal, project = roots
    make_skill(bundled, "writer", description="writes things")
    make_skill(personal, "writer", description="a personal override of the same skill")  # same name: wins over bundled
    make_skill(project, "reviewer", description="reviews things")
    found = skills.discover_skills()
    assert set(found) == {"writer", "reviewer"}
    assert skills.read_skill_header(found["writer"])["description"] == "a personal override of the same skill"


def test_tool_load_skill_returns_the_file_and_picks_up_a_skill_added_later(roots):
    bundled, personal, project = roots
    state.skills = skills.discover_skills()
    assert state.skills == {}
    make_skill(project, "late-arrival", description="added after the session started", body="Follow these steps.")
    text = skills.tool_load_skill("late-arrival")
    assert "Follow these steps." in text and "added after the session started" in text


def test_tool_load_skill_explains_an_unknown_name(roots):
    with pytest.raises(ToolError) as raised:
        skills.tool_load_skill("nope")
    assert "Unknown skill 'nope'" in str(raised.value) and "none" in str(raised.value)


def test_tool_load_skill_recovers_when_a_known_skill_is_removed_after_discovery(roots):
    bundled, personal, project = roots
    folder = make_skill(project, "temporary", description="will be removed")
    state.skills = skills.discover_skills()
    assert "temporary" in state.skills
    (folder / "SKILL.md").unlink()
    folder.rmdir()
    with pytest.raises(ToolError) as raised:
        skills.tool_load_skill("temporary")
    assert "no longer available" in str(raised.value)
    assert "temporary" not in state.skills  # the stale entry is gone, not left to fail the same way again


def test_tool_load_skill_recovers_when_a_known_skill_moves_to_a_new_folder(roots):
    bundled, personal, project = roots
    old = make_skill(project, "mover", name="mover", description="about to move")
    state.skills = skills.discover_skills()
    assert "mover" in state.skills
    (old / "SKILL.md").unlink()
    old.rmdir()
    make_skill(project, "mover-renamed", name="mover", description="moved to a new folder", body="New home.")
    text = skills.tool_load_skill("mover")  # same declared name, different folder: the stale path is replaced, not just dropped
    assert "New home." in text
