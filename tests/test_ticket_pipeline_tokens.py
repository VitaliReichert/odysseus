"""Token transparency + partial-pipeline start.

Each stage run returns its token usage; the pipeline stores it on the stage's
comment (TicketComment.meta) and accumulates a ticket-lifetime total in
pipeline_state["tokens"]. Also covers the reworked missing_config(): disabled
stages are skipped, not blockers — a coder-only pipeline must be startable;
only enabled-but-unusable stages (or "nothing enabled at all") block.
"""

import asyncio
import json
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


def _make_ticket():
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Build the thing", status="Ready", position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage="coder")
    return tid


def test_stage_usage_lands_on_comment_and_ticket_total(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize()})
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "coder":
            return "Implemented.", {"tokens_in": 1000, "tokens_out": 200}
        return "Fine.\nVERDICT: PASS", {"tokens_in": 500, "tokens_out": 50}

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert tp._get_state(tid, None).get("tokens") == {"in": 1500, "out": 250}

    db = SessionLocal()
    try:
        metas = [json.loads(c.meta) for c in
                 db.query(TicketComment).filter(TicketComment.ticket_id == tid).all() if c.meta]
    finally:
        db.close()
    assert {"stage": "coder", "tokens_in": 1000, "tokens_out": 200} in metas
    assert {"stage": "reviewer", "tokens_in": 500, "tokens_out": 50} in metas


def test_bare_text_stage_result_still_works(monkeypatch):
    """Stubs (and the older contract) return plain text — must not crash."""
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize()})
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        return "Implemented." if stage == "coder" else "OK.\nVERDICT: PASS"

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert tp._get_state(tid, None).get("status") == "done"
    assert tp._get_state(tid, None).get("tokens") is None


def _cfgs(overrides):
    base = {
        "formulator": {"enabled": False},
        "coder": {"enabled": False},
        "reviewer": {"enabled": False},
    }
    base.update(overrides)
    return base


def test_missing_config_ignores_disabled_stages(monkeypatch):
    cfgs = _cfgs({"coder": {"enabled": True, "endpoint_id": "ep1"}})
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: cfgs[stage])
    monkeypatch.setattr(tp, "_coder_workspace", lambda: "/tmp/ws")
    assert tp.missing_config() == []


def test_missing_config_flags_enabled_but_unconfigured(monkeypatch):
    cfgs = _cfgs({"coder": {"enabled": True}})  # enabled, but no endpoint
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: cfgs[stage])
    assert tp.missing_config() == ["Coder"]


def test_missing_config_flags_coder_without_workspace(monkeypatch):
    cfgs = _cfgs({"coder": {"enabled": True, "endpoint_id": "ep1"}})
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: cfgs[stage])
    monkeypatch.setattr(tp, "_coder_workspace", lambda: "")
    assert tp.missing_config() == ["Coder (Workspace)"]


def test_missing_config_requires_at_least_one_stage(monkeypatch):
    cfgs = _cfgs({})
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: cfgs[stage])
    assert tp.missing_config() == ["all stages disabled — enable at least one"]
