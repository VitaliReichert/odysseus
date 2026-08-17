"""The Kanban board's stage tools must actually execute.

Since the upstream merge of 2026-08-17, ``disabled_tools`` is enforced at tool
DISPATCH rather than only filtered out of the schema list. That closed a real
hole, but it also removed the reason the board ever worked: its local models
emit FENCED tool calls, which schema filtering never caught.

``blocked_tools_for_owner`` strips bash/python/read_file/write_file/edit_file/
grep/glob/ls/get_workspace/manage_documents from any owner that is not an admin
— and this deployment has no admin account at all, so every owner is non-admin
unless auth is explicitly disabled. ``AUTH_ENABLED=false`` (intentional
single-user mode) is therefore load-bearing for the ticket pipeline, and this
module pins that in both directions so nobody "tidies" the .env line away.

See also tests/test_ticket_pipeline_stall.py, which patches
``blocked_tools_for_owner`` directly because it is testing tool-timeout
behaviour rather than this policy.
"""

import asyncio
import json

import pytest

import src.agent_loop as al
from src.ticket_pipeline import (
    _CODER_EXTRA_TOOLS,
    _FORMULATOR_TOOLS,
    _REVIEWER_TOOLS,
)
from src.tool_security import blocked_tools_for_owner, owner_is_admin_or_single_user

BOARD_OWNER = "vitali"


def _run_stage(monkeypatch, tool_name, owner=BOARD_OWNER):
    """Drive one agent round that emits a FENCED tool call, as the board does."""
    executed = {"v": False}

    async def fake_execute(block, *args, **kwargs):
        executed["v"] = True
        return (block.tool_type, {"output": "done", "exit_code": 0})

    async def fake_stream(*args, **kwargs):
        yield "data: " + json.dumps({"delta": f"```{tool_name}\nls\n```"}) + "\n\n"
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "execute_tool_block", fake_execute, raising=False)
    monkeypatch.setattr(al, "stream_llm_with_fallback", fake_stream, raising=False)

    async def run():
        return "".join([
            chunk async for chunk in al.stream_agent_loop(
                "https://board.test", "local-model",
                [{"role": "user", "content": "run the tests"}],
                max_rounds=2, relevant_tools={tool_name}, owner=owner,
            )
        ])

    output = asyncio.run(run())  # must complete before `executed` is read
    return executed["v"], output


def test_single_user_mode_makes_the_board_owner_privileged(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert owner_is_admin_or_single_user(BOARD_OWNER) is True
    assert blocked_tools_for_owner(BOARD_OWNER) == set()


@pytest.mark.parametrize("tool_name", ["bash", "python", "write_file", "read_file"])
def test_board_stage_tools_execute_in_single_user_mode(monkeypatch, tool_name):
    """The deployed configuration: the coder stage can still do its job."""
    monkeypatch.setenv("AUTH_ENABLED", "false")
    executed, output = _run_stage(monkeypatch, tool_name)
    assert executed is True, f"{tool_name} must execute for the board's coder stage"
    assert "disabled by the current" not in output


@pytest.mark.parametrize("tool_name", ["bash", "python", "write_file"])
def test_board_stage_tools_are_blocked_without_single_user_mode(monkeypatch, tool_name):
    """Why AUTH_ENABLED=false is load-bearing here, not cosmetic.

    Auth ENABLED with no admin account configured means every owner is
    non-admin, and dispatch-time enforcement then stops the fenced call. If
    this test starts failing, upstream changed the policy and the .env note in
    the deployed checkout should be revisited.
    """
    monkeypatch.setenv("AUTH_ENABLED", "true")
    executed, output = _run_stage(monkeypatch, tool_name)
    assert executed is False
    assert "disabled by the current" in output


def test_every_declared_stage_tool_is_permitted_in_single_user_mode(monkeypatch):
    """Guards the whole declared allowlist, not just the ones spelled out above."""
    monkeypatch.setenv("AUTH_ENABLED", "false")
    declared = set(_FORMULATOR_TOOLS) | set(_REVIEWER_TOOLS) | set(_CODER_EXTRA_TOOLS)
    blocked = declared & blocked_tools_for_owner(BOARD_OWNER)
    assert not blocked, f"board stage tools blocked for {BOARD_OWNER}: {sorted(blocked)}"
