"""Reviewer RESPEC verdict + uncropped reviewer feedback.

Two regressions pinned here:

* A reviewer facing an unusable specification (exploration narrative instead
  of requirements, no acceptance criteria) could only bounce to the CODER —
  who can never fix a spec problem. ``VERDICT: RESPEC`` now sends the ticket
  back to New for a bounded Formulator rewrite, carrying the reviewer's notes
  as feedback and resetting the coder's retry budget for the fresh spec.

* ``_review_feedback`` used to hard-cut the reviewer's notes at 1500 chars
  ("…the comment composer has no file input, no…"), so both the bounce
  comment and the next stage's ONLY view of the review lost the actual fix
  list. It now passes the notes through whole (runaway-guarded tail-first,
  since REQUIRED CHANGES/SPEC PROBLEMS sit at the end).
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
def stage_config(monkeypatch):
    monkeypatch.setattr(
        tp, "get_stage_config",
        lambda stage: {"enabled": True, "name": stage.capitalize()},
    )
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


def _ticket_status(tid):
    db = SessionLocal()
    try:
        return db.query(Ticket).filter(Ticket.id == tid).first().status
    finally:
        db.close()


def _comments(tid):
    db = SessionLocal()
    try:
        rows = (db.query(TicketComment).filter(TicketComment.ticket_id == tid)
                .order_by(TicketComment.created_at.asc()).all())
        return [c.body for c in rows]
    finally:
        db.close()


_RESPEC_REVIEW = (
    "The description is an exploration narrative, not a spec.\n"
    "SPEC PROBLEMS:\n- no acceptance criteria\n- no concrete steps\n"
    "VERDICT: RESPEC"
)
_GOOD_SPEC = ("## Goal\nDo the thing.\n## Context\nx\n## Steps\n1. do it\n"
              "## Acceptance criteria\n- [ ] works\n## Out of scope\nnothing")


def test_respec_bounces_to_formulator_with_feedback(stage_config, monkeypatch):
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append((stage, feedback))
        if stage == "reviewer":
            first = sum(1 for s, _ in calls if s == "reviewer") == 1
            return _RESPEC_REVIEW if first else "All criteria MET.\nVERDICT: PASS"
        if stage == "formulator":
            return _GOOD_SPEC
        return "Implemented per spec."

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert [s for s, _ in calls] == ["coder", "reviewer", "formulator", "coder", "reviewer"]
    # The formulator got the reviewer's notes (minus the VERDICT control line).
    formulator_feedback = next(f for s, f in calls if s == "formulator")
    assert "SPEC PROBLEMS" in formulator_feedback
    assert "VERDICT" not in formulator_feedback
    # A fresh spec resets the coder budget.
    assert tp._get_state(tid, None).get("coder_retries") == 0
    assert _ticket_status(tid) == "Done"
    bodies = "\n".join(_comments(tid))
    assert "back to the Formulator" in bodies and "→ New" in bodies


def test_respec_is_bounded(stage_config, monkeypatch):
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append(stage)
        if stage == "reviewer":
            return _RESPEC_REVIEW
        return _GOOD_SPEC if stage == "formulator" else "Implemented per spec."

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    # One re-spec round, then the second RESPEC parks the ticket for the user.
    assert calls.count("formulator") == tp.MAX_SPEC_RETRIES
    assert _ticket_status(tid) == "Reviewable"
    assert tp._get_state(tid, None).get("status") == "error"
    assert "please check manually" in "\n".join(_comments(tid))


def test_review_feedback_is_not_cropped():
    fix_list = "REQUIRED CHANGES:\n" + "\n".join(
        f"- fix item {i} in board.js with plenty of explanatory detail" for i in range(40))
    text = ("The composer has no file input.\n" * 60) + fix_list + "\nVERDICT: CHANGES"
    out = tp._review_feedback(text)
    assert len(out) > 1500                      # old cap would have cut here
    assert "fix item 39" in out                 # the END of the fix list survives
    assert "VERDICT" not in out
    assert "…" not in out


def test_parse_verdict_knows_respec():
    assert tp._parse_verdict("notes\nVERDICT: RESPEC")[0] == "RESPEC"
