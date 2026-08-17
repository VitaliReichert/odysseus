""""+ New ticket" must open the real ticket popup, not the inline composer.

Clicking the toolbar button used to render the small inline composer inside the
"New" column: a textarea for the title and nothing else. The ticket is now
created immediately (POST /api/tickets with the placeholder title "Untitled")
and the SAME full detail dialog a card click opens is shown for it — title,
status, priority, assignee, group, description, comments and history — while
the new card appears on the board behind it.

This runs board.js for real inside jsdom (see board_new_ticket_harness.mjs).
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(__file__).resolve().parent / "board_new_ticket_harness.mjs"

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


def test_the_detail_dialog_opens_instead_of_the_inline_composer(dom):
    assert dom["detailOpened"] is True
    assert dom["composerOpened"] is False


def test_the_dialog_is_the_full_ticket_popup(dom):
    assert dom["titleFieldPresent"] is True
    assert dom["descriptionFieldPresent"] is True
    assert dom["saveButtonPresent"] is True
    assert dom["commentInputPresent"] is True


def test_the_new_ticket_starts_in_the_new_column(dom):
    assert dom["statusSelectValue"] == "New"
    assert dom["postedStatus"] == "New"


def test_the_card_is_on_the_board_behind_the_dialog(dom):
    assert dom["cardOnBoard"] is True


def test_exactly_one_ticket_is_created(dom):
    assert dom["postCount"] == 1
