"""A transient provider outage must not end a stage run — or decide a ticket.

Ticket be81847e: the reviewer had done 33 genuine rounds when one DeepSeek
stream connect returned 503. The loop ended the run on that single error, the
narration (ending mid-investigation) had no VERDICT line, and the one-word
fallback grader read the unfinished notes and answered PASS — the ticket moved
to Done on a verdict nobody reached.

Three layers pinned here:
* stream_agent_loop retries a round that died BEFORE producing anything
  (``transport_retries``, off by default so chat still fails fast).
* _run_agent marks a run that still died in ``usage["died"]`` instead of
  returning it as a normal completion (whose meta was silently NULL).
* _drive re-runs a died stage once, and if it dies again parks the ticket —
  it never routes (or grades) the partial text.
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

_ERROR_CHUNK = (
    'event: error\n'
    'data: {"error": "Cannot reach https://api.deepseek.com", "status": 503}\n\n'
)


def _collect(gen):
    async def _run():
        return [c async for c in gen]
    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# stream_agent_loop: the in-run round retry
# ---------------------------------------------------------------------------


def _patch_common(monkeypatch):
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda *_a, **_k: set(), raising=False)
    monkeypatch.setattr(al, "_TRANSPORT_RETRY_DELAYS", (0.0,), raising=False)


def _run_loop(monkeypatch, rounds, transport_retries):
    """Drive the REAL loop; `rounds` maps LLM call number -> list of chunks
    (default: a plain-text answer). Returns (chunks_seen, llm_calls)."""
    calls = {"n": 0}

    async def _fake_stream(_candidates, messages, **kwargs):
        calls["n"] += 1
        for chunk in rounds.get(calls["n"], [
            'data: {"delta": "All done."}\n\n',
            "data: [DONE]\n\n",
        ]):
            yield chunk

    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
    gen = al.stream_agent_loop(
        "https://api.openai.com/v1", "gpt-4o",
        [{"role": "user", "content": "Review the change."}],
        max_rounds=6,
        relevant_tools={"bash"},
        transport_retries=transport_retries,
    )
    return _collect(gen), calls["n"]


def test_transient_error_before_output_is_retried(monkeypatch):
    _patch_common(monkeypatch)
    chunks, n_calls = _run_loop(monkeypatch, {1: [_ERROR_CHUNK]}, transport_retries=2)

    assert n_calls == 2  # the dropped round was re-sent
    assert any('"transport_retry"' in c for c in chunks)
    assert any('All done.' in c for c in chunks)
    # The error was absorbed, not forwarded as a terminal failure.
    assert not any(c.startswith("event: error") for c in chunks)


def test_no_retries_keeps_the_fail_fast_contract(monkeypatch):
    """transport_retries=0 (chat): one call, the error is forwarded, run over."""
    _patch_common(monkeypatch)
    chunks, n_calls = _run_loop(monkeypatch, {1: [_ERROR_CHUNK]}, transport_retries=0)

    assert n_calls == 1
    assert any(c.startswith("event: error") for c in chunks)
    assert not any('"transport_retry"' in c for c in chunks)


def test_non_transient_status_is_not_retried(monkeypatch):
    """A 401 is a configuration problem — resending it would loop on it."""
    _patch_common(monkeypatch)
    auth_error = 'event: error\ndata: {"error": "Unauthorized", "status": 401}\n\n'
    chunks, n_calls = _run_loop(monkeypatch, {1: [auth_error]}, transport_retries=2)

    assert n_calls == 1
    assert any(c.startswith("event: error") for c in chunks)


def test_error_after_round_output_stays_terminal(monkeypatch):
    """Once the round streamed content, a blind resend would duplicate it."""
    _patch_common(monkeypatch)
    chunks, n_calls = _run_loop(
        monkeypatch,
        {1: ['data: {"delta": "Half a thought"}\n\n', _ERROR_CHUNK]},
        transport_retries=2)

    assert n_calls == 1
    assert any(c.startswith("event: error") for c in chunks)
    assert any('"agent_terminal"' in c for c in chunks)


def test_retry_budget_is_finite(monkeypatch):
    """Every call fails: 1 + transport_retries calls, then terminal error."""
    _patch_common(monkeypatch)
    always = {i: [_ERROR_CHUNK] for i in range(1, 10)}
    chunks, n_calls = _run_loop(monkeypatch, always, transport_retries=2)

    assert n_calls == 3  # 1 + 2 retries, NOT max_rounds
    assert any(c.startswith("event: error") for c in chunks)


# ---------------------------------------------------------------------------
# _run_agent: a died run is marked, not passed off as a completion
# ---------------------------------------------------------------------------


def _run_agent_with(monkeypatch, events):
    captured = {}

    async def fake_loop(**kwargs):
        captured.update(kwargs)
        for e in events:
            yield e

    monkeypatch.setattr(al, "stream_agent_loop", fake_loop)

    async def _no_grace(**kwargs):
        raise AssertionError("grace summary must not run for a died run")
    import src.task_endpoint as te
    monkeypatch.setattr(te, "task_llm_call_async", _no_grace)

    result = asyncio.run(tp._run_agent(
        system="s", user="u", chat_url="http://x", model="m", headers={},
        owner=None, workspace=None, relevant={"bash"}, disabled=set(),
        max_rounds=5,
    ))
    return result, captured


def test_run_agent_marks_a_died_run(monkeypatch):
    (text, usage, exhausted), captured = _run_agent_with(monkeypatch, [
        'data: {"delta": "TOKEN came back empty - let me inspect."}\n\n',
        _ERROR_CHUNK,
    ])
    assert usage["died"] == "HTTP 503: Cannot reach https://api.deepseek.com"
    assert "TOKEN came back empty" in text
    assert exhausted is False
    # The pipeline is the unattended caller: it opts into the in-run retries.
    assert captured["transport_retries"] == tp.STAGE_TRANSPORT_RETRIES


def test_run_agent_died_with_no_text_skips_the_grace_summary(monkeypatch):
    (text, usage, _), _ = _run_agent_with(monkeypatch, [_ERROR_CHUNK])
    assert usage["died"]
    assert text == "(no output)"


def test_run_agent_clean_run_has_no_died_marker(monkeypatch):
    (text, usage, _), _ = _run_agent_with(monkeypatch, [
        'data: {"delta": "VERDICT: PASS"}\n\n',
        "data: [DONE]\n\n",
    ])
    assert text == "VERDICT: PASS"
    assert usage is None  # no metrics event, and nothing died


# ---------------------------------------------------------------------------
# _drive: a died stage is re-run, then parked — never routed or graded
# ---------------------------------------------------------------------------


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
    monkeypatch.setattr(tp, "STAGE_DIED_BACKOFF_S", 0.0)

    async def _no_grading(*a, **k):
        raise AssertionError("a died run must never reach the fallback grader")
    monkeypatch.setattr(tp, "_extract_verdict", _no_grading)
    yield


def _make_ticket(status="Reviewable", stage="reviewer"):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Fix the thing", status=status, position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage=stage)
    return tid


def _ticket_status(tid):
    db = SessionLocal()
    try:
        return db.get(Ticket, tid).status
    finally:
        db.close()


def _comments(tid):
    db = SessionLocal()
    try:
        return [(c.author, c.body, c.meta) for c in
                db.query(TicketComment).filter_by(ticket_id=tid).all()]
    finally:
        db.close()


_DIED = {"died": "HTTP 503: Cannot reach https://api.deepseek.com"}
_CUT_OFF_REVIEW = "All 194 tests pass. shell/exec works. TOKEN came back empty - let me inspect."


def test_died_reviewer_is_retried_then_routes_normally(all_stages, monkeypatch):
    tid = _make_ticket()
    runs = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        runs.append(stage)
        if len(runs) == 1:
            return _CUT_OFF_REVIEW, dict(_DIED), False
        return "Everything checks out.\nVERDICT: PASS", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert runs == ["reviewer", "reviewer"]  # the died run was re-run in place
    assert _ticket_status(tid) == "Done"
    assert tp._get_state(tid, None)["outcome"]["result"] == "pass"
    assert any("retrying the stage" in body for _, body, _ in _comments(tid))


def test_reviewer_that_keeps_dying_is_parked_not_graded(all_stages, monkeypatch):
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        return _CUT_OFF_REVIEW, dict(_DIED), False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    # Parked in place: no Done, no invented verdict, a human decides.
    assert _ticket_status(tid) == "Reviewable"
    oc = tp._get_state(tid, None)["outcome"]
    assert oc["result"] == "error"
    assert "transport error" in oc["summary"]
    park = [m for _, body, m in _comments(tid) if "nothing was inferred" in body]
    assert park and "died" in (park[0] or "")  # the meta column carries the reason


def test_died_coder_is_parked_before_reaching_the_reviewer(all_stages, monkeypatch):
    """The gate is generic: a died coder must not advance to Reviewable either."""
    tid = _make_ticket(status="Ready", stage="coder")
    runs = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        runs.append(stage)
        return "Half-implemented, then the stream dropped.", dict(_DIED), False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert runs == ["coder", "coder"]
    assert _ticket_status(tid) != "Reviewable"
    assert tp._get_state(tid, None)["outcome"]["result"] == "error"
