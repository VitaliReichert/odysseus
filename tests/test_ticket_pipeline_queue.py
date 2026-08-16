"""One AI run at a time: "Assign to AI" queues instead of starting a second run.

Assigning a ticket to the AI while an agent is already working on another one
used to spawn a second pipeline right away — two coders editing the same
workspace at the same time. Now the assignment goes through
``enqueue_ticket_for_ai``: idle AI -> start immediately (unchanged behaviour),
busy AI -> wait in a FIFO queue, and ``_run_pipeline``'s finally releases the
single slot and dispatches the next ticket.

The interesting part is the release: it has to happen for a run that ENDS BADLY
too (error, stop/cancel), otherwise the queue deadlocks and every further
assignment waits forever. So the second test fails A's run on purpose and
insists that B still starts.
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


@pytest.fixture(autouse=True)
def _empty_queue():
    """The queue is module state — never let one test leak into the next."""
    tp._ai_queue.clear()
    tp._ai_current = None
    yield
    tp._ai_queue.clear()
    tp._ai_current = None


def _make_ticket(title="Do the thing"):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title=title, status="New", position=0))
        db.commit()
    finally:
        db.close()
    return tid


class FakeRunner:
    """Stands in for the real pipeline run (``_drive``).

    Records every ticket it was invoked for and blocks until that ticket's run
    is explicitly finished, so a test can hold the AI "busy" for as long as it
    likes and then let it complete or fail.
    """

    def __init__(self):
        self.started = []
        self._done = {}
        self.fail = set()

    async def __call__(self, ticket_id, owner):
        self.started.append(ticket_id)
        ev = self._done.setdefault(ticket_id, asyncio.Event())
        await ev.wait()
        if ticket_id in self.fail:
            raise RuntimeError("stage blew up")

    def finish(self, ticket_id, fail=False):
        if fail:
            self.fail.add(ticket_id)
        self._done.setdefault(ticket_id, asyncio.Event()).set()


@pytest.fixture
def runner(monkeypatch):
    r = FakeRunner()
    monkeypatch.setattr(tp, "_drive", r)
    return r


async def _settle():
    """Let the spawned pipeline tasks reach their next await point."""
    for _ in range(20):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# Two assignments -> one run, then the other
# ---------------------------------------------------------------------------

async def test_second_assignment_waits_and_starts_after_the_first_finishes(runner):
    a, b = _make_ticket("A"), _make_ticket("B")

    await tp.enqueue_ticket_for_ai(a, None)
    await _settle()
    # A runs, B only queues — no second AI run.
    assert runner.started == [a]

    await tp.enqueue_ticket_for_ai(b, None)
    await _settle()
    assert runner.started == [a]
    assert tp.ai_queue_snapshot() == (a, [b])

    # A's whole pipeline run finishes -> B starts on its own, no user action.
    runner.finish(a)
    await _settle()
    assert runner.started == [a, b]
    assert tp.ai_queue_snapshot() == (b, [])

    runner.finish(b)
    await _settle()
    assert tp.ai_queue_snapshot() == (None, [])


# ---------------------------------------------------------------------------
# A failed run must not wedge the queue
# ---------------------------------------------------------------------------

async def test_queue_continues_after_a_failed_run(runner):
    a, b = _make_ticket("A"), _make_ticket("B")

    await tp.enqueue_ticket_for_ai(a, None)
    await tp.enqueue_ticket_for_ai(b, None)
    await _settle()
    assert runner.started == [a]

    # A ends with an exception — the slot is released all the same.
    runner.finish(a, fail=True)
    await _settle()
    assert runner.started == [a, b]
    assert tp.ai_queue_snapshot() == (b, [])


# ---------------------------------------------------------------------------
# FIFO order + idempotent assignment
# ---------------------------------------------------------------------------

async def test_fifo_order_and_no_duplicate_entries(runner):
    a, b, c = _make_ticket("A"), _make_ticket("B"), _make_ticket("C")

    for tid in (a, b, c):
        await tp.enqueue_ticket_for_ai(tid, None)
    await _settle()

    # Assigning the running one and a queued one again changes nothing.
    await tp.enqueue_ticket_for_ai(a, None)
    await tp.enqueue_ticket_for_ai(b, None)
    await _settle()
    assert tp.ai_queue_snapshot() == (a, [b, c])
    assert runner.started == [a]

    runner.finish(a)
    await _settle()
    assert runner.started == [a, b]

    runner.finish(b)
    await _settle()
    assert runner.started == [a, b, c]

    runner.finish(c)
    await _settle()
    assert tp.ai_queue_snapshot() == (None, [])
