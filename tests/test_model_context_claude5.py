"""The context-window table must know the Claude family — including tomorrow's.

A model the table doesn't recognise comes back "window unknown", and
``compute_input_token_budget`` then falls back to its conservative 6000-token
default. The agent loop treats that as a soft-trim target, so every prompt
larger than ~4K is cut down before the first round.

That is not a theoretical loss. The whole ticket pipeline ran on
``claude-opus-5`` — a 1M-context model the table stopped one generation short
of — and each ~18K stage prompt was trimmed to ~3.9K. The reviewer lost the
tail of its system prompt, which is where its output contract lives, so it
never emitted a VERDICT line and the pipeline fell back to grading a review
that did not exist.

Hence two guarantees here: the current models are listed, and an unlisted
Claude gets the family floor instead of 6000.
"""

import pytest

from src.context_budget import DEFAULT_BUDGET, compute_input_token_budget
from src.model_context import KNOWN_CONTEXT_WINDOWS, _lookup_known


def _auto_budget(model: str) -> int:
    """The budget the agent loop would use for this model, with no user override."""
    return compute_input_token_budget(DEFAULT_BUDGET, _lookup_known(model) or 0, False)


# ---------------------------------------------------------------------------
# The models this deployment actually runs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("model,window", [
    ("claude-opus-5", 1_000_000),
    ("claude-sonnet-5", 1_000_000),
    ("claude-fable-5", 1_000_000),
    ("claude-opus-4-8", 1_000_000),
    ("claude-opus-4-7", 1_000_000),
    ("claude-opus-4-6", 1_000_000),
    ("claude-sonnet-4-6", 1_000_000),
    ("claude-haiku-4-5", 200_000),
])
def test_current_claude_models_have_their_real_window(model, window):
    assert _lookup_known(model) == window


def test_a_stage_prompt_is_not_trimmed_on_the_model_the_pipeline_runs():
    """18K of stage prompt has to survive. At the 6000 default it did not."""
    assert _auto_budget("claude-opus-5") >= 18_000


# ---------------------------------------------------------------------------
# The next model, which nobody has added yet
# ---------------------------------------------------------------------------

def test_an_unlisted_claude_falls_back_to_the_family_floor_not_to_6000():
    """This is the durability half: the bug recurs at every model release
    unless an unknown Claude is budgeted off the family, not off the default."""
    assert _lookup_known("claude-opus-9-unreleased") == 200_000
    assert _auto_budget("claude-opus-9-unreleased") > DEFAULT_BUDGET


def test_the_family_floor_never_shadows_a_specific_entry():
    """_lookup_known takes the LONGEST match, so every listed model still wins."""
    assert _lookup_known("claude-3-haiku") == 200_000
    assert _lookup_known("claude-opus-5") == 1_000_000


def test_the_floor_is_the_smallest_window_any_listed_claude_has():
    """Overshooting a real window is a loud endpoint error; undershooting is a
    silently mutilated prompt. The floor must not be able to overshoot."""
    claude = [v for k, v in KNOWN_CONTEXT_WINDOWS.items() if k.startswith("claude")]
    assert KNOWN_CONTEXT_WINDOWS["claude-"] == min(claude)


def test_non_claude_models_keep_the_conservative_default():
    """The floor is Claude-only — an unknown third-party model must not be
    assumed to hold 200K."""
    assert _lookup_known("some-local-finetune") is None
    assert _auto_budget("some-local-finetune") == DEFAULT_BUDGET
