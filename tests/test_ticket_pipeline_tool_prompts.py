"""Every tool a ticket-pipeline stage allows must actually be presentable.

The stage allowlists (_FORMULATOR_TOOLS / _REVIEWER_TOOLS / the coder's
TASK_DEFAULT_SHELL_TOOLS) feed stream_agent_loop as relevant_tools — but the
agent only *learns about* a tool through its TOOL_SECTIONS prompt entry (the
compact "Available tools" list for API models, the fenced usage docs for local
models) and can only call it natively through its FUNCTION_TOOL_SCHEMAS entry.

grep/glob/ls were once in the formulator's allowlist without TOOL_SECTIONS
entries, so the Formulierer kept posting "ls, glob and grep are not exposed"
to the board instead of exploring the workspace. These tests pin the
invariant so a new stage tool can't silently regress the same way.
"""

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

from src.agent_loop import TOOL_SECTIONS, _assemble_prompt
from src.task_scheduler import TASK_DEFAULT_SHELL_TOOLS
from src.ticket_pipeline import _CODER_EXTRA_TOOLS, _FORMULATOR_TOOLS, _REVIEWER_TOOLS
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

_ALL_STAGE_TOOLS = (set(_FORMULATOR_TOOLS) | set(_REVIEWER_TOOLS)
                    | set(TASK_DEFAULT_SHELL_TOOLS) | set(_CODER_EXTRA_TOOLS))
_SCHEMA_NAMES = {s.get("function", {}).get("name") for s in FUNCTION_TOOL_SCHEMAS}


def test_stage_tools_have_prompt_sections():
    missing = sorted(_ALL_STAGE_TOOLS - set(TOOL_SECTIONS))
    assert not missing, (
        f"Stage-allowlisted tools without a TOOL_SECTIONS entry: {missing} — "
        "the agent prompt never mentions them, so stage agents report them as unavailable."
    )


def test_stage_tools_have_native_schemas():
    missing = sorted(_ALL_STAGE_TOOLS - _SCHEMA_NAMES)
    assert not missing, (
        f"Stage-allowlisted tools without a FUNCTION_TOOL_SCHEMAS entry: {missing} — "
        "API models cannot call them natively."
    )


def test_stage_preambles_route_document_deliverables():
    """"Explain X" / "write a poem" tickets must become LIBRARY documents.

    The formulator writes the spec the coder follows verbatim — if it turns a
    read-me-a-text ticket into a workspace-file spec (gedicht.txt), the coder's
    create_document exception can never fire. All three stages must carry the
    document-deliverable contract.
    """
    from src.ticket_pipeline import CORE_PREAMBLE
    assert "create_document" in CORE_PREAMBLE["formulator"]  # deliverable-type decision
    assert "create_document" in CORE_PREAMBLE["coder"]       # how to produce it
    assert "manage_documents" in CORE_PREAMBLE["reviewer"]   # how to verify it


def test_every_stage_is_pointed_at_the_code_graph():
    """The harness builds a graph for all three stages — all three must know.

    _ensure_code_graph() runs before every stage and again after the coder
    writes, so the map is always there. Only the coder used to be told about it:
    the formulator and reviewer explored 1300+ files by grep instead, and across
    the whole live log history the agents called graphify exactly zero times.
    """
    from src.ticket_pipeline import CORE_PREAMBLE
    for stage in ("formulator", "coder", "reviewer"):
        preamble = CORE_PREAMBLE[stage]
        assert "graphify query" in preamble, f"{stage} is never told the code graph exists"
        # Agents once carried a skill's file-count guardrail for BUILDING a
        # graph over to querying one, and went back to grepping by hand.
        assert "no project-size limit" in preamble, f"{stage} may mistake query cost for build cost"


def test_assembled_prompt_documents_formulator_tools():
    prompt = _assemble_prompt(set(_FORMULATOR_TOOLS))
    for tool in _FORMULATOR_TOOLS:
        assert f"```{tool}" in prompt, f"prompt lacks fenced usage docs for {tool!r}"
    compact = _assemble_prompt(set(_FORMULATOR_TOOLS), compact=True)
    for tool in _FORMULATOR_TOOLS:
        assert f"`{tool}`" in compact, f"compact prompt does not list {tool!r}"
