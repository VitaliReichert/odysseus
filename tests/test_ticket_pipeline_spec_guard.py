"""Formulator output must be a STRUCTURED spec before it replaces the description.

A stage run's text is every streamed delta concatenated — exploration
narration included. When the formulator's round cap hit mid-exploration, its
output ended in "Let me check the composer …" with no spec at all, yet the
pipeline replaced the ticket description with that narrative and handed it to
the coder. Now the harness extracts the spec (first Goal heading onward, must
contain Acceptance criteria), makes ONE tool-less rescue call to turn the
exploration notes into a spec when it is missing, and keeps the original
description when even that fails.
"""

import asyncio
import uuid

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketComment
import src.ticket_pipeline as tp

_NARRATION = (
    "I now have full grounding. Comments and descriptions already render markdown "
    "including images via /api/upload/{id}. The consistent, minimal solution: reuse the "
    "existing /api/upload endpoint. Let me check the composer (new ticket) area for "
    "scope decision and confirm bd-desc-edit toggling."
)
_SPEC = ("## Goal\nAttach images to ticket comments.\n## Context\nboard.js composer\n"
         "## Steps\n1. add attach button\n## Acceptance criteria\n- [ ] image renders\n"
         "## Out of scope\nchat uploads")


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
    # effort "off": these tests pin the BASE spec-guard machinery (extract /
    # rescue / keep-original). The deep-think synthesis layered on top of it
    # is covered by test_formulator_effort.py.
    monkeypatch.setattr(
        tp, "get_stage_config",
        lambda stage: {"enabled": True, "name": stage.capitalize(), "effort": "off"},
    )
    yield


def _make_ticket(description="Original raw ticket text from the user."):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Image upload", description=description,
                      status="New", position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage="formulator")
    return tid


def _description(tid):
    db = SessionLocal()
    try:
        return db.query(Ticket).filter(Ticket.id == tid).first().description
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


def _stub_stages(monkeypatch, formulator_text):
    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "formulator":
            return formulator_text
        if stage == "coder":
            return "Implemented per spec."
        return "All criteria MET.\nVERDICT: PASS"
    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)


# ── _extract_spec ────────────────────────────────────────────────────────────

def test_extract_spec_rejects_narration():
    assert tp._extract_spec(_NARRATION) is None


def test_extract_spec_strips_leading_narration():
    assert tp._extract_spec(_NARRATION + "\n" + _SPEC) == _SPEC


def test_extract_spec_accepts_plain_spec():
    assert tp._extract_spec(_SPEC) == _SPEC


def test_extract_spec_requires_acceptance_criteria():
    assert tp._extract_spec("## Goal\nDo the thing, thoroughly and completely.") is None


def test_extract_spec_rejects_empty():
    assert tp._extract_spec("") is None
    assert tp._extract_spec(None) is None


# ── _drive routing ───────────────────────────────────────────────────────────

def test_narration_triggers_rescue_and_spec_lands(stage_config, monkeypatch):
    tid = _make_ticket()
    _stub_stages(monkeypatch, _NARRATION)

    async def fake_rescue(ticket_id, owner, narration, **kwargs):
        assert "Let me check the composer" in narration
        return _SPEC
    monkeypatch.setattr(tp, "_spec_rescue", fake_rescue)

    asyncio.run(tp._drive(tid, None))
    assert _description(tid) == _SPEC
    assert "Ticket reformulated" in "\n".join(_comments(tid))


def test_embedded_spec_needs_no_rescue(stage_config, monkeypatch):
    tid = _make_ticket()
    _stub_stages(monkeypatch, _NARRATION + "\n" + _SPEC)
    called = []

    async def fake_rescue(ticket_id, owner, narration, **kwargs):
        called.append(1)
        return None
    monkeypatch.setattr(tp, "_spec_rescue", fake_rescue)

    asyncio.run(tp._drive(tid, None))
    assert not called
    assert _description(tid) == _SPEC  # narration stripped, spec kept


def test_failed_rescue_keeps_original_description(stage_config, monkeypatch):
    original = "Original raw ticket text from the user."
    tid = _make_ticket(original)
    _stub_stages(monkeypatch, _NARRATION)

    async def fake_rescue(ticket_id, owner, narration, **kwargs):
        return "Sorry, here is some more prose instead of a spec."
    monkeypatch.setattr(tp, "_spec_rescue", fake_rescue)

    asyncio.run(tp._drive(tid, None))
    assert _description(tid) == original
    assert "no structured spec" in "\n".join(_comments(tid))


# ── _spec_rescue prompt plumbing ─────────────────────────────────────────────

def test_spec_rescue_sends_notes_to_model(monkeypatch):
    tid = _make_ticket()
    monkeypatch.setattr(tp, "_resolve_stage", lambda stage, owner: ("http://x", "m", {}))
    seen = {}

    async def fake_llm(candidates, **kwargs):
        seen["candidates"] = candidates
        seen.update(kwargs)
        return _SPEC

    async def fake_quiet(reason):
        return None
    import src.llm_core as lc
    import src.task_endpoint as te
    import src.interactive_gate as ig
    monkeypatch.setattr(lc, "llm_call_async_with_fallback", fake_llm)
    monkeypatch.setattr(te, "resolve_task_candidates", lambda **kw: [("http://task", "small", {})])
    monkeypatch.setattr(ig, "wait_for_interactive_quiet", fake_quiet)

    out = asyncio.run(tp._spec_rescue(tid, None, _NARRATION))
    assert out == _SPEC
    # The formulator's OWN endpoint is pinned first; the task chain follows.
    assert seen["candidates"][0] == ("http://x", "m", {})
    assert ("http://task", "small", {}) in seen["candidates"]
    user_msg = seen["messages"][-1]["content"]
    assert "Let me check the composer" in user_msg          # notes made it in
    assert "Original raw ticket text" in user_msg           # original description too
    assert "ran out of steps" in user_msg                   # rescue-flavored prompt
    assert seen["messages"][0]["content"] == tp.CORE_PREAMBLE["formulator"]
    assert seen.get("effort") is None
