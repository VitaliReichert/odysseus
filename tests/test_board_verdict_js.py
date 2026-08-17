"""The board must answer "did it work?" without reading the stage comments.

A finished AI run used to leave nothing but its long comments behind: to find
out whether the reviewer passed the ticket you had to scroll through the whole
transcript. The pipeline now writes a one-line verdict into
`pipeline_state.outcome`, and the board renders it twice — as a compact chip on
the card and as a banner at the top of the detail dialog.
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


def test_outcome_meta_maps_every_result_to_a_label_and_colour():
    meta = _slice("function _outcomeMeta(", "\n}\n")
    assert "'pass':" in meta and "'✅ Passed'" in meta
    assert "'fail':" in meta and "'❌ Failed'" in meta
    assert "'changes':" in meta and "'🔁 Changes needed'" in meta
    # Colour classes the CSS knows about.
    for cls in ("'ok'", "'warn'", "'bad'", "'neutral'"):
        assert cls in meta
    # No outcome at all → no banner, no chip.
    assert "return null" in meta


def test_detail_dialog_renders_a_keyed_verdict_banner():
    """data-id is mandatory: the dialog morph matches children by key."""
    banner = _slice("function _verdictBannerHtml(", "\n}\n")
    assert 'data-id="verdict"' in banner
    assert 'id="bd-verdict"' in banner
    assert "board-verdict-label" in banner and "board-verdict-text" in banner
    assert "_timeAgo(" in banner
    # Everything the pipeline wrote is untrusted text.
    assert "_esc(oc.summary" in banner and "_esc(oc.by" in banner
    # Never over a running stage — the live block already says what's happening.
    assert "_isAiRunning(t)" in banner


def test_every_non_running_branch_of_the_ai_section_shows_the_verdict():
    ai = _slice("function _aiSectionHtml(", "\n}\n")
    assert "const verdict = _verdictBannerHtml(t);" in ai
    # Including the branch that used to return '' for a finished ticket.
    assert "return verdict;" in ai
    assert ai.count("${verdict}") >= 3


def test_card_shows_a_compact_verdict_chip_with_the_summary_as_tooltip():
    card = _slice("function _cardHtml(", "\n}\n")
    assert "verdict-${_esc(ocMeta.cls)}" in card
    assert 'title="${_esc(oc.summary' in card
    # Label only on the card; the running pill and the chip never both show.
    assert "!running && ps ? ps.outcome : null" in card
    assert "${verdictChip}" in card


def test_verdict_variants_are_styled():
    styles = _slice("function _injectStyles(", "\n}\n")
    assert ".board-verdict {" in styles
    for cls in ("--ok", "--warn", "--bad", "--neutral"):
        assert f".board-verdict{cls}" in styles
    for cls in ("ok", "warn", "bad", "neutral"):
        assert f".board-chip.verdict-{cls}" in styles


def test_both_polls_repaint_when_the_verdict_lands():
    """Not in the signature → the verdict only shows after a reopen."""
    detail = _slice("function _detailSignature(", "\n}\n")
    assert "ps.outcome" in detail
    board = _slice("function _boardSignature(", "\n}\n")
    assert "ps.outcome" in board
