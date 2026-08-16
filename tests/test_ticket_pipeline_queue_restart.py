"""The "Assign to AI" queue survives a process restart.

The queue used to be in memory only, and that lost tickets for real: a restart
dropped everyone who was waiting without a comment, a badge or a log line, and
the ticket the AI had just been handed kept its ``running`` state plus its live
progress block — so its card sat in "Working" looking busy while nothing at all
was happening. Two tickets stayed like that for eight hours.

Now every waiting ticket carries an ``ai_queued_at`` marker in its
pipeline_state, ``restore_ai_queue()`` rebuilds the FIFO from those markers at
startup and picks the interrupted run back up at its stage, and
``shutdown_ai_queue()`` stops the dying process from dispatching one last
ticket into itself (which is exactly how that ticket ended up in "Working").
"""

import asyncio
import json
import uuid

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from core.database import Ticket, TicketComment
import src.ticket_pipeline as tp


def SessionLocal():
    """Always the CURRENT session factory — like the pipeline's own lookups.

    Some other test modules swap ``core.database.SessionLocal`` for their own
    in-memory engine and leave it swapped. Binding the name at import time would
    write these tickets into a database the pipeline no longer reads.
    """
    return cdb.SessionLocal()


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


@pytest.fixture(autouse=True)
def _empty_queue():
    """The queue is module state — never let one test leak into the next."""
    tp._ai_queue.clear()
    tp._ai_current = None
    tp._ai_shutting_down = False
    yield
    tp._ai_queue.clear()
    tp._ai_current = None
    tp._ai_shutting_down = False


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    """Agents count as configured — restore only dispatches when they are."""
    monkeypatch.setattr(tp, "missing_config", lambda: [])


def _make_ticket(title="Do the thing", status="New", state=None):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title=title, status=status, position=0,
                      pipeline_state=json.dumps(state) if state else None))
        db.commit()
    finally:
        db.close()
    return tid


def _state(ticket_id):
    return tp._get_state(ticket_id, None)


def _comments(ticket_id):
    db = SessionLocal()
    try:
        return [c.body for c in db.query(TicketComment)
                .filter(TicketComment.ticket_id == ticket_id).all()]
    finally:
        db.close()


class FakeRunner:
    """Stands in for the real pipeline run (``_drive``): records + blocks."""

    def __init__(self):
        self.started = []
        self._done = {}

    async def __call__(self, ticket_id, owner):
        self.started.append(ticket_id)
        await self._done.setdefault(ticket_id, asyncio.Event()).wait()

    def finish(self, ticket_id):
        self._done.setdefault(ticket_id, asyncio.Event()).set()


@pytest.fixture
def runner(monkeypatch):
    r = FakeRunner()
    monkeypatch.setattr(tp, "_drive", r)
    return r


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


def _simulate_restart():
    """Everything in memory is gone; only the DB survives."""
    tp._ai_queue.clear()
    tp._ai_current = None
    tp._active.clear()
    tp._pipeline_tasks.clear()
    tp._ai_shutting_down = False


# ---------------------------------------------------------------------------
# Waiting tickets survive a restart
# ---------------------------------------------------------------------------

async def test_waiting_tickets_are_restored_in_order(runner):
    a, b, c = _make_ticket("A"), _make_ticket("B"), _make_ticket("C")

    for tid in (a, b, c):
        await tp.enqueue_ticket_for_ai(tid, None)
    await _settle()
    assert tp.ai_queue_snapshot() == (a, [b, c])
    # The two that really wait carry the marker; the running one does not.
    assert _state(b).get("ai_queued_at") and _state(c).get("ai_queued_at")
    assert not _state(a).get("ai_queued_at")

    _simulate_restart()
    assert tp.ai_queue_snapshot() == (None, [])      # nothing left in memory

    await tp.restore_ai_queue()
    await _settle()

    # A was mid-run, so it goes first again; B and C keep their FIFO order.
    assert tp.ai_queue_snapshot() == (a, [b, c])
    assert runner.started == [a, a]                  # the resumed run of A


async def test_restored_queue_keeps_moving_on_its_own(runner):
    a, b = _make_ticket("A"), _make_ticket("B")
    await tp.enqueue_ticket_for_ai(a, None)
    await tp.enqueue_ticket_for_ai(b, None)
    await _settle()

    _simulate_restart()
    await tp.restore_ai_queue()
    await _settle()
    assert tp.ai_queue_snapshot() == (a, [b])

    runner.finish(a)
    await _settle()
    assert tp.ai_queue_snapshot() == (b, [])
    assert b in runner.started


# ---------------------------------------------------------------------------
# The interrupted run
# ---------------------------------------------------------------------------

async def test_interrupted_run_resumes_at_its_stage_and_stops_looking_busy(runner):
    tid = _make_ticket("Half-coded", status="Working", state={
        "enrolled": True, "stage": "coder", "status": "running",
        "live": {"stage": "coder", "round": 7}, "coder_retries": 1,
    })

    await tp.restore_ai_queue()
    await _settle()

    assert runner.started == [tid]
    state = _state(tid)
    assert state["stage"] == "coder"          # not restarted at the formulator
    assert state["coder_retries"] == 1        # retry budget survives
    assert state["live"] is None              # the card stops looking busy
    assert state["restart_resumes"] == 1
    assert not state.get("ai_resume")         # consumed by the dispatch
    assert any("restarted" in c for c in _comments(tid))


async def test_interrupted_run_is_parked_after_too_many_restarts(runner):
    tid = _make_ticket("Kills the server", status="Working", state={
        "enrolled": True, "stage": "coder", "status": "running",
        "live": {"round": 3}, "restart_resumes": tp.MAX_RESTART_RESUMES,
    })

    summary = await tp.restore_ai_queue()
    await _settle()

    assert runner.started == []                       # no crash loop
    assert summary["abandoned"] == 1
    state = _state(tid)
    assert state["status"] == "error"
    assert state["live"] is None
    assert tp.ai_queue_snapshot() == (None, [])
    assert any("parked" in c for c in _comments(tid))


async def test_restore_never_runs_over_a_live_board(runner):
    a = _make_ticket("A")
    await tp.enqueue_ticket_for_ai(a, None)
    await _settle()
    assert runner.started == [a]

    assert await tp.restore_ai_queue() == {"restored": 0, "resumed": 0, "abandoned": 0}
    assert runner.started == [a]


# ---------------------------------------------------------------------------
# Shutdown must not hand a ticket to a dying process
# ---------------------------------------------------------------------------

async def test_shutdown_does_not_dispatch_the_next_ticket(runner):
    a, b = _make_ticket("A"), _make_ticket("B")
    await tp.enqueue_ticket_for_ai(a, None)
    await tp.enqueue_ticket_for_ai(b, None)
    await _settle()

    # This is the real sequence: shutdown closes the queue, then uvicorn
    # cancels the running pipeline — whose finally used to start B.
    tp.shutdown_ai_queue()
    await tp.stop(a, None)
    await _settle()

    assert runner.started == [a]
    assert b in tp.ai_queue_snapshot()[1]
    assert _state(b).get("ai_queued_at")     # still marked -> restored next boot


# ---------------------------------------------------------------------------
# Leaving the queue
# ---------------------------------------------------------------------------

async def test_stop_takes_a_waiting_ticket_out_of_the_queue(runner):
    a, b = _make_ticket("A"), _make_ticket("B")
    await tp.enqueue_ticket_for_ai(a, None)
    await tp.enqueue_ticket_for_ai(b, None)
    await _settle()

    assert await tp.stop(b, None) is True
    assert tp.ai_queue_snapshot() == (a, [])
    assert _state(b)["status"] == "stopped"
    assert not _state(b).get("ai_queued_at")

    # And it stays gone — the finished run of A must not resurrect it.
    runner.finish(a)
    await _settle()
    assert b not in runner.started


async def test_deleted_ticket_is_dropped_from_the_queue(runner):
    a, b, c = _make_ticket("A"), _make_ticket("B"), _make_ticket("C")
    for tid in (a, b, c):
        await tp.enqueue_ticket_for_ai(tid, None)
    await _settle()

    tp.forget_ticket(b)
    assert tp.ai_queue_snapshot() == (a, [c])

    runner.finish(a)
    await _settle()
    assert runner.started == [a, c]


async def test_queue_skips_a_ticket_that_no_longer_exists(runner):
    a, b, c = _make_ticket("A"), _make_ticket("B"), _make_ticket("C")
    for tid in (a, b, c):
        await tp.enqueue_ticket_for_ai(tid, None)
    await _settle()

    # Deleted behind the queue's back (e.g. by a tool, not the route).
    db = SessionLocal()
    try:
        db.query(Ticket).filter(Ticket.id == b).delete()
        db.commit()
    finally:
        db.close()

    runner.finish(a)
    await _settle()
    assert runner.started == [a, c]          # B skipped, C not stalled behind it
