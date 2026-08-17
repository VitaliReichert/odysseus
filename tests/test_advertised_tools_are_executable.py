"""A tool the model is told it can call must actually be callable.

`ticket_lookup` was advertised three ways — a native function schema in
FUNCTION_TOOL_SCHEMAS, a fenced usage example in the agent prompt, and an
explicit instruction in the Formulator/Reviewer preambles ("use ticket_lookup:
list the board, then view the relevant ticket") — and dispatched by
tool_execution. But it was never added to TOOL_TAGS, and BOTH call channels
gate on that set:

* `function_call_to_tool_block` rejects an unlisted name as "Unknown function
  call" before it reaches the dispatcher, and
* `_TOOL_BLOCK_RE` is literally built from TOOL_TAGS, so the fenced form never
  matched either.

So every call to it failed, for every model, on both channels. The Reviewer's
first move is a board lookup, so its run died on round 1: no MET/NOT MET lines,
no VERDICT, ticket parked with "the Reviewer produced no usable review".

These tests pin the general rule rather than the two names, so the next tool
added to the schemas can't repeat it (this was the third time: see the cookbook
and "other tools the agent reaches for" comments in TOOL_TAGS).
"""
import json

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

from src.agent_tools import (
    TOOL_TAGS,
    FUNCTION_TOOL_SCHEMAS,
    function_call_to_tool_block,
    parse_tool_blocks,
)
from src.tool_schemas import _TOOL_NAME_MAP


def _sample_args(fn_schema):
    """Minimal arguments satisfying a function schema's `required` list."""
    params = fn_schema.get("parameters") or {}
    props = params.get("properties") or {}
    args = {}
    for key in params.get("required") or []:
        spec = props.get(key) or {}
        if spec.get("enum"):
            args[key] = spec["enum"][0]
        elif spec.get("type") == "array":
            args[key] = ["x"]
        elif spec.get("type") == "object":
            args[key] = {}
        elif spec.get("type") in ("integer", "number"):
            args[key] = 1
        elif spec.get("type") == "boolean":
            args[key] = True
        else:
            args[key] = "x"
    return args


def test_every_advertised_tool_is_registered_for_execution():
    """No schema may name a tool the converter will reject as unknown."""
    missing = sorted(
        s["function"]["name"] for s in FUNCTION_TOOL_SCHEMAS
        if _TOOL_NAME_MAP.get(s["function"]["name"], s["function"]["name"]) not in TOOL_TAGS
    )
    assert missing == [], (
        f"advertised in FUNCTION_TOOL_SCHEMAS but missing from TOOL_TAGS: {missing} — "
        "native calls to these are rejected as 'Unknown function call' and their fenced "
        "form never parses"
    )


def test_every_advertised_tool_converts_to_an_executable_block():
    """The schema's own required args must produce a ToolBlock, not None."""
    failures = []
    for schema in FUNCTION_TOOL_SCHEMAS:
        fn = schema["function"]
        args = _sample_args(fn)
        if function_call_to_tool_block(fn["name"], json.dumps(args)) is None:
            failures.append((fn["name"], args))
    assert failures == [], f"advertised tools that cannot be converted: {failures}"


def test_ticket_lookup_works_on_both_call_channels():
    """The regression itself: native (with and without args) and fenced."""
    # No arguments at all = "list the whole board", which the schema allows
    # (required: []) and is how a stage agent opens a lookup.
    for args in ("{}", "", '{"id": "2f480434"}', '{"status": "Reviewable"}'):
        block = function_call_to_tool_block("ticket_lookup", args)
        assert block is not None, f"native ticket_lookup({args!r}) was rejected"
        assert block.tool_type == "ticket_lookup"
        # do_ticket_lookup parses this with _parse_tool_args — it must be JSON.
        assert json.loads(block.content or "{}") is not None

    fenced = parse_tool_blocks('Let me check the board.\n\n```ticket_lookup\n{"id": "2f48"}\n```\n')
    assert [b.tool_type for b in fenced] == ["ticket_lookup"]


def test_pipeline_stage_allowlists_only_name_executable_tools():
    """A stage may not be handed a tool name its own loop cannot run."""
    import src.ticket_pipeline as tp

    for stage in ("formulator", "coder", "reviewer"):
        relevant, _disabled = tp._compute_tools(stage)
        missing = sorted(t for t in relevant if t not in TOOL_TAGS)
        assert missing == [], f"{stage} allowlist names unexecutable tool(s): {missing}"
