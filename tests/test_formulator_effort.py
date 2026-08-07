"""Deep-think spec synthesis: the formulator reasons hard where it is safe.

The agent loop keeps history in OpenAI format, so Anthropic thinking blocks
cannot be replayed across tool rounds — thinking must stay OFF during
exploration. The pipeline therefore writes the final spec in ONE tool-less
call with adaptive thinking at a configurable effort (default xhigh for the
formulator), pinned to the formulator's own endpoint. llm_core gates the
`thinking` / `output_config.effort` fields per model generation, because an
unsupported field or level is a hard 400.
"""
import asyncio
import uuid

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketComment
from src.llm_core import _anthropic_effort_config, _build_anthropic_payload
import src.ticket_pipeline as tp

_SPEC = ("## Goal\nDo the thing.\n## Context\nx\n## Steps\n1. do it\n"
         "## Acceptance criteria\n- [ ] works\n## Out of scope\nnothing")
_DEEP_SPEC = _SPEC.replace("Do the thing.", "Do the thing, precisely.")
_NARRATION = "Explored board.js and upload_handler. Let me check the composer next."


# ── llm_core: per-model gating ───────────────────────────────────────────────

@pytest.mark.parametrize("model,expected", [
    ("claude-opus-4-8", ({"type": "adaptive"}, "xhigh")),
    ("claude-opus-4-7", ({"type": "adaptive"}, "xhigh")),
    ("claude-opus-5", ({"type": "adaptive"}, "xhigh")),          # major-only future id
    ("claude-sonnet-5", ({"type": "adaptive"}, "xhigh")),
    ("claude-opus-4-6", ({"type": "adaptive"}, "high")),         # xhigh arrived with 4.7
    ("claude-sonnet-4-6", ({"type": "adaptive"}, "high")),
    ("claude-opus-4-5", (None, "high")),                         # effort only, no adaptive
    ("claude-fable-5", (None, "xhigh")),                         # thinking always on
    ("claude-mythos-5", (None, "xhigh")),
    ("claude-haiku-4-5", (None, None)),                          # effort errors on haiku
    ("claude-sonnet-4-5", (None, None)),                         # effort errors on sonnet 4.5
    ("claude-opus-4-20250514", (None, None)),                    # dated Opus 4.0 — date ≠ minor
    ("claude-3-5-sonnet-20241022", (None, None)),                # legacy — date ≠ major
    ("qwen3:32b", (None, None)),                                 # non-Claude
])
def test_effort_config_gating(model, expected):
    assert _anthropic_effort_config(model, "xhigh") == expected


@pytest.mark.parametrize("effort", ["", None, "turbo", "XHIGHER"])
def test_invalid_effort_yields_nothing(effort):
    assert _anthropic_effort_config("claude-opus-4-8", effort) == (None, None)


def test_payload_carries_thinking_and_effort():
    p = _build_anthropic_payload("claude-opus-4-8", [{"role": "user", "content": "x"}],
                                 0.3, 1024, effort="xhigh")
    assert p["thinking"] == {"type": "adaptive"}
    assert p["output_config"] == {"effort": "xhigh"}


def test_payload_without_effort_is_unchanged():
    p = _build_anthropic_payload("claude-opus-4-8", [{"role": "user", "content": "x"}],
                                 0.3, 1024)
    assert "thinking" not in p and "output_config" not in p


def test_sonnet5_effort_overrides_thinking_disable():
    # Without effort, Sonnet 5 is forced thinking-off (history-replay limits);
    # a single-shot effort call turns adaptive thinking back on.
    off = _build_anthropic_payload("claude-sonnet-5", [{"role": "user", "content": "x"}], 0.3, 1024)
    on = _build_anthropic_payload("claude-sonnet-5", [{"role": "user", "content": "x"}],
                                  0.3, 1024, effort="high")
    assert off["thinking"] == {"type": "disabled"}
    assert on["thinking"] == {"type": "adaptive"}


def test_unsupported_model_gets_no_reasoning_fields():
    p = _build_anthropic_payload("claude-haiku-4-5", [{"role": "user", "content": "x"}],
                                 0.3, 1024, effort="xhigh")
    assert "thinking" not in p and "output_config" not in p


# ── ticket_pipeline: _stage_effort ───────────────────────────────────────────

@pytest.mark.parametrize("cfg_value,expected", [
    (None, "xhigh"),            # unset → formulator default
    ("", "xhigh"),              # empty → formulator default
    ("HIGH", "high"),           # normalized
    ("off", ""),                # explicit opt-out
    ("nonsense", "xhigh"),      # invalid → default
])
def test_stage_effort_formulator(monkeypatch, cfg_value, expected):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"effort": cfg_value} if cfg_value is not None else {})
    assert tp._stage_effort("formulator") == expected


def test_stage_effort_other_stages_default_off(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: {})
    assert tp._stage_effort("coder") == ""
    assert tp._stage_effort("reviewer") == ""


# ── ticket_pipeline: _drive synthesis flow ───────────────────────────────────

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
        db.add(Ticket(id=tid, owner=None, title="T", description="Raw ticket.",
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


def _stub_stages(monkeypatch, formulator_text):
    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        if stage == "formulator":
            return formulator_text
        if stage == "coder":
            return "Implemented per spec."
        return "All criteria MET.\nVERDICT: PASS"
    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)


def test_synthesis_runs_by_default_and_wins(monkeypatch):
    # Even when the exploration text contains a usable draft, the deep-think
    # synthesis call writes the spec that lands.
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize()})
    tid = _make_ticket()
    _stub_stages(monkeypatch, _NARRATION + "\n" + _SPEC)
    seen = {}

    async def fake_rescue(ticket_id, owner, narration, **kwargs):
        seen.update(kwargs)
        seen["narration"] = narration
        return _DEEP_SPEC
    monkeypatch.setattr(tp, "_spec_rescue", fake_rescue)

    asyncio.run(tp._drive(tid, None))
    assert seen["effort"] == "xhigh"
    assert seen["out_of_steps"] is False
    assert _SPEC in seen["narration"]           # notes carry the draft
    assert _description(tid) == _DEEP_SPEC


def test_failed_synthesis_falls_back_to_inline_draft(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize()})
    tid = _make_ticket()
    _stub_stages(monkeypatch, _NARRATION + "\n" + _SPEC)

    async def fake_rescue(ticket_id, owner, narration, **kwargs):
        return None  # synthesis endpoint down / no structured output
    monkeypatch.setattr(tp, "_spec_rescue", fake_rescue)

    asyncio.run(tp._drive(tid, None))
    assert _description(tid) == _SPEC           # in-loop draft still lands


def test_effort_off_skips_synthesis(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize(),
                                       "effort": "off"})
    tid = _make_ticket()
    _stub_stages(monkeypatch, _SPEC)
    called = []

    async def fake_rescue(ticket_id, owner, narration, **kwargs):
        called.append(1)
        return _DEEP_SPEC
    monkeypatch.setattr(tp, "_spec_rescue", fake_rescue)

    asyncio.run(tp._drive(tid, None))
    assert not called
    assert _description(tid) == _SPEC


def test_synthesis_call_pins_effort_and_timeout(monkeypatch):
    tid = _make_ticket()
    monkeypatch.setattr(tp, "_resolve_stage", lambda stage, owner: ("http://x", "claude-opus-4-8", {}))
    seen = {}

    async def fake_llm(candidates, **kwargs):
        seen["candidates"] = candidates
        seen.update(kwargs)
        return _DEEP_SPEC

    async def fake_quiet(reason):
        return None
    import src.llm_core as lc
    import src.task_endpoint as te
    import src.interactive_gate as ig
    monkeypatch.setattr(lc, "llm_call_async_with_fallback", fake_llm)
    monkeypatch.setattr(te, "resolve_task_candidates", lambda **kw: [])
    monkeypatch.setattr(ig, "wait_for_interactive_quiet", fake_quiet)

    out = asyncio.run(tp._spec_rescue(tid, None, _NARRATION,
                                      effort="xhigh", out_of_steps=False))
    assert out == _DEEP_SPEC
    assert seen["effort"] == "xhigh"
    assert seen["timeout"] == 300               # deep thinking needs headroom
    assert seen["candidates"][0] == ("http://x", "claude-opus-4-8", {})
    user_msg = seen["messages"][-1]["content"]
    assert "SMALLER model" in user_msg          # synthesis-flavored prompt
    assert "ran out of steps" not in user_msg
