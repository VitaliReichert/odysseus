"""An abandoned "+ New ticket" placeholder is deleted when its popup closes.

"+ New ticket" creates a real ticket immediately (title "Untitled") and opens
the full detail popup. If the user closes that popup without having entered
anything, the empty ticket used to stay on the board as an "Untitled" card.
It is now deleted on close — through the same DELETE /api/tickets/{id} the
normal Delete button uses — while a ticket the user did fill in, even only
partially, is always kept.

Only the ticket the CURRENT "+ New ticket" click created is ever cleaned up:
an existing empty "Untitled" ticket that is merely opened and closed is left
alone.

This runs board.js for real inside jsdom; each scenario gets its own node
process (see board_placeholder_cleanup_harness.mjs).
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(__file__).resolve().parent / "board_placeholder_cleanup_harness.mjs"

pytestmark = pytest.mark.skipif(
    not shutil.which("node") or not (ROOT / "node_modules" / "jsdom").exists(),
    reason="needs node + the jsdom dev dependency",
)

_CACHE: dict = {}


def run(scenario: str) -> dict:
    """Run one harness scenario in its own process and return its measurements."""
    if scenario not in _CACHE:
        result = subprocess.run(
            ["node", str(HARNESS), scenario],
            cwd=ROOT, capture_output=True, text=True, timeout=180,
        )
        if result.returncode != 0:
            pytest.fail(f"harness {scenario} failed:\n{result.stdout}\n{result.stderr}")
        # The app logs a couple of banner lines on boot; the JSON is the last one.
        line = [ln for ln in result.stdout.splitlines() if ln.startswith("{")][-1]
        _CACHE[scenario] = json.loads(line)
    return _CACHE[scenario]


# --- creation is unchanged -------------------------------------------------

def test_new_ticket_still_creates_immediately_and_opens_the_popup():
    d = run("create")
    assert d["postCount"] == 1
    assert d["postedTitle"] == "Untitled"
    assert d["detailOpened"] is True
    assert d["cardOnBoard"] is True


# --- abandoned placeholder is cleaned up on every close path ---------------

@pytest.mark.parametrize("scenario", [
    "close_x_empty",          # X / close button
    "close_escape_empty",     # Escape key
    "close_backdrop_empty",   # click on the backdrop outside the popup
])
def test_untouched_placeholder_is_deleted_on_close(scenario):
    d = run(scenario)
    assert d["deletes"] == ["NEW1"], "the placeholder must be DELETEd"
    assert d["ticketsLeft"] == [], "nothing may survive on the server"
    assert d["cardIds"] == [], "no ghost card may remain in client state"
    assert d["untitledCards"] == 0, 'no "Untitled" card may appear'
    assert d["dialogOpen"] is False


def test_a_title_that_was_typed_and_cleared_again_is_still_a_placeholder():
    # Emptiness is judged by the CONTENT at close time, not by keystrokes.
    d = run("close_title_typed_then_cleared")
    assert d["deletes"] == ["NEW1"]
    assert d["untitledCards"] == 0


# --- anything the user filled in is kept -----------------------------------

def test_a_typed_title_keeps_the_ticket_with_that_title():
    d = run("close_with_title")
    assert d["deletes"] == []
    assert d["ticketsLeft"] == [{"id": "NEW1", "title": "Fix the login bug"}]
    assert d["cardIds"] == ["NEW1"]
    assert [p["patch"]["title"] for p in d["puts"]] == ["Fix the login bug"]


@pytest.mark.parametrize("scenario,field,value", [
    ("close_with_description", "description", "Some notes about what to do."),
    ("close_with_assignee", "assignee", "vitali"),
    ("close_with_priority", "priority", "high"),
])
def test_any_other_filled_field_keeps_the_ticket(scenario, field, value):
    d = run(scenario)
    assert d["deletes"] == [], f"a ticket with a {field} must not be deleted"
    assert d["cardIds"] == ["NEW1"]
    # The value the user entered is persisted, not lost on close.
    assert d["puts"] and d["puts"][-1]["patch"][field] == value


# --- existing tickets are never touched ------------------------------------

def test_an_existing_untitled_ticket_is_never_deleted():
    d = run("existing_untitled_untouched")
    assert d["opened"] is True
    assert d["deletes"] == [], "only the just-created placeholder may be cleaned up"
    assert d["ticketsLeft"] == [{"id": "OLD1", "title": "Untitled"}]
    assert d["cardIds"] == ["OLD1"]


# --- failure case ----------------------------------------------------------

def test_a_failing_delete_closes_quietly_and_keeps_the_ticket():
    d = run("delete_fails")
    assert d["threw"] is False, "no exception may propagate to the UI"
    assert d["dialogOpen"] is False, "the popup still closes normally"
    assert d["ticketsLeft"] == [{"id": "NEW1", "title": "Untitled"}]
    assert d["cardIds"] == ["NEW1"], "the ticket stays visible on the board"
    assert d["loggedError"] is True, "the error is logged to the console"
    assert d["errorDialog"] is False, "no error dialog is shown to the user"
