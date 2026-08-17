"""A stage that hangs must end, and a stage that runs must be visible.

The regression, from a real ticket: the Reviewer called

    cd /app/workspace/odysseus && python -m pytest tests/ -q … | tail -15

on round 12 and the command never returned. Three things then went wrong at
once, and the ticket sat in Reviewable for over 40 minutes:

* the bash tool's own cap is an HOUR, which is a reasonable default for chat
  (a human watches the stream and can cancel) and useless for an unattended
  pipeline stage;
* nothing else bounded the stage either, so the pipeline had no way to notice;
* and stage output is only written to the ticket when the stage ENDS, so the
  board showed "✦ AI working…" and nothing else — a wedged reviewer and a busy
  one were indistinguishable.

So: one tool call is bounded (the agent survives it and carries on), the whole
stage is bounded as a backstop (it parks the ticket with an explanation), and
the agent's live activity is mirrored into pipeline_state as it happens.

The stage backstop then over-corrected. A flat wall clock cannot tell a wedged
stage from a slow one, and an overnight run proved which way it errs: two
Reviewers were killed at exactly 3600.0s while mid-round, each waiting on a
background test run it was polling with `sleep 300`/`sleep 420`, and each lost
its entire review to a comment insisting it was "almost certainly stuck, not
slow". So the wedge detector now measures what "wedged" actually means —
silence, via the same live-progress events already being reported — and the
wall clock is demoted to an absolute ceiling that says so when it fires.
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


def _make_ticket(status="Reviewable", stage="reviewer"):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Install the thing", status=status, position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage=stage)
    return tid


def _bodies(tid):
    db = SessionLocal()
    try:
        return [c.body for c in db.query(TicketComment)
                .filter(TicketComment.ticket_id == tid)
                .order_by(TicketComment.created_at.asc()).all()]
    finally:
        db.close()


# ---------------------------------------------------------------------------
# One tool call is bounded — the agent survives it
# ---------------------------------------------------------------------------


def test_hung_tool_is_killed_and_the_agent_keeps_going(monkeypatch):
    """The exact failure: a bash call that never returns.

    The agent must get a normal tool result saying the call was killed and go
    on to produce its verdict — killing the RUN would trade a 40-minute hang
    for a lost review.
    """
    cancelled = {"v": False}
    rounds = {"n": 0}

    async def _never_returns(block, *a, progress_cb=None, **k):
        if progress_cb:
            await progress_cb({"elapsed_s": 0.1, "tail": "collecting tests…"})
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled["v"] = True     # the subprocess kill path
            raise
        return ("bash", {"output": "never", "exit_code": 0})

    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "execute_tool_block", _never_returns, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda *_a, **_k: set(), raising=False)

    calls = [{"name": "bash", "arguments": json.dumps({"command": "python -m pytest tests/"})}]

    async def _fake_stream(_candidates, messages, **kwargs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            yield f'data: {json.dumps({"type": "tool_calls", "calls": calls})}\n\n'
        else:
            yield f'data: {json.dumps({"delta": "Could not run the suite. VERDICT: CHANGES"})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)

    async def _run():
        out = []
        async for chunk in al.stream_agent_loop(
            "https://api.anthropic.com/v1/messages", "claude-opus-5",
            [{"role": "user", "content": "review it"}],
            max_rounds=3, relevant_tools={"bash"},
            tool_timeout=0.3,
        ):
            out.append(chunk)
        return "".join(out)

    joined = asyncio.run(_run())

    assert cancelled["v"] is True, "the hung tool task must be cancelled, which kills its subprocess"
    # The model is TOLD, as a normal tool result — otherwise it just sees a
    # gap and retries the same command.
    assert "no result after" in joined
    assert '"exit_code": 124' in joined         # the conventional timeout exit code
    assert "Do NOT retry it unchanged" in joined
    # And the run continued to a usable answer rather than dying with the tool.
    assert "VERDICT: CHANGES" in joined


def test_no_tool_timeout_by_default(monkeypatch):
    """Chat keeps its behaviour: a human is watching and can cancel."""
    finished = {"v": False}

    async def _slow_but_finishes(block, *a, progress_cb=None, **k):
        await asyncio.sleep(0.05)
        finished["v"] = True
        return ("bash", {"output": "done", "exit_code": 0})

    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "execute_tool_block", _slow_but_finishes, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda *_a, **_k: set(), raising=False)

    calls = [{"name": "bash", "arguments": json.dumps({"command": "ls"})}]
    rounds = {"n": 0}

    async def _fake_stream(_candidates, messages, **kwargs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            yield f'data: {json.dumps({"type": "tool_calls", "calls": calls})}\n\n'
        else:
            yield f'data: {json.dumps({"delta": "ok"})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)

    async def _run():
        return "".join([c async for c in al.stream_agent_loop(
            "https://x", "m", [{"role": "user", "content": "go"}],
            max_rounds=3, relevant_tools={"bash"})])

    joined = asyncio.run(_run())
    assert finished["v"] is True
    assert "TIMED OUT" not in joined


def test_pipeline_stages_pass_a_tool_timeout(monkeypatch):
    """The pipeline is the unattended caller, so it must set the bound."""
    seen = {}

    async def fake_stream(**kwargs):
        seen.update(kwargs)
        yield 'data: {"delta": "hi"}\n\n'

    monkeypatch.setattr(al, "stream_agent_loop", fake_stream)
    asyncio.run(tp._run_agent(
        system="s", user="u", chat_url="http://x", model="m", headers={},
        owner=None, workspace=None, relevant=set(), disabled=set(), max_rounds=5,
        tool_timeout=42.0,
    ))
    assert seen["tool_timeout"] == 42.0


def test_stage_timeouts_are_configurable_with_sane_defaults(monkeypatch):
    """0/blank/garbage in settings must fall back, never disable the bound."""
    cfg = {}
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: cfg)

    cfg.clear()
    assert tp._stage_seconds("reviewer", "tool_timeout", 600.0) == 600.0
    cfg.update({"tool_timeout": 0})
    assert tp._stage_seconds("reviewer", "tool_timeout", 600.0) == 600.0
    cfg.update({"tool_timeout": ""})
    assert tp._stage_seconds("reviewer", "tool_timeout", 600.0) == 600.0
    cfg.update({"tool_timeout": "not a number"})
    assert tp._stage_seconds("reviewer", "tool_timeout", 600.0) == 600.0
    cfg.update({"tool_timeout": 900})
    assert tp._stage_seconds("reviewer", "tool_timeout", 600.0) == 900.0
    # Every stage has a wall-clock backstop, and the coder's is the longest.
    assert set(tp._STAGE_MAX_SECONDS) == set(tp.STAGES)
    assert tp._STAGE_MAX_SECONDS["coder"] == max(tp._STAGE_MAX_SECONDS.values())


# ---------------------------------------------------------------------------
# The whole stage is bounded — backstop for hangs the tool cap can't see
# ---------------------------------------------------------------------------


def _fast_deadlines(monkeypatch, *, stall, ceiling):
    """Shrink both stage deadlines so a test can hit them in milliseconds."""
    monkeypatch.setattr(tp, "_STALL_POLL_S", 0.02)
    monkeypatch.setattr(tp, "_STALL_TOOL_MARGIN_S", 0.0)
    monkeypatch.setattr(tp, "_STAGE_TOOL_TIMEOUT", 0.0)
    monkeypatch.setattr(tp, "_STAGE_STALL_SECONDS", stall)
    monkeypatch.setattr(tp, "_STAGE_MAX_SECONDS", {"reviewer": ceiling})


def test_wedged_stage_is_aborted_and_says_so(all_stages, monkeypatch):
    """A stage that never returns must park the ticket with an explanation
    instead of leaving it "running" forever."""
    tid = _make_ticket()
    # Ceiling far away: what ends this run is the silence, not the clock.
    _fast_deadlines(monkeypatch, stall=0.15, ceiling=600.0)

    async def wedged(stage, ticket_id, owner, feedback=None):
        await asyncio.sleep(30)

    monkeypatch.setattr(tp, "_run_stage", wedged)
    asyncio.run(tp._drive(tid, None))

    joined = "\n".join(_bodies(tid))
    assert "was aborted" in joined
    assert "did nothing" in joined
    assert "wedged rather than slow" in joined
    state = tp._get_state(tid, None)
    assert state.get("status") == "error"
    assert state.get("stage") is None           # unlocked for re-assignment
    assert state.get("live") is None            # no phantom "still working" panel


def test_a_busy_stage_is_never_called_wedged(all_stages, monkeypatch):
    """The regression this whole mechanism exists for.

    Two overnight Reviewers were killed at exactly 3600.0s while mid-round,
    waiting on a background test run they were polling with `sleep 300`. Both
    were working; the flat wall clock could not tell that from a hang, so both
    reviews were destroyed under a comment insisting the stage was "almost
    certainly stuck". Activity must buy a stage time, no matter how long it has
    already been running.
    """
    tid = _make_ticket()
    _fast_deadlines(monkeypatch, stall=0.2, ceiling=600.0)

    async def busy(stage, ticket_id, owner, feedback=None, *, pulse=None):
        # Runs for many stall windows, but never silent for one of them.
        for _ in range(20):
            await asyncio.sleep(0.05)
            pulse.touch("bash: sleep 300; tail -3 /tmp/revfull.log")
        return "All good.\nVERDICT: PASS", None, False

    monkeypatch.setattr(tp, "_run_stage", busy)
    asyncio.run(tp._drive(tid, None))

    joined = "\n".join(_bodies(tid))
    assert "was aborted" not in joined
    assert "Review passed" in joined


def test_ceiling_abort_does_not_claim_the_stage_was_stuck(all_stages, monkeypatch):
    """Hitting the ceiling while still active is a budget limit, not a hang —
    and the comment must point at a Settings field that actually exists."""
    tid = _make_ticket()
    _fast_deadlines(monkeypatch, stall=600.0, ceiling=0.2)

    async def busy_forever(stage, ticket_id, owner, feedback=None, *, pulse=None):
        while True:
            await asyncio.sleep(0.02)
            pulse.touch("bash: sleep 420; tail -8 /tmp/step16.log")

    monkeypatch.setattr(tp, "_run_stage", busy_forever)
    asyncio.run(tp._drive(tid, None))

    joined = "\n".join(_bodies(tid))
    assert "ceiling" in joined
    assert "still working when it was cut off" in joined
    assert "stuck" not in joined
    # The knob it names must be a real, persisted setting (see test below).
    assert "Max seconds" in joined
    # And it must say where the stage died, not just that it did.
    assert "sleep 420" in joined
    assert tp._get_state(tid, None).get("stage") is None


def test_live_progress_is_what_feeds_the_watchdog():
    """The wiring the watchdog stands on: every event the agent loop reports
    counts as being alive, and the timer-driven heartbeat does NOT.

    Getting that backwards either way is silent and expensive — count the
    heartbeat and nothing is ever detected as wedged; miss a real event and a
    working stage gets killed, which is the bug this replaced.
    """
    pulse = tp._Pulse()
    live = tp._LiveProgress("t", None, "reviewer", "Reviewer", 25, pulse=pulse)

    def _stamps(fn):
        before = pulse.at
        pulse.at = before - 5.0          # age the pulse, then act
        fn()
        return pulse.at > before - 5.0

    assert _stamps(lambda: live.round(3))
    assert _stamps(lambda: live.text("thinking out loud"))
    assert _stamps(lambda: live.tool_start("bash", "pytest tests/ -q"))
    assert _stamps(lambda: live.tool_progress(1.0, "collected 812 items"))
    assert _stamps(lambda: live.tool_done("812 passed"))
    assert _stamps(lambda: live.note("building the code knowledge graph…"))

    # The heartbeat fires on a timer whether or not anything is happening — it
    # is exactly the "looks busy, is dead" case the watchdog must still catch.
    assert not _stamps(lambda: live.flush(force=True))

    # And it records WHERE the stage was, for the abort comment.
    live.tool_start("bash", "sleep 420; tail -8 /tmp/step16.log")
    assert "sleep 420" in pulse.what


def test_stall_window_is_floored_above_the_tool_cap(monkeypatch):
    """One tool call may legitimately run in silence for the whole tool cap, so
    a stall window at or below it would abort healthy stages."""
    cfg = {}
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: cfg)

    cfg.clear()
    cfg.update({"tool_timeout": 600, "stall_seconds": 60})
    stall, _ = tp._stage_deadlines("reviewer")
    assert stall == 600 + tp._STALL_TOOL_MARGIN_S

    # A stall window above the floor is honoured as given.
    cfg.update({"tool_timeout": 60, "stall_seconds": 900})
    stall, ceiling = tp._stage_deadlines("reviewer")
    assert stall == 900
    assert ceiling == tp._STAGE_MAX_SECONDS["reviewer"]

    # Blank/garbage falls back to the defaults, never to "no bound".
    cfg.clear()
    stall, ceiling = tp._stage_deadlines("reviewer")
    assert stall >= tp._STAGE_STALL_SECONDS
    assert ceiling == tp._STAGE_MAX_SECONDS["reviewer"]


def test_a_normal_stage_is_not_cut_short(all_stages, monkeypatch):
    """The backstop must be invisible to a stage that simply takes a while."""
    tid = _make_ticket()
    monkeypatch.setattr(tp, "_STAGE_MAX_SECONDS", {"reviewer": 5.0})

    async def slow_but_fine(stage, ticket_id, owner, feedback=None):
        await asyncio.sleep(0.05)
        return "All good.\nVERDICT: PASS", None, False

    monkeypatch.setattr(tp, "_run_stage", slow_but_fine)
    asyncio.run(tp._drive(tid, None))

    joined = "\n".join(_bodies(tid))
    assert "was aborted" not in joined
    assert "Review passed" in joined


# ---------------------------------------------------------------------------
# Live progress — the stage is no longer a black box
# ---------------------------------------------------------------------------


def test_agent_activity_is_streamed_into_the_ticket(monkeypatch):
    """Round, tool, command, output tail and the agent's text land in
    pipeline_state while the stage runs — not only when it ends."""
    tid = _make_ticket()
    live = tp._LiveProgress(tid, None, "reviewer", "Reviewer", 25, model="claude-opus-5")

    async def fake_stream(**kwargs):
        yield 'data: {"type": "agent_step", "round": 12}\n\n'
        yield 'data: {"delta": "Let me run the suite."}\n\n'
        yield ('data: {"type": "tool_start", "tool": "bash", '
               '"full_command": "python -m pytest tests/ -q"}\n\n')
        yield 'data: {"type": "tool_progress", "elapsed_s": 4.2, "tail": "collected 812 items"}\n\n'

    monkeypatch.setattr(al, "stream_agent_loop", fake_stream)
    asyncio.run(tp._run_agent(
        system="s", user="u", chat_url="http://x", model="m", headers={},
        owner=None, workspace=None, relevant=set(), disabled=set(), max_rounds=25,
        live=live,
    ))

    snap = tp._get_state(tid, None)["live"]
    assert snap["round"] == 12
    assert snap["max_rounds"] == 25
    assert snap["stage"] == "reviewer"
    assert snap["tool"] == "bash"
    assert "pytest" in snap["command"]
    assert "collected 812 items" in snap["tail"]
    assert "Let me run the suite." in snap["text"]
    assert snap["tool_calls"] == 1


def test_thinking_is_shown_live_but_never_kept(monkeypatch):
    """The formulator's text becomes the spec verbatim and the reviewer's must
    end in a VERDICT line — reasoning must not leak into either. It is still
    worth showing while the stage runs, which is the whole point of `live`."""
    tid = _make_ticket()
    live = tp._LiveProgress(tid, None, "reviewer", "Reviewer", 25)

    async def fake_stream(**kwargs):
        yield 'data: {"delta": "Checking the Dockerfile first…", "thinking": true}\n\n'
        yield 'data: {"delta": "VERDICT: PASS"}\n\n'

    monkeypatch.setattr(al, "stream_agent_loop", fake_stream)
    text, _usage, _exhausted = asyncio.run(tp._run_agent(
        system="s", user="u", chat_url="http://x", model="m", headers={},
        owner=None, workspace=None, relevant=set(), disabled=set(), max_rounds=25,
        live=live,
    ))

    assert text == "VERDICT: PASS"
    assert "Checking the Dockerfile" not in text
    snap = tp._get_state(tid, None)["live"]
    assert "Checking the Dockerfile" in snap["thinking"]


def test_a_silent_stage_still_reports_that_time_is_passing(monkeypatch):
    """The heartbeat is the point: a stage producing NO events is exactly the
    one worth reporting. Without it the display freezes on the last update, so
    "stuck on round 12" reads as "finished at round 12"."""
    tid = _make_ticket()
    monkeypatch.setattr(tp, "LIVE_FLUSH_INTERVAL_S", 0.05)
    live = tp._LiveProgress(tid, None, "reviewer", "Reviewer", 25)

    async def _run():
        live.start()
        live.tool_start("bash", "python -m pytest tests/")
        first = tp._get_state(tid, None)["live"]["tool_elapsed_s"]
        await asyncio.sleep(0.3)           # nothing at all happens in here
        later = tp._get_state(tid, None)["live"]
        live.stop()
        return first, later

    first, later = asyncio.run(_run())
    assert later["tool_elapsed_s"] > first, "the elapsed clock must keep moving with no events"
    assert later["tool"] == "bash"


def test_live_block_is_cleared_when_the_stage_ends(monkeypatch):
    """A finished ticket showing a frozen "running bash…" panel is worse than
    showing nothing."""
    tid = _make_ticket()
    live = tp._LiveProgress(tid, None, "coder", "Coder", 25)
    live.flush(force=True)
    assert tp._get_state(tid, None)["live"]["stage"] == "coder"

    tp._clear_live(tid, None)
    assert tp._get_state(tid, None)["live"] is None
    # The rest of the state survives — `live` is one key, not the whole block.
    assert tp._get_state(tid, None)["enrolled"] is True


def test_live_writes_never_break_the_stage_reporting_them(monkeypatch):
    """A progress display must not be able to take down the work it displays."""
    live = tp._LiveProgress("does-not-exist", None, "coder", "Coder", 25)

    def boom(*a, **k):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(tp, "_update_state", boom)
    live.flush(force=True)          # must not raise
    live.tool_start("bash", "ls")
    live.text("hello")
