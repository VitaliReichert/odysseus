"""The Reviewer must verify independently, and must know what the coder wrote.

Two problems this pins.

1. The old procedure said "3. Where feasible, RUN the code or tests instead of
   only reading" — which points straight at the coder's existing suite. But the
   coder writes both the implementation and the tests, so a green run proves
   only that those two agree; if it misread the spec, the tests encode the
   misreading and pass. Re-running them re-confirms the misreading and tells the
   reviewer nothing it did not already know. The reviewer's value is the part
   the coder structurally cannot do: independent verification through the real
   entry point, finding what is ABSENT, blast radius, and auditing claims.

2. The reviewer had no way to learn what the coder actually changed. Git is
   deliberately off-limits to every stage (nothing here commits, so a diff would
   describe the user's own uncommitted work), and the coder's summary is a
   claim. The harness now records every write-tool call as it streams past and
   hands the reviewer that list.
"""

import asyncio
import json

import pytest

import src.ticket_pipeline as tp


REVIEWER = tp.CORE_PREAMBLE["reviewer"]


def _has_any(text, *needles):
    low = text.lower()
    return [n for n in needles if n.lower() in low]


# ── 1. Independent verification ──────────────────────────────────────────────
def test_procedure_no_longer_points_at_the_coders_suite():
    assert "RUN the code or tests instead of only reading" not in REVIEWER, (
        "The procedure still tells the reviewer to just run the tests — which in "
        "practice means re-running the coder's suite for no new information."
    )


def test_coder_tests_are_framed_as_a_claim_not_evidence():
    assert _has_any(
        REVIEWER,
        "THE CODER'S OWN TESTS ARE NOT EVIDENCE",
        "treat its suite as a CLAIM",
    ), "Nothing tells the reviewer that a green suite written by the author proves only self-consistency."


def test_criteria_must_be_exercised_through_the_real_entry_point():
    assert _has_any(
        REVIEWER,
        "VERIFY EACH CRITERION YOUR OWN WAY",
        "through the path a real caller takes",
    ), "The reviewer is not told to verify independently, so it will re-run what the coder ran."


def test_hunts_for_absent_and_unreachable_work():
    """The highest-value thing a fresh context can do."""
    assert _has_any(REVIEWER, "HUNT FOR WHAT IS ABSENT", "cannot see what it never wrote"), (
        "The reviewer is not directed at silently-skipped criteria.")
    assert _has_any(REVIEWER, "REACHABLE", "wired to nothing"), (
        "Nothing catches a feature that satisfies a criterion on paper but is unreachable — "
        "the same failure class the Formulator's completion rules exist to prevent.")


def test_checks_blast_radius():
    assert _has_any(REVIEWER, "CHECK THE BLAST RADIUS", "every CALL SITE of what changed"), (
        "The reviewer is not told to check call sites, which is the one thing the graph "
        "rebuild after the coder's run exists for.")


def test_audits_claims_instead_of_repeating_them():
    assert _has_any(REVIEWER, "CLAIMS ARE NOT FINDINGS", "never repeat a claim as if you had checked"), (
        "'Do not trust the coder's summary' was never operationalised — the reviewer needs to "
        "either confirm each claim with its own evidence or mark it unverified.")


def test_unverifiable_criterion_cannot_pass():
    assert _has_any(REVIEWER, "an unverified criterion", "never PASS"), (
        "A criterion the reviewer could not exercise must not be allowed to PASS.")


# ── 2. Change surface ────────────────────────────────────────────────────────
def test_written_path_reads_both_write_tool_encodings():
    """write_file puts the path on line 1; edit_file passes JSON args."""
    assert tp._written_path("write_file", "src/a.py\nprint(1)\n") == "src/a.py"
    assert tp._written_path(
        "edit_file", json.dumps({"path": "src/b.js", "old_string": "x"})) == "src/b.js"


@pytest.mark.parametrize("tool,cmd", [
    ("edit_file", "definitely not json"),
    ("edit_file", json.dumps(["a", "list"])),
    ("edit_file", json.dumps({"no_path": 1})),
    ("write_file", "   "),
    ("bash", "rm -rf /"),
    ("read_file", "src/a.py"),
])
def test_written_path_drops_what_it_cannot_read(tool, cmd):
    """A wrong path in the change surface is worse than a short list."""
    assert tp._written_path(tool, cmd) is None


def test_change_surface_block_is_empty_without_writes():
    assert tp._change_surface_block([], "/w") == ""
    assert tp._change_surface_block(None, "/w") == ""


def test_change_surface_is_relative_and_marked_as_a_floor():
    block = tp._change_surface_block(["/w/src/a.py", "/w/src/b.js"], "/w")
    assert "src/a.py" in block and "/w/src/a.py" not in block, "paths should be workspace-relative"
    assert _has_any(block, "FLOOR, not a complete diff"), (
        "The reviewer must be told the list is incomplete — bash redirects and scripts write "
        "files too, and a reviewer that trusts it as a diff will skip looking elsewhere.")


def test_change_surface_caps_a_huge_list():
    block = tp._change_surface_block([f"/w/f{i}.py" for i in range(60)], "/w")
    assert "(+20 more)" in block


def test_reviewer_message_carries_the_change_surface():
    snap = {"title": "T", "description": "spec", "comments": []}
    msg = tp._build_user_message("reviewer", snap, "/w", None,
                                 changed=["/w/src/a.py"])
    assert "FILES THE CODER WROTE" in msg and "src/a.py" in msg
    assert "not by re-running the coder's tests" in msg


def test_coder_message_does_not_carry_it():
    """It is the coder's own work — telling it back is noise."""
    snap = {"title": "T", "description": "spec", "comments": []}
    msg = tp._build_user_message("coder", snap, "/w", None, changed=["/w/src/a.py"])
    assert "FILES THE CODER WROTE" not in msg


def test_run_agent_records_write_calls(monkeypatch):
    """The recording happens off the live tool_start stream, not the summary."""
    events = [
        {"type": "tool_start", "tool": "write_file", "full_command": "src/new.py\nbody"},
        {"type": "tool_start", "tool": "edit_file",
         "full_command": json.dumps({"path": "src/old.py", "old_string": "a"})},
        {"type": "tool_start", "tool": "bash", "full_command": "pytest -q"},
        {"type": "tool_start", "tool": "read_file", "full_command": "src/other.py"},
        {"type": "delta", "delta": "done"},
    ]

    async def fake_stream(**kwargs):
        for e in events:
            yield f"data: {json.dumps(e)}\n\n"
        yield "data: [DONE]\n\n"

    import src.agent_loop as al
    monkeypatch.setattr(al, "stream_agent_loop", fake_stream)

    touched = set()
    asyncio.run(tp._run_agent(
        system="s", user="u", chat_url="http://x", model="m", headers={},
        owner=None, workspace="/w", relevant=set(), disabled=set(),
        max_rounds=3, touched=touched,
    ))
    assert touched == {"src/new.py", "src/old.py"}, (
        "Only write-tool calls belong in the change surface — bash and read_file must not leak in.")


def test_touched_is_an_optional_out_parameter():
    """Recording must not change _run_agent's contract.

    It is an out-parameter precisely so the (text, usage, exhausted) tuple and
    every caller and test stub built on it keep working untouched.
    """
    import inspect
    p = inspect.signature(tp._run_agent).parameters["touched"]
    assert p.default is None, "callers that do not care must be able to omit it"
    assert p.kind is inspect.Parameter.KEYWORD_ONLY
