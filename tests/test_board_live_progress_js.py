"""The board must show what a running stage is doing, not just that one is.

Before this, a ticket in the AI pipeline rendered "✦ AI working…" and a stage
name — and nothing else until the stage finished and posted its comment. A
reviewer wedged 40 minutes on one hung `pytest` looked exactly like a reviewer
that was working. The pipeline now mirrors its live activity into
pipeline_state.live (src/ticket_pipeline.py); these assertions cover the half
that renders it.
"""
from pathlib import Path

_BOARD = (Path(__file__).resolve().parent.parent / "static" / "js" / "board.js").read_text(encoding="utf-8")


def _slice(start: str, end: str) -> str:
    """Source between two markers. `end` is searched AFTER `start` — otherwise a
    generic marker matches earlier in the file, the slice comes back empty, and
    every `in` assertion against it passes vacuously."""
    a = _BOARD.index(start)
    b = _BOARD.index(end, a + len(start))
    assert b > a
    return _BOARD[a:b]


def test_live_panel_renders_the_agents_actual_activity():
    """Step, elapsed time, the running command and its output tail, and the
    agent's own text — the things that distinguish stuck from busy."""
    live = _slice("function _aiLiveHtml(", "function _aiSectionHtml(")
    for field in ("live.round", "live.max_rounds", "live.elapsed_s",
                  "live.tool", "live.command", "live.tool_elapsed_s",
                  "live.tail", "live.text", "live.thinking"):
        assert field in live, f"live panel ignores {field}"
    # Every one of those is model/tool-produced text — it must be escaped.
    assert "_esc(live.tool)" in live
    assert "_esc(live.tail)" in live
    assert "_esc(live.text)" in live
    assert "_esc(live.note)" in live


def test_live_panel_is_attached_to_the_running_state():
    """It has to actually be in the dialog, under the AI box."""
    running = _slice("function _aiSectionHtml(", "function _skillChipsHtml(")
    assert "_aiLiveHtml(ps)" in running


def test_detail_signature_tracks_the_live_block():
    """The detail view skips re-renders when its signature is unchanged. The
    live panel changes every couple of seconds and none of it appears in the
    other signature fields — without this the "live" view never moves."""
    sig = _slice("function _detailSignature(", "function _pipelineState(")
    assert "_liveSignature(ps)" in sig
    live_sig = _slice("function _liveSignature(", "// Compact signature of what the detail view shows")
    for field in ("l.round", "l.tool", "l.command", "l.tool_elapsed_s", "l.note"):
        assert field in live_sig
    # Lengths, not contents: a fast-streaming agent would otherwise rebuild a
    # multi-kB signature string on every poll.
    assert "(l.text || '').length" in live_sig
    assert "(l.thinking || '').length" in live_sig


def test_board_cards_show_the_step_but_are_not_keyed_on_the_live_stream():
    """A step counter on the card tells advancing from wedged at a glance —
    but keying the board signature on the 2s live flush would repaint every
    column continuously."""
    card = _slice("function _cardHtml(", "function _bindBoardEvents(")
    assert "live.round" in card
    board_sig = _slice("function _boardSignature(", "function _scheduleLivePoll(")
    assert "ps.live.round" in board_sig
    for noisy in ("elapsed_s", "live.text", "live.tail", "tool_elapsed_s"):
        assert noisy not in board_sig, f"board signature must not change with {noisy}"


def test_detail_poll_keeps_up_with_the_pipeline_writer():
    """Polling slower than the writer just adds lag to a view whose whole
    point is being current (LIVE_FLUSH_INTERVAL_S = 2.0s)."""
    assert "const AI_POLL_MS = 2000;" in _BOARD
    poll = _slice("function _scheduleAiPoll(", "// Board-wide live poll")
    assert "}, AI_POLL_MS);" in poll


def test_live_panes_follow_the_stream_without_fighting_the_user():
    """Auto-scroll to the newest output, but only when the user is already at
    the bottom — scrolling up to read must not be undone 2s later."""
    capture = _slice("function _captureDetailState(", "function _restoreDetailState(")
    assert "liveAtBottom" in capture
    assert "scrollHeight - el.scrollTop - el.clientHeight" in capture
    restore = _slice("function _restoreDetailState(", "// Returns true if it actually re-rendered")
    assert "was === undefined || was" in restore
    assert "el.scrollTop = el.scrollHeight" in restore
