"""The open ticket must survive an agent update without being rebuilt.

The board polls `/api/tickets/<id>` every couple of seconds while the pipeline
runs. It used to answer every poll with `modal.innerHTML = _detailHtml(data)`:
the whole dialog was thrown away and re-created, which destroys the scroll
container. Anyone reading a long agent output was slammed back to the top every
two seconds, and a ticket appeared to close and re-open on each tick.

The dialog is now updated INCREMENTALLY — nodes whose rendered value did not
change are left in place, list entries are matched by their `data-id`, and a
poll that brings no news performs no DOM write at all.

These run board.js for real inside jsdom (see board_incremental_harness.mjs)
and assert on node identity: if an update replaces a node instead of updating
it, the reference taken before the update no longer matches the document.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(__file__).resolve().parent / "board_incremental_harness.mjs"

pytestmark = pytest.mark.skipif(
    not shutil.which("node") or not (ROOT / "node_modules" / "jsdom").exists(),
    reason="needs node + the jsdom dev dependency",
)


@pytest.fixture(scope="module")
def dom():
    """Run the harness once; every assertion reads from the same DOM session."""
    result = subprocess.run(
        ["node", str(HARNESS)],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    if result.returncode != 0:
        pytest.fail(f"harness failed:\n{result.stdout}\n{result.stderr}")
    # The app logs a couple of banner lines on boot; the JSON is the last one.
    line = [ln for ln in result.stdout.splitlines() if ln.startswith("{")][-1]
    return json.loads(line)


def test_harness_actually_opened_a_ticket(dom):
    """Guard the guard: if the dialog never opened, every assertion below would
    pass vacuously against an empty DOM."""
    assert dom["cardFound"] is True
    assert dom["detailOpened"] is True
    assert dom["hasLiveOut"] is True, "no live output pane to scroll"
    assert dom["hasCommentDataId"] is True, "comments need stable data-id keys"


# ---------------------------------------------------------------------------
# No-op refresh
# ---------------------------------------------------------------------------

def test_unchanged_refresh_writes_nothing_to_the_dom(dom):
    assert dom["noopMutations"] == 0
    assert dom["noopScrollTop"] == 120


# ---------------------------------------------------------------------------
# Scroll position
# ---------------------------------------------------------------------------

def test_scroll_position_survives_an_update(dom):
    """The actual bug: the user was 120px into the dialog and got sent home."""
    assert dom["bodyScrollAfterStream"] == 120
    assert dom["bodyScrollAfterComment"] == 120
    assert dom["bodyScrollAfterStatus"] == 120


def test_the_dialog_follows_new_comments_when_it_was_parked_at_the_end(dom):
    """The other half of the rule: a reader at the newest comment must not be
    left behind either. The body was at its end (2200) when a fourth comment
    grew it, so it follows to the new end (2400) instead of freezing."""
    assert dom["bodyStartedAtBottom"] is True
    assert dom["bodyScrollWhenFollowing"] == 2400


def test_output_pane_follows_the_stream_when_it_was_at_the_bottom(dom):
    assert dom["liveOutStartedAtBottom"] is True
    # scrollHeight 1000 - clientHeight 140 = pinned to the end.
    assert dom["liveOutScrollAfterStream"] == 860


def test_output_pane_does_not_move_when_the_user_scrolled_up(dom):
    """New lines arrived while the user was reading at offset 200. The pane
    must stay exactly there — this is the "springt wieder hoch" complaint."""
    assert dom["liveOutScrollAfterScrollUp"] == 200


# ---------------------------------------------------------------------------
# Nodes are updated, not replaced
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", [
    "sameModalNode", "sameBodyNode", "sameLiveOutNode",
    "sameComment1Node", "sameCommentInput", "sameStatusNode", "sameTitleNode",
])
def test_existing_nodes_are_preserved_across_an_update(dom, key):
    assert dom[key] is True, f"{key}: node was replaced instead of updated"


def test_new_output_is_appended_to_the_existing_text(dom):
    assert dom["liveOutText"] == "line1\nline2\nline3\nline4\n"


def test_a_streaming_update_is_a_handful_of_writes_not_a_rebuild(dom):
    """A full rebuild of this dialog is hundreds of mutations."""
    assert 0 < dom["streamMutations"] <= 20


# ---------------------------------------------------------------------------
# The live block changes shape while it streams
#
# Both of these used to slide every following element one (or two) positions
# out of place, because unkeyed children are matched by position: the output
# pane was rebuilt mid-read, and when the run ended the entire lower half of
# the dialog was rewritten into its neighbours. Every element the pipeline can
# add or remove now carries a data-id, so it is matched by name.
# ---------------------------------------------------------------------------

def test_the_output_pane_survives_the_command_that_produced_it_finishing(dom):
    assert dom["hasOutPaneWithTool"] is True
    assert dom["toolRowGone"] is True, "the harness did not exercise the shape change"
    assert dom["sameOutPaneAfterToolEnded"] is True, "output pane was rebuilt"
    assert dom["outScrollAfterToolEnded"] == 200, "the reader was scrolled away"
    assert dom["outTextAfterToolEnded"] == "A\nB\nC\nD\n"


def test_sections_below_the_ai_block_stay_put_when_the_run_ends(dom):
    assert dom["aiSectionGone"] is True
    assert dom["sameCommentsBoxAfterAiGone"] is True
    assert dom["sameHistoryBoxAfterAiGone"] is True
    assert dom["sameCommentAfterAiGone"] is True
    assert dom["commentCountAfterAiGone"] == 4


# ---------------------------------------------------------------------------
# Lists are append-only
# ---------------------------------------------------------------------------

def test_new_comments_append_and_old_ones_are_reused(dom):
    assert dom["commentIds"] == ["c1", "c2"]
    assert dom["comment1SurvivedAppend"] is True


# ---------------------------------------------------------------------------
# Status, focus, and the board underneath
# ---------------------------------------------------------------------------

def test_status_change_lands_in_the_existing_select(dom):
    assert dom["statusValue"] == "Reviewable"


def test_the_ticket_stays_open_across_updates(dom):
    assert dom["detailStillOpen"] is True
    assert dom["detailStillOpenAfterBoardRefresh"] is True


def test_an_unsaved_comment_draft_is_not_eaten_by_a_refresh(dom):
    assert dom["draftSurvived"] == "a draft the user is typing"


def test_board_cards_are_updated_in_place_too(dom):
    """Rebuilding the list would destroy the card the open ticket came from."""
    assert dom["cardInBoardBefore"] is True
    assert dom["sameCardNodeNoChange"] is True
    assert dom["sameCardNodeAfterChange"] is True
    assert dom["cardCommentCount"] is True, "card did not pick up the new count"
