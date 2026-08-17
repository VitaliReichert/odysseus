"""Regression: mid-run history compaction must not thrash the prompt cache.

`_compact_stale_tool_results` rewrites tool-output messages in the MIDDLE of the
transcript. That invalidates the Anthropic prompt-cache prefix, so the round
right after a sweep re-writes the whole history (1.25x input) instead of
re-reading it (0.1x) — only the system + tool-schema blocks still hit.

Gating the sweep on the char threshold ALONE makes that a per-few-rounds event:
once the transcript sits near the budget, every new tool result nudges it over,
the sweep trims the handful of chars that have since aged out, and the next
round eats a full cache miss to save a few thousand chars. Measured on a live
177-round coder run: 67 sweeps, ~6.5k chars each, 5.14M cache-write tokens
(vs ~200k on comparable runs) — 96% of all cache writes in the run.

So the sweep is gated on AGENT_HISTORY_COMPACT_MIN_GAIN_CHARS, which also
supplies the hysteresis the threshold lacks, with a force factor as the safety
valve. These tests pin all three behaviours.
"""

import pytest

import src.agent_loop as al
import src.constants as constants


@pytest.fixture
def budget(monkeypatch):
    """Small, predictable compaction settings: 10k budget, 4k gain floor."""
    monkeypatch.setattr(constants, "AGENT_HISTORY_COMPACT_CHARS", 10_000)
    monkeypatch.setattr(constants, "AGENT_HISTORY_COMPACT_MIN_GAIN_CHARS", 4_000)
    monkeypatch.setattr(constants, "AGENT_HISTORY_COMPACT_FORCE_FACTOR", 2.0)
    return constants


def _tool_msg(size):
    return {"role": "tool", "content": "x" * size}


def _history(*sizes):
    """A transcript with one assistant turn per tool output, oldest first."""
    msgs = [{"role": "user", "content": "go"}]
    for s in sizes:
        msgs.append({"role": "assistant", "content": "calling"})
        msgs.append(_tool_msg(s))
    return msgs


def test_under_budget_is_left_alone(budget):
    msgs = _history(500, 500)
    before = [dict(m) for m in msgs]
    assert al._compact_stale_tool_results(msgs) == 0
    assert msgs == before


def test_small_gain_over_budget_is_skipped(budget):
    """The thrash case: over budget, but only a little has aged out.

    Five 3k outputs = 15k chars, over the 10k budget. The newest four are
    protected, so only one 3k message is trimmable — a ~2k saving, under the
    4k floor. Sweeping would cost a full re-prefill to save 2k, so it must not
    run, and history must come back byte-identical.
    """
    msgs = _history(3_000, 3_000, 3_000, 3_000, 3_000)
    before = [dict(m) for m in msgs]
    assert al._compact_stale_tool_results(msgs) == 0
    assert msgs == before


def test_large_gain_over_budget_sweeps(budget):
    """Enough has aged out to earn the cache miss back."""
    msgs = _history(9_000, 500, 500, 500, 500)
    saved = al._compact_stale_tool_results(msgs)
    assert saved >= 4_000
    assert al._COMPACT_MARKER in msgs[2]["content"]
    # The protected tail is untouched.
    assert msgs[-1]["content"] == "x" * 500


def test_force_factor_sweeps_past_the_floor(budget):
    """Safety valve: a transcript far over budget is cut even for a small gain.

    Four 6k outputs are protected (24k) plus one 2.5k trimmable message keeps
    the history above 2x the 10k budget while the trimmable saving (~1.5k) is
    under the 4k floor.
    """
    msgs = _history(2_500, 6_000, 6_000, 6_000, 6_000)
    assert al._history_char_size(msgs) > 10_000 * 2.0
    saved = al._compact_stale_tool_results(msgs)
    assert 0 < saved < 4_000
    assert al._COMPACT_MARKER in msgs[2]["content"]


def test_sweep_does_not_immediately_re_fire(budget):
    """Hysteresis: a second call right after a sweep must be a no-op.

    Re-firing is what turns one cache miss into one per round.
    """
    msgs = _history(9_000, 9_000, 500, 500, 500, 500)
    assert al._compact_stale_tool_results(msgs) > 0
    after = [dict(m) for m in msgs]
    assert al._compact_stale_tool_results(msgs) == 0
    assert msgs == after


def test_zero_floor_restores_sweep_on_every_crossing(budget, monkeypatch):
    """The floor is an escape hatch, not a hard behaviour change."""
    monkeypatch.setattr(constants, "AGENT_HISTORY_COMPACT_MIN_GAIN_CHARS", 0)
    msgs = _history(3_000, 3_000, 3_000, 3_000, 3_000)
    assert al._compact_stale_tool_results(msgs) > 0


def test_disabled_compaction_still_disables(budget, monkeypatch):
    monkeypatch.setattr(constants, "AGENT_HISTORY_COMPACT_CHARS", 0)
    msgs = _history(9_000, 9_000, 500, 500, 500, 500)
    before = [dict(m) for m in msgs]
    assert al._compact_stale_tool_results(msgs) == 0
    assert msgs == before


def test_fenced_tool_results_are_swept_and_stay_closed(budget):
    """Fenced-mode results are user messages tagged as untrusted tool output."""
    body = "x" * 9_000 + "\n" + al.GUARD_CLOSE
    msgs = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": "calling"},
            {"role": "user", "content": body,
             "metadata": {"trusted": False, "source": "tool execution results"}}]
    msgs += _history(500, 500, 500, 500)[1:]
    saved = al._compact_stale_tool_results(msgs)
    assert saved >= 4_000
    assert msgs[2]["content"].rstrip().endswith(al.GUARD_CLOSE)
    assert al._COMPACT_MARKER in msgs[2]["content"]
