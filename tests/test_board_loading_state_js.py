"""The board's first paint must be clean: no "Loading…" leaking into column 1.

`_renderLoading()` used to write a single `<div class="board-empty">Loading…</div>`
into `#board-columns`. The first real render went through the morph path (the
placeholder *is* an element child), and the morph only diffs element children —
so the bare text node "Loading…" survived inside the first column and pushed the
"New" header down relative to the other four.

The loading state is now a skeleton of the real board (five columns, status
dots, skeleton cards, `aria-busy="true"`) which `_renderBoard()` explicitly
drops before the first real paint.

This runs board.js for real inside jsdom (see board_loading_state_harness.mjs).
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(__file__).resolve().parent / "board_loading_state_harness.mjs"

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


def test_the_loading_state_is_a_full_board_skeleton(dom):
    assert dom["skeletonColumnsWhileLoading"] == 5
    assert dom["ariaBusyWhileLoading"] == "true"
    assert dom["skeletonStatusesWhileLoading"] == [
        "New", "Ready", "Working", "Reviewable", "Done",
    ]
    assert dom["skelCardsWhileLoading"] > 0


def test_the_loaded_board_has_five_columns_and_no_placeholder_left(dom):
    assert dom["columnsAfterLoad"] == 5
    assert "Loading" not in dom["columnsText"]
    assert dom["skelCardsAfterLoad"] == 0
    assert not dom["ariaBusyAfterLoad"]


def test_the_first_column_head_is_clean(dom):
    head = dom["firstColumnHeadText"]
    assert "Loading" not in head
    assert head.strip().startswith("New")


def test_every_column_head_carries_its_status_dot(dom):
    assert dom["dotStatuses"] == ["New", "Ready", "Working", "Reviewable", "Done"]


def test_empty_columns_use_the_dedicated_drop_zone_hint(dom):
    assert dom["columnEmptyCount"] > 0
    assert dom["legacyEmptyInColumns"] == 0


def test_the_real_cards_are_rendered(dom):
    assert dom["cardIds"] == ["T1", "T2"]
