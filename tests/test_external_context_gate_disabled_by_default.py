"""The external-context tool gate ships DISABLED in this fork.

Upstream runs the gate fail-closed: once untrusted external content enters a
run, anything with a dangerous effect needs a one-use, server-sealed approval
that a human clicks.  The Kanban ticket pipeline has no human and no UI in that
path — it drives ``stream_agent_loop`` unattended, is instructed to
``web_fetch`` a ticket's URL first, and then runs bash — so the gate is off by
default here and enforcement is opt-in via ``ODYSSEUS_EXTERNAL_CONTEXT_GATE``.

These tests pin that decision so it cannot change silently, and pin the
capability classification the gate would use if it were switched back on.
``tests/test_external_context_tool_gate.py`` covers enforcement itself, with
the env var forced on by the fixture in ``conftest.py``.
"""

import pytest

from src.tool_capabilities import (
    ResultIntegrity,
    ToolEffect,
    ToolRunSecurityContext,
    capabilities_for_action,
    capabilities_for_tool,
    external_context_gate_enabled,
)


def test_gate_is_disabled_when_unset(monkeypatch):
    monkeypatch.delenv("ODYSSEUS_EXTERNAL_CONTEXT_GATE", raising=False)
    assert external_context_gate_enabled() is False


@pytest.mark.parametrize("value", ["on", "1", "true", "yes", "enforce", "ON", " On "])
def test_gate_opt_in_values(monkeypatch, value):
    monkeypatch.setenv("ODYSSEUS_EXTERNAL_CONTEXT_GATE", value)
    assert external_context_gate_enabled() is True


@pytest.mark.parametrize("value", ["", "off", "0", "false", "no", "nope"])
def test_gate_stays_off_for_everything_else(monkeypatch, value):
    monkeypatch.setenv("ODYSSEUS_EXTERNAL_CONTEXT_GATE", value)
    assert external_context_gate_enabled() is False


@pytest.mark.parametrize(
    "tool_name,content",
    [
        ("bash", "pytest -q"),
        ("write_file", '{"path": "a.py", "content": "x"}'),
        ("web_fetch", "https://example.test"),
        ("ticket_lookup", '{"action": "view", "id": "T-1"}'),
        ("manage_tickets", '{"action": "move", "id": "T-1"}'),
    ],
)
def test_tainted_run_still_executes_when_gate_is_off(monkeypatch, tool_name, content):
    """A fully tainted run must not block: this is what the pipeline relies on."""
    monkeypatch.delenv("ODYSSEUS_EXTERNAL_CONTEXT_GATE", raising=False)
    ctx = ToolRunSecurityContext(external_untrusted_context_seen=True)
    assert ctx.decision_for(tool_name, content).allowed is True


def test_provenance_is_still_tracked_while_disabled(monkeypatch):
    """Only enforcement is off — flipping the env var must take effect at once."""
    monkeypatch.delenv("ODYSSEUS_EXTERNAL_CONTEXT_GATE", raising=False)
    ctx = ToolRunSecurityContext()
    ctx.observe_tool_result("web_fetch", {"output": "hello", "exit_code": 0}, "https://x.test")
    assert ctx.external_untrusted_context_seen is True
    assert "web_fetch" in ctx.external_sources
    assert ctx.decision_for("bash", "ls").allowed is True

    monkeypatch.setenv("ODYSSEUS_EXTERNAL_CONTEXT_GATE", "on")
    assert ctx.decision_for("bash", "ls").allowed is False


@pytest.mark.parametrize("tool_name", ["ticket_lookup", "manage_tickets"])
def test_board_tools_are_classified_not_unknown(tool_name):
    """Unregistered tools fail high AND taint their own output.

    Without an explicit entry a single read-only ``ticket_lookup`` would arm the
    gate for the rest of the run, so these must stay registered even though the
    gate is off by default.
    """
    capabilities = capabilities_for_tool(tool_name)
    assert capabilities.known is True
    assert capabilities.result_integrity is ResultIntegrity.WORKSPACE_UNTRUSTED


def test_ticket_lookup_is_read_only():
    capabilities = capabilities_for_tool("ticket_lookup")
    assert ToolEffect.WRITE_PRIVATE not in capabilities.effects
    assert ToolEffect.EXECUTE_CODE not in capabilities.effects
    assert ToolEffect.DESTRUCTIVE not in capabilities.effects


@pytest.mark.parametrize("action", ["delete", "remove", "delete_group", "drop_group"])
def test_destructive_ticket_actions_survive_aliasing(action):
    """The alias table must agree with src/tools/tickets.py.

    An alias the tool resolves to a delete but the classifier does not is a
    destructive action wearing a non-destructive label.
    """
    capabilities = capabilities_for_action("manage_tickets", '{"action": "%s"}' % action)
    assert ToolEffect.DESTRUCTIVE in capabilities.effects


@pytest.mark.parametrize("action", ["list", "view", "show", "get", "find"])
def test_read_only_ticket_actions_are_not_destructive(action):
    capabilities = capabilities_for_action("manage_tickets", '{"action": "%s"}' % action)
    assert ToolEffect.DESTRUCTIVE not in capabilities.effects
    assert ToolEffect.EXECUTE_CODE not in capabilities.effects
