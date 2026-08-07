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
            return "Implemented.", {"tokens_in": 1000, "tokens_out": 200,
                                    "cache_read": 40000, "cache_write": 3000,
                                    "model": "claude-opus-5", "endpoint": "https://api.example/v1"}, False
        return ("Fine.\nVERDICT: PASS", {"tokens_in": 500, "tokens_out": 50,
                                         "cache_read": 0, "cache_write": 0,
                                         "model": "claude-opus-5", "endpoint": "https://api.example/v1"}, False)

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    tokens = tp._get_state(tid, None).get("tokens")
    assert tokens["in"] == 1500
    assert tokens["out"] == 250
    # Cached input is billed input — kept separate because it prices at 0.1x
    # (read) and 1.25x (write), not at the fresh-input rate.
    assert tokens["cache_read"] == 40000
    assert tokens["cache_write"] == 3000
    # Per-model so a ticket whose stages ran on different models can be priced,
    # and so a local/subscription endpoint can be excluded from the estimate.
    assert tokens["per_model"]["claude-opus-5"] == {
        "in": 1500, "out": 250, "cache_read": 40000, "cache_write": 3000,
        "rounds": 0, "tool_calls": 0,
        "endpoint": "https://api.example/v1",
    }

    db = SessionLocal()
    try:
        metas = [json.loads(c.meta) for c in
                 db.query(TicketComment).filter(TicketComment.ticket_id == tid).all() if c.meta]
    finally:
        db.close()
    by_stage = {m["stage"]: m for m in metas}
    assert by_stage["coder"]["tokens_in"] == 1000
    assert by_stage["coder"]["cache_read"] == 40000
    assert by_stage["coder"]["model"] == "claude-opus-5"
    assert by_stage["reviewer"]["tokens_out"] == 50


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
