"""Every stage is told its shell already starts in the workspace.

`agent_cwd()` has spawned bash/python with cwd set to the active workspace since
June, and `execute_tool_block` pins PWD to match — but no stage prompt mentioned
it. Handed a bare path and nothing else, the agents drew the only conclusion
available to them and prefixed `cd /app/workspace/odysseus &&` to every command
for entire runs. Harmless, pure noise, and it read from the transcripts as if
the workspace confinement were not working at all.

The cwd is a fact the harness establishes, so it is the harness's to state.
These tests keep all three stages saying it, and keep the claim true.
"""

import os

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)
import src.ticket_pipeline as tp
import src.tool_execution as te

WS = "/tmp/ws-example"
STAGES = ("formulator", "coder", "reviewer")


def _snap(**over):
    snap = {"title": "Do the thing", "description": "## Goal\nDo it.",
            "comments": [], "group": None, "skills": []}
    snap.update(over)
    return snap


@pytest.mark.parametrize("stage", STAGES)
def test_every_stage_is_told_not_to_cd(stage):
    msg = tp._build_user_message(stage, _snap(), WS, None)
    assert WS in msg, "the stage still needs the path itself"
    assert tp._CWD_NOTE in msg, f"{stage} is handed a path with no cwd context"


@pytest.mark.parametrize("stage", STAGES)
def test_the_note_sits_with_the_path_not_somewhere_else(stage):
    """It has to be read together with the path, or it does not land."""
    msg = tp._build_user_message(stage, _snap(), WS, None)
    note_at, path_at = msg.index(tp._CWD_NOTE), msg.index(WS)
    assert abs(path_at - note_at) < 200, "the note drifted away from the path"


def test_the_note_is_not_claimed_when_there_is_no_workspace():
    """The formulator may run without one — promising a cwd that was never
    bound would be worse than saying nothing."""
    msg = tp._build_user_message("formulator", _snap(), None, None)
    assert tp._CWD_NOTE not in msg


def test_the_note_is_true(tmp_path):
    """The claim is only worth making while the harness actually honours it."""
    token = te._active_workspace.set(str(tmp_path))
    try:
        assert te.agent_cwd() == str(tmp_path)
    finally:
        te._active_workspace.reset(token)


def test_a_missing_workspace_dir_falls_back_rather_than_crashing():
    """agent_cwd's documented fallback: a configured-but-deleted path must not
    leave the agent with no shell at all."""
    token = te._active_workspace.set("/nonexistent/workspace/path")
    try:
        cwd = te.agent_cwd()
        assert cwd != "/nonexistent/workspace/path"
        assert os.path.isdir(cwd)
    finally:
        te._active_workspace.reset(token)


def test_group_tickets_keep_their_own_workspace_wording():
    """The group note explains WHICH folder; the cwd note explains that the
    shell is already in it. Both have to survive together."""
    msg = tp._build_user_message("coder", _snap(group="odysseus"), WS, None)
    assert tp._CWD_NOTE in msg
    assert "project group 'odysseus'" in msg
