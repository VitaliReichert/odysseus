"""The closing-summary prompt must not invent a reason the run ended.

When a stage run finishes without writing any text, the pipeline asks the model
for a closing summary. That prompt used to open with a flat assertion:

    "You ran out of steps. "

— regardless of why the run actually ended. A run stops without text for
several reasons; hitting the round cap is only one of them (a final round that
returns tool calls and no prose is the common other).

The model believed the assertion and repeated it as fact. Reviews came back
headed "Review (partial verification — step budget exhausted)" at round 21 of
50, hedged to VERDICT: CHANGES on those grounds, and bounced the ticket into
another coder round over a budget that was never touched. From the board it
looked like the configured max_rounds was being ignored — the run's own badge
said 21/50 right next to the claim.

``exhausted`` (set from the loop's ``rounds_exhausted`` event) is the honest
signal, and these tests pin the prompt to it.
"""

import json

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import src.agent_loop as agent_loop
import src.task_endpoint as task_endpoint
import src.ticket_pipeline as tp


def _events(*, rounds: int, exhausted: bool, text: str = ""):
    """A stage run that produced `text` (empty by default) and then stopped."""
    out = []
    if text:
        out.append({"delta": text})
    out.append({"type": "tool_output", "tool": "bash", "stdout": "3 tests passed"})
    if exhausted:
        out.append({"type": "rounds_exhausted", "rounds": rounds})
    out.append({"type": "metrics", "data": {
        "input_tokens": 453_000, "output_tokens": 14_000,
        "agent_rounds": rounds, "tool_calls": 24, "model": "claude-opus-5",
    }})
    return out


@pytest.fixture
def run(monkeypatch):
    """Drive _run_agent against a stubbed loop; return (text, grace_prompt)."""
    captured = {}

    def _install(*, rounds, exhausted, text=""):
        async def fake_loop(**kwargs):
            for ev in _events(rounds=rounds, exhausted=exhausted, text=text):
                yield f"data: {json.dumps(ev)}\n\n"

        async def fake_grace(messages, **kwargs):
            captured["prompt"] = messages[-1]["content"]
            return "Review (all criteria met).\nVERDICT: PASS"

        monkeypatch.setattr(agent_loop, "stream_agent_loop", fake_loop)
        monkeypatch.setattr(task_endpoint, "task_llm_call_async", fake_grace)
        return captured

    return _install


async def _drive(max_rounds=50, grace_task="Give your final review NOW."):
    return await tp._run_agent(
        system="You are the Reviewer.", user="Review this.",
        chat_url="http://x", model="claude-opus-5", headers={},
        owner=None, workspace="/tmp", relevant=set(), disabled=set(),
        max_rounds=max_rounds, grace_task=grace_task,
    )


# ---------------------------------------------------------------------------
# The regression: budget intact, but the prompt said otherwise
# ---------------------------------------------------------------------------

async def test_a_run_that_stopped_early_is_not_told_it_ran_out_of_steps(run):
    captured = run(rounds=21, exhausted=False)
    text, usage, exhausted = await _drive(max_rounds=50)

    prompt = captured["prompt"]
    assert exhausted is False
    assert "ran out of steps" not in prompt.lower()
    assert "NOT exhausted" in prompt
    # And it says what really happened, with the numbers the badge shows.
    assert "21 of 50 rounds" in prompt


async def test_the_model_is_told_not_to_hedge_on_a_budget_it_never_hit(run):
    """Without this the review is headed 'partial verification — step budget
    exhausted' and the verdict is hedged to CHANGES."""
    captured = run(rounds=21, exhausted=False)
    await _drive(max_rounds=50)

    prompt = captured["prompt"].lower()
    assert "do not describe" in prompt
    assert "hedge" in prompt


async def test_a_genuinely_capped_run_is_still_told_so(run):
    """The honest case must keep working — this is what CODER_CAP_CONTINUATIONS
    and the capped-review park both key off."""
    captured = run(rounds=50, exhausted=True)
    text, usage, exhausted = await _drive(max_rounds=50)

    assert exhausted is True
    assert "ran out of steps" in captured["prompt"].lower()
    assert "50 rounds" in captured["prompt"]


# ---------------------------------------------------------------------------
# The rest of the grace prompt still works
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("exhausted", [True, False])
async def test_the_stage_task_and_tool_evidence_are_always_carried(run, exhausted):
    captured = run(rounds=21, exhausted=exhausted)
    await _drive(grace_task="Give your final review NOW.")

    prompt = captured["prompt"]
    assert "Give your final review NOW." in prompt
    assert "3 tests passed" in prompt


async def test_no_grace_call_when_the_run_wrote_its_own_answer(run):
    """The summary is a fallback for silence, not a second opinion."""
    captured = run(rounds=21, exhausted=False, text="All criteria MET.\nVERDICT: PASS")
    text, usage, exhausted = await _drive()

    assert "prompt" not in captured
    assert "VERDICT: PASS" in text
    assert usage["rounds"] == 21 and usage["max_rounds"] == 50


# ---------------------------------------------------------------------------
# Same false premise, formulator side
# ---------------------------------------------------------------------------

def test_the_spec_rescue_prompt_only_claims_a_cutoff_when_there_was_one():
    """_spec_rescue defaults to out_of_steps=True; the mid-exploration rescue
    path must pass the real flag rather than take that default."""
    import inspect
    src = inspect.getsource(tp._drive)
    assert "out_of_steps=exhausted" in src
    assert src.count("_spec_rescue(") == src.count("out_of_steps=exhausted")
