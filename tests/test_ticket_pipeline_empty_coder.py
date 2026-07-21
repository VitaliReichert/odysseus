"""Coder stage must not advance to Reviewable on an empty model response.

A transient endpoint failure (rate-limit burst, provider hiccup) makes the
coder's agent run finish instantly with the LLM core's canned "The model
returned an empty response…" text. The pipeline used to post "Implementation
complete → Reviewable" anyway, so the reviewer kept reporting "git diff is
empty; nothing changed" and the review budget was burned on no-ops. The guard
retries the coder with a backoff and, if it stays empty, parks the ticket back
in Ready with pipeline status "error".
"""

import asyncio
import uuid

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketComment
import src.ticket_pipeline as tp

_EMPTY = "The model returned an empty response. Please try again or switch to a different model."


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
def fast_pipeline(monkeypatch):
    monkeypatch.setattr(tp, "CODER_EMPTY_BACKOFF_S", 0.0)
    monkeypatch.setattr(
        tp, "get_stage_config",
        lambda stage: {"enabled": True, "name": stage.capitalize()},
    )
    yield


def _make_ticket(status="Ready"):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Build the thing", status=status, position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage="coder")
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


def test_persistently_empty_coder_parks_ticket(fast_pipeline, monkeypatch):
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append(stage)
        return _EMPTY

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    # 1 initial + CODER_EMPTY_RETRIES retries, all coder; the reviewer never ran.
    assert calls == ["coder"] * (tp.CODER_EMPTY_RETRIES + 1)
    assert _ticket_status(tid) == "Ready"
    assert tp._get_state(tid, None).get("status") == "error"
    bodies = "\n".join(_comments(tid))
    assert "returned no output" in bodies
    assert "Reviewable" not in bodies  # never claimed "Implementation complete"


def test_empty_then_success_reaches_reviewer(fast_pipeline, monkeypatch):
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append(stage)
        if stage == "coder":
            return _EMPTY if calls.count("coder") == 1 else "Created architect.html as specified."
        return "Everything checks out.\nVERDICT: PASS"

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert calls == ["coder", "coder", "reviewer"]
    assert _ticket_status(tid) == "Done"
    assert tp._get_state(tid, None).get("status") == "done"


def test_normal_coder_run_is_untouched(fast_pipeline, monkeypatch):
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "coder":
            return "Implemented the feature, tests pass."
        return "Looks right.\nVERDICT: PASS"

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert _ticket_status(tid) == "Done"
    bodies = "\n".join(_comments(tid))
    assert "Implementation in the workspace complete" in bodies
    assert "returned no output" not in bodies
