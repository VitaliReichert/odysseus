"""Every finished run leaves a one-line verdict behind.

The stage comments are the full agent output — accurate and unreadable. To tell
whether a ticket's AI run actually worked you had to scroll through all of it.
The pipeline now records a short verdict in ``pipeline_state["outcome"]`` at
every point where a run ends, derived from the branch it already took (no extra
model call), and the board renders it as a chip on the card and a banner at the
top of the detail dialog.
"""

import asyncio
import uuid

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketComment
import src.ticket_pipeline as tp


@pytest.fixture(autouse=True)
def _clean_tables():
    cdb.Base.metadata.create_all(cdb.engine)
    db = SessionLocal()
    try:
        db.query(TicketComment).delete()
        db.query(Ticket).delete()
        db.commit()
    finally:
        db.close()
    yield


@pytest.fixture
def all_stages(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize()})
    yield


def _make_ticket(status="Ready", stage="coder"):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Build the thing", status=status, position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage=stage)
    return tid


def _outcome(tid):
    return tp._get_state(tid, None).get("outcome")


def _assert_one_line(summary):
    assert summary
    assert "\n" not in summary
    assert len(summary) <= 200


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------


def test_one_line_collapses_and_truncates():
    """A summary is a banner line, not a transcript."""
    out = tp._one_line("a\n\nb" * 200)
    assert "\n" not in out
    assert len(out) <= 200
    assert out.endswith("…")
    # No spaces near the cut: the ellipsis must fit *inside* the limit, not be
    # appended on top of a full-length slice (that used to yield 201 chars).
    assert len(tp._one_line("x" * 400)) <= 200
    assert len(tp._one_line("x" * 201)) <= 200
    assert tp._one_line("x" * 400).endswith("…")
    # Short text passes through untouched apart from whitespace collapsing.
    assert tp._one_line("  keep   it\tshort  ") == "keep it short"


def test_set_outcome_writes_exactly_the_expected_keys():
    tid = _make_ticket()
    tp._set_outcome(tid, None, result="pass", summary="All good.\nReally.",
                    verdict="PASS", by="Reviewer")
    oc = _outcome(tid)
    assert set(oc) == {"result", "verdict", "by", "summary", "at"}
    assert oc["result"] == "pass" and oc["verdict"] == "PASS" and oc["by"] == "Reviewer"
    assert oc["at"].endswith("Z")
    _assert_one_line(oc["summary"])


# ---------------------------------------------------------------------------
# Driven runs
# ---------------------------------------------------------------------------


def test_pass_run_records_a_pass_outcome(all_stages, monkeypatch):
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "coder":
            return "Implemented.", None, False
        return "Everything checks out.\nVERDICT: PASS", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    oc = _outcome(tid)
    assert oc["result"] == "pass"
    assert oc["verdict"] == "PASS"
    assert "passed" in oc["summary"].lower()
    _assert_one_line(oc["summary"])


def test_changes_until_the_retries_run_out_records_changes(all_stages, monkeypatch):
    """The reviewer never accepts it — the run ends 'changes needed', not 'done'."""
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "coder":
            return "Implemented (again).", None, False
        return "Still not right.\nVERDICT: CHANGES", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    oc = _outcome(tid)
    assert oc["result"] == "changes"
    assert oc["verdict"] == "CHANGES"
    _assert_one_line(oc["summary"])


def test_fail_until_the_retries_run_out_records_fail(all_stages, monkeypatch):
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "coder":
            return "Implemented (again).", None, False
        return "No.\nVERDICT: FAIL", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    oc = _outcome(tid)
    assert oc["result"] == "fail"
    assert oc["verdict"] == "FAIL"


def test_capped_coder_records_incomplete(all_stages, monkeypatch):
    """A coder that keeps running out of steps never got reviewed at all."""
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        return "Half way through installing things.", None, True

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    oc = _outcome(tid)
    assert oc["result"] == "incomplete"
    _assert_one_line(oc["summary"])


def test_done_without_a_reviewer_is_marked_unreviewed(monkeypatch):
    """Reviewer disabled → Done, but nobody checked the work."""
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": stage == "coder", "name": stage.capitalize()})
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage != "coder":
            raise RuntimeError("__disabled__")
        return "Implemented.", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert _outcome(tid)["result"] == "unreviewed"


def test_stage_timeout_records_an_error(all_stages, monkeypatch):
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    oc = _outcome(tid)
    assert oc["result"] == "error"
    _assert_one_line(oc["summary"])


# ---------------------------------------------------------------------------
# Starting again clears the old verdict
# ---------------------------------------------------------------------------


def test_enroll_clears_a_stale_outcome(monkeypatch):
    """A ticket the AI is re-doing must not still say "✅ Passed"."""
    tid = _make_ticket(status="New", stage=None)
    tp._set_outcome(tid, None, result="pass", summary="Review passed.", verdict="PASS")
    assert _outcome(tid)["result"] == "pass"

    async def noop(*a, **kw):
        return None

    # Only the enrolment bookkeeping is under test — don't actually drive it.
    monkeypatch.setattr(tp, "start_next_if_idle", noop)
    monkeypatch.setattr(tp, "_spawn", lambda coro: coro.close())
    asyncio.run(tp.enroll_and_start(tid, None))

    assert _outcome(tid) is None
