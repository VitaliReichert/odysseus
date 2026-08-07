"""End-to-end pipeline run over the REAL _run_agent/_run_stage.

The sibling tests stub _run_stage, so they never exercise the metrics capture
in _run_agent, the max_rounds settings override, or the child-ticket flow.
Here only stream_agent_loop itself is faked (an async generator emitting the
same SSE events the real loop yields, including the final metrics event), and
one full ticket is driven Formulator → Coder → Reviewer → Done. Verifies:

- per-stage token usage lands in each stage comment's meta column,
- the ticket-lifetime total accumulates in pipeline_state["tokens"],
- the settings max_rounds override (coder) vs. stage defaults reaches the loop,
- a reviewer EXTRA line creates a linked child ticket that is NOT enrolled,
- a coder-only pipeline (formulator+reviewer disabled) runs to Done.
"""

import asyncio
import json
import uuid

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketComment
import src.agent_loop as al
import src.ticket_pipeline as tp

STAGE_TOKENS = {
    "formulator": (1000, 100),
    "coder": (2000, 200),
    "reviewer": (3000, 300),
}

STAGE_TEXT = {
    "formulator": ("## Goal\nInstall the tool.\n## Context\nNone.\n## Steps\n1. Do it.\n"
                   "## Acceptance criteria\n- [ ] tool runs\n## Out of scope\nEverything else."),
    "coder": "- installed the tool\n- smoke test passed",
    "reviewer": ("MET: tool runs — verified via --help\n"
                 "EXTRA: Add a --version flag — would be handy\n"
                 "VERDICT: PASS"),
}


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
def fake_loop(monkeypatch, tmp_path):
    """Fake stream_agent_loop + stage config; returns the capture list."""
    captured = []
    stage_order = []

    def cfg(stage):
        c = {"enabled": True, "name": stage.capitalize()}
        if stage == "coder":
            c["workspace"] = str(tmp_path)
            c["max_rounds"] = 7      # settings override; other stages use defaults
        return c

    monkeypatch.setattr(tp, "get_stage_config", cfg)
    monkeypatch.setattr(tp, "_resolve_stage", lambda stage, owner: ("http://fake", "test-model", {}))

    async def fake_stream_agent_loop(**kwargs):
        # _drive persists the current stage right before running it.
        stage = tp._get_state(_current_tid[0], None).get("stage")
        captured.append({"stage": stage, "kwargs": kwargs})
        stage_order.append(stage)
        yield 'data: ' + json.dumps({"type": "tool_output", "tool": "bash", "output": "ok"}) + '\n\n'
        for chunk in STAGE_TEXT[stage].split("\n"):
            yield 'data: ' + json.dumps({"delta": chunk + "\n"}) + '\n\n'
        tin, tout = STAGE_TOKENS[stage]
        yield 'data: ' + json.dumps({"type": "metrics",
                                     "data": {"input_tokens": tin, "output_tokens": tout}}) + '\n\n'
        yield 'data: [DONE]\n\n'

    monkeypatch.setattr(al, "stream_agent_loop", fake_stream_agent_loop)
    return captured


_current_tid = [None]


def _make_ticket(stage="formulator"):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Install the tool", status="New", position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage=stage, status="queued", coder_retries=0)
    _current_tid[0] = tid
    return tid


def test_full_pipeline_records_usage_and_files_unenrolled_child(fake_loop):
    tid = _make_ticket()
    asyncio.run(tp._drive(tid, None))

    # Ticket finished and the description became the formulator's spec.
    db = SessionLocal()
    try:
        t = db.query(Ticket).filter(Ticket.id == tid).first()
        assert t.status == "Done"
        assert t.description.startswith("## Goal")
        comments = (db.query(TicketComment).filter(TicketComment.ticket_id == tid)
                    .order_by(TicketComment.created_at.asc()).all())
        metas = [json.loads(c.meta) for c in comments if c.meta]
        children = db.query(Ticket).filter(Ticket.parent_id == tid).all()
    finally:
        db.close()

    # Per-stage usage on the stage comments, in pipeline order. The model and
    # endpoint ride along so the board can price the run.
    assert [(m["stage"], m["tokens_in"], m["tokens_out"]) for m in metas] == [
        ("formulator", 1000, 100),
        ("coder", 2000, 200),
        ("reviewer", 3000, 300),
    ]
    assert all(m["model"] and m["endpoint"] for m in metas)
    # Lifetime total on the ticket.
    totals = tp._get_state(tid, None).get("tokens")
    assert (totals["in"], totals["out"]) == (6000, 600)

    # max_rounds: coder overridden via settings (7), others on stage defaults.
    rounds = {c["stage"]: c["kwargs"]["max_rounds"] for c in fake_loop}
    assert rounds == {"formulator": tp._STAGE_MAX_ROUNDS["formulator"],
                      "coder": 7,
                      "reviewer": tp._STAGE_MAX_ROUNDS["reviewer"]}

    # The EXTRA idea became a linked child in New — filed, but NOT enrolled.
    assert len(children) == 1
    child = children[0]
    assert child.status == "New"
    assert child.source == "agent"
    assert child.pipeline_state is None          # would be JSON if auto-enrolled
    assert not tp.is_active(child.id)
    assert "Add a --version flag" in child.title


def test_coder_only_pipeline_runs_to_done(fake_loop, monkeypatch, tmp_path):
    def cfg(stage):
        if stage != "coder":
            return {"enabled": False, "name": stage.capitalize()}
        return {"enabled": True, "name": "Coder", "endpoint_id": "ep1", "workspace": str(tmp_path)}

    monkeypatch.setattr(tp, "get_stage_config", cfg)
    monkeypatch.setattr(tp, "_coder_workspace", lambda: str(tmp_path))
    assert tp.missing_config() == []             # disabled stages don't block

    tid = _make_ticket(stage="formulator")       # enroll always enters at formulator
    asyncio.run(tp._drive(tid, None))

    db = SessionLocal()
    try:
        t = db.query(Ticket).filter(Ticket.id == tid).first()
        assert t.status == "Done"
        bodies = [c.body for c in db.query(TicketComment)
                  .filter(TicketComment.ticket_id == tid).all()]
    finally:
        db.close()
    joined = "\n".join(bodies)
    assert "Stage 'Formulator' is disabled" in joined
    assert "Stage 'Reviewer' is disabled" in joined
    assert "Implementation in the workspace complete" in joined
    # Only the coder consumed tokens.
    totals = tp._get_state(tid, None).get("tokens")
    assert (totals["in"], totals["out"]) == (2000, 200)
