"""The board's token badge must count cached input and price the run.

Two things were wrong on a real ticket that burned a 25-round Opus coder run:

  * It showed "Σ 50 in / 24 976 out". The 50 was the only UNCACHED input —
    Anthropic reports cache traffic in `cache_read_input_tokens` /
    `cache_creation_input_tokens`, which llm_core logged and then dropped.
  * There was no cost anywhere, even though the chat side already ships a
    MODEL_PRICING table and getModelCost().

The board now sums fresh + cached input and prices each model separately,
because a ticket's stages can run on different models and a local or
subscription endpoint costs nothing per token.
"""
from pathlib import Path

_BOARD = (Path(__file__).resolve().parent.parent / "static" / "js" / "board.js").read_text(encoding="utf-8")


def _slice(start: str, end: str) -> str:
    """Source between two markers. `end` is searched AFTER `start` — otherwise a
    generic marker like "\\n}\\n" matches earlier in the file, the slice comes
    back empty, and every `in` assertion against it passes vacuously."""
    a = _BOARD.index(start)
    b = _BOARD.index(end, a + len(start))
    assert b > a
    return _BOARD[a:b]


def test_board_reuses_the_chat_pricing_table():
    """One pricing table, not two drifting copies."""
    assert "import { getModelCost, isCostTrackedEndpoint } from './chatRenderer.js';" in _BOARD


def test_cache_tokens_are_priced_at_their_own_rates():
    """Cache reads bill at 0.1x and writes at 1.25x — not at the input rate."""
    assert "const _CACHE_READ_RATE = 0.1;" in _BOARD
    assert "const _CACHE_WRITE_RATE = 1.25;" in _BOARD
    eff = _slice("function _effectiveInputTokens(", "// Dollar estimate")
    assert "_CACHE_READ_RATE" in eff and "_CACHE_WRITE_RATE" in eff


def test_total_input_includes_cache_traffic():
    """The headline number is billed input, not just the uncached remainder."""
    badge = _slice("function _aiTokensHtml(", "function _aiSectionHtml(")
    assert "tok.cache_read" in badge and "tok.cache_write" in badge
    assert "totalIn" in badge
    # An all-cache run (in == 0) still has usage worth showing.
    assert "!tok.cache_read" in badge


def test_cost_is_per_model_and_skips_non_billable_endpoints():
    """Local and subscription endpoints must not be billed at cloud rates."""
    cost = _slice("function _aiCost(", "function _fmtCost(")
    assert "per_model" in cost
    assert "isCostTrackedEndpoint(t.endpoint)" in cost
    # Nothing priceable → no estimate at all, rather than a misleading $0.00.
    assert "return priced ? total : null;" in cost


def test_stage_comments_carry_their_own_cost():
    stats = _slice("function _commentStatsHtml(", "function _commentHtml(")
    assert "getModelCost(m.model" in stats
    assert "isCostTrackedEndpoint(m.endpoint)" in stats


def test_stats_get_their_own_row_and_never_break_mid_value():
    """In the header the chips fought the author/timestamp/delete button for
    width, and the squeezed flex row split values across lines ("59/" above
    "100")."""
    stats = _slice("function _commentStatsHtml(", "function _commentHtml(")
    assert 'class="board-comment-stats"' in stats
    # Own row, allowed to wrap as whole chips...
    assert ".board-comment-stats { display: flex; flex-wrap: wrap;" in _BOARD
    # ...and each chip stays on one line, with digits that line up.
    assert "white-space: nowrap" in _slice(".board-stat {", ".board-stat--cost")
    assert "font-variant-numeric: tabular-nums" in _BOARD
    # The head no longer carries them.
    head = _slice("function _commentHtml(", "\n}\n")
    assert "board-stat" not in head


def test_round_cap_is_visually_flagged_when_exhausted():
    """A run that used its whole budget was cut off — that has to read
    differently from one that stopped early on its own."""
    stats = _slice("function _commentStatsHtml(", "function _commentHtml(")
    assert "m.rounds >= m.max_rounds" in stats
    assert "board-stat--capped" in stats
    assert ".board-stat--capped { color: var(--red)" in _BOARD


def test_token_counts_roll_over_to_millions():
    """A cached agent run bills millions of input tokens; "3247k" is a number
    you have to stop and parse."""
    fmt = _slice("function _fmtTok(", "\n}\n")
    assert "1_000_000" in fmt and "'M'" in fmt
