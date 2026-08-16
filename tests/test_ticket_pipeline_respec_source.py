"""Where RESPEC actually comes from: the fallback grader, not the reviewer.

Every RESPEC verdict this board ever recorded had the same shape — the
reviewer's opening sentence, no MET/NOT MET lines, and a VERDICT line the
harness appended itself:

    I'll start by orienting myself in the workspace.

    VERDICT: RESPEC

None of them were judgements. The reviewer ran out of prompt (its context was
trimmed to a fraction of the stage prompt, so it never saw its output
contract), returned no VERDICT line, and `_drive` fell back to
``_extract_verdict``. That grader was handed a spec with no acceptance
criteria — there is no Formulator to write them — plus a menu defining RESPEC
as exactly "no verifiable criteria", and it answered accordingly. Every time.

The 2026-08-09 fix addressed the routing (park instead of ping-pong) and the
reviewer's own preamble, but not the two other prompts that can produce a
RESPEC. These tests pin all three to one predicate and stop the grader from
classifying a review that does not exist.
"""

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import src.ticket_pipeline as tp


# The exact reviewer output from ticket b4e4b3e8, 2026-08-15 21:30.
_NARRATION_ONLY = "I'll start by orienting myself in the workspace."

_REAL_REVIEW = (
    "MET: the queue persists across restarts — src/ticket_pipeline.py:2065 writes ai_queued_at.\n"
    "NOT MET: the badge still counts a stopped ticket.\n"
    "REQUIRED CHANGES:\n- clear the marker in stop()\n"
)


@pytest.fixture
def no_formulator(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": stage != "formulator", "name": stage.capitalize()})


@pytest.fixture
def all_stages(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize()})


# ---------------------------------------------------------------------------
# One predicate behind all three prompts
# ---------------------------------------------------------------------------

def test_respec_is_unavailable_without_a_formulator(no_formulator):
    assert tp._respec_available() is False


def test_respec_is_available_when_the_formulator_runs(all_stages):
    assert tp._respec_available() is True


def test_the_out_of_steps_task_stops_offering_respec(no_formulator):
    """The grace task fires exactly when a reviewer is struggling — the worst
    moment to hand it a verdict nothing can act on."""
    task = tp._grace_task("reviewer")
    assert "RESPEC" not in task
    assert "VERDICT: CHANGES" in task


def test_the_out_of_steps_task_still_offers_respec_when_it_is_actionable(all_stages):
    assert "RESPEC" in tp._grace_task("reviewer")


def test_other_stages_keep_their_own_grace_task(all_stages):
    assert "specification" in tp._grace_task("formulator").lower()
    assert tp._grace_task("coder")


# ---------------------------------------------------------------------------
# The fallback grader's menu
# ---------------------------------------------------------------------------

async def _grader_prompt(monkeypatch, owner=None):
    """Run _extract_verdict against a stubbed model and return the prompt it built."""
    seen = {}

    async def fake_call(messages, **kwargs):
        seen["prompt"] = messages[0]["content"]
        return "CHANGES"

    monkeypatch.setattr(tp, "_resolve_stage", lambda stage, o: ("http://x", "m", {}))
    monkeypatch.setattr(tp, "_ticket_snapshot", lambda t, o: {"description": "make it work"})
    import src.task_endpoint as te
    monkeypatch.setattr(te, "task_llm_call_async", fake_call)
    verdict = await tp._extract_verdict("t1", owner, _REAL_REVIEW)
    return seen.get("prompt", ""), verdict


async def test_the_grader_cannot_return_respec_when_nothing_can_act_on_it(no_formulator, monkeypatch):
    prompt, verdict = await _grader_prompt(monkeypatch)
    assert "RESPEC" not in prompt
    assert verdict == "CHANGES"
    # And it is told why the spec looks the way it does, so it doesn't reach for
    # FAIL on the same grounds instead.
    assert "not expected to have an acceptance-criteria section" in prompt


async def test_the_grader_keeps_respec_when_a_formulator_can_act_on_it(all_stages, monkeypatch):
    prompt, _ = await _grader_prompt(monkeypatch)
    assert "RESPEC" in prompt


# ---------------------------------------------------------------------------
# Not grading a review that does not exist
# ---------------------------------------------------------------------------

def test_narration_is_not_a_review():
    assert tp._is_a_review(_NARRATION_ONLY) is False
    assert tp._is_a_review("") is False
    assert tp._is_a_review("I'll inspect the workspace.\n\nVERDICT: RESPEC") is False


def test_met_lines_make_it_a_review_however_short():
    assert tp._is_a_review("MET: it works — ran the tests.") is True


def test_a_long_prose_review_without_met_lines_still_counts():
    """The grader exists for models that review properly and forget the format."""
    assert tp._is_a_review("The implementation looks correct. " * 12) is True


async def test_the_grader_refuses_to_classify_a_run_that_judged_nothing(no_formulator, monkeypatch):
    """The actual regression: this call returned RESPEC seven times out of seven."""
    called = []

    async def fake_call(messages, **kwargs):
        called.append(messages)
        return "RESPEC"

    monkeypatch.setattr(tp, "_resolve_stage", lambda stage, o: ("http://x", "m", {}))
    monkeypatch.setattr(tp, "_ticket_snapshot", lambda t, o: {"description": "make it work"})
    import src.task_endpoint as te
    monkeypatch.setattr(te, "task_llm_call_async", fake_call)

    assert await tp._extract_verdict("t1", None, _NARRATION_ONLY) is None
    assert called == [], "the model must not be asked to grade a non-review"
