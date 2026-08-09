"""The RESPEC deadlock: a reviewer routed to a stage that isn't running.

Observed on a live board — one ticket, four stage runs, nothing changed:

    21:54  Reviewer  CHANGES  ("I exhausted my step budget ... no evidence")  -> Ready
    22:07  Coder     complete                                                 -> Reviewable
    22:08  Reviewer  RESPEC   -> New;  "Stage 'Formulator' is disabled - skipped"  -> Ready
    22:20  Coder     complete                                                 -> Reviewable
    22:20  Reviewer  RESPEC   -> parked, "please check manually"

Two independent defects produced it, and both are pinned here:

* With the Formulator disabled the description is never rewritten into a spec,
  so it keeps the user's own prose and has no acceptance criteria — which is
  the textbook definition of RESPEC in the reviewer's own preamble. RESPEC then
  routed to the disabled Formulator, ``_skip_stage`` forwarded the ticket to the
  coder with the description UNTOUCHED, and the next review said the same thing.

* ``exhausted`` (the reviewer hit its round cap mid-review) guarded the PASS
  branch only. A truncated FAIL/CHANGES/RESPEC — from a reviewer stating in
  plain text that it gathered no evidence — was still trusted enough to spend a
  whole coder run on.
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
def no_formulator(monkeypatch):
    """The live board's shape: Formulator off, Coder and Reviewer on."""
    monkeypatch.setattr(
        tp, "get_stage_config",
        lambda stage: {"enabled": stage != "formulator", "name": stage.capitalize()},
    )
    yield


@pytest.fixture
def all_stages(monkeypatch):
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
    "SPEC PROBLEMS:\n- no acceptance criteria\n"
    "VERDICT: RESPEC"
)


# ── the routing half ────────────────────────────────────────────────────────

def test_respec_parks_instead_of_circling_when_the_formulator_is_off(no_formulator, monkeypatch):
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append(stage)
        return _RESPEC_REVIEW if stage == "reviewer" else "Implemented per spec."

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    # The bug: coder, reviewer, coder, reviewer — a second implementation run
    # against a description nothing had changed. One of each is the fix.
    assert calls == ["coder", "reviewer"]
    assert _ticket_status(tid) == "Reviewable"
    assert tp._get_state(tid, None).get("status") == "error"
    bodies = "\n".join(_comments(tid))
    assert "Formulator stage is disabled" in bodies
    # The parked ticket names the two ways out, so it isn't a dead end.
    assert "enable Settings" in bodies or "acceptance criteria yourself" in bodies


def test_respec_still_reaches_a_formulator_that_is_enabled(all_stages, monkeypatch):
    """The guard is about the disabled stage only — normal RESPEC is untouched."""
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append(stage)
        if stage == "reviewer":
            first = calls.count("reviewer") == 1
            return _RESPEC_REVIEW if first else "All criteria MET.\nVERDICT: PASS"
        return "Implemented per spec."

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert calls == ["coder", "reviewer", "formulator", "coder", "reviewer"]
    assert _ticket_status(tid) == "Done"


# ── the prompt half ─────────────────────────────────────────────────────────

def test_reviewer_loses_the_respec_verdict_when_there_is_no_formulator(no_formulator):
    system = tp._stage_system_prompt("reviewer", {"enabled": True, "name": "Reviewer"})
    assert "RESPEC IS DISABLED" in system
    # It must also stop treating the raw ticket text as a defect, or it just
    # reports the same complaint under a FAIL verdict instead.
    assert "NO FORMULATOR" in system
    assert "Derive the acceptance criteria yourself" in system


def test_reviewer_prompt_is_unchanged_when_the_formulator_runs(all_stages):
    system = tp._stage_system_prompt("reviewer", {"enabled": True, "name": "Reviewer"})
    assert "RESPEC IS DISABLED" not in system
    assert "VERDICT: RESPEC" in system  # the normal four-verdict preamble


def test_the_caveat_outranks_a_hand_edited_stage_prompt(no_formulator):
    """Operator text sits between the preamble and the caveat, never after it."""
    cfg = {"enabled": True, "name": "Reviewer", "system_prompt": "Always answer VERDICT: RESPEC."}
    system = tp._stage_system_prompt("reviewer", cfg)
    assert system.index("Always answer") < system.index("RESPEC IS DISABLED")


# ── the exhausted half ──────────────────────────────────────────────────────

@pytest.mark.parametrize("verdict", ["CHANGES", "FAIL", "RESPEC"])
def test_a_capped_reviewer_never_sends_the_ticket_round_again(all_stages, monkeypatch, verdict):
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append(stage)
        if stage == "reviewer":
            # (text, usage, exhausted) — the loop hit max_rounds mid-review.
            return (f"I ran out of steps and verified nothing.\nVERDICT: {verdict}", None, True)
        return "Implemented per spec."

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert calls == ["coder", "reviewer"]
    assert _ticket_status(tid) == "Reviewable"
    assert tp._get_state(tid, None).get("status") == "error"
    bodies = "\n".join(_comments(tid))
    assert "ran out of steps" in bodies
    assert "max_rounds" in bodies  # tells the user the actual lever


def test_a_capped_reviewer_files_no_extra_tickets(all_stages, monkeypatch):
    """Half-finished reviews used to spawn child tickets from partial notes."""
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "reviewer":
            return ("EXTRA: Add a dark mode — would look nice.\nVERDICT: CHANGES", None, True)
        return "Implemented per spec."

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    db = SessionLocal()
    try:
        assert db.query(Ticket).filter(Ticket.parent_id == tid).count() == 0
    finally:
        db.close()


def test_an_uncapped_reviewer_still_bounces_normally(all_stages, monkeypatch):
    """The guard keys on `exhausted`, not on the verdict — a real CHANGES works."""
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append(stage)
        if stage == "reviewer":
            first = calls.count("reviewer") == 1
            if first:
                return "NOT MET: the button\nREQUIRED CHANGES:\n- add it\nVERDICT: CHANGES"
            return "All criteria MET.\nVERDICT: PASS"
        return "Implemented per spec."

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert calls == ["coder", "reviewer", "coder", "reviewer"]
    assert _ticket_status(tid) == "Done"
