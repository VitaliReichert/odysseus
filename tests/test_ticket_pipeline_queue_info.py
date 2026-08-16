"""Queue state for the ticket UI: ``get_queue_info`` -> the "In Queue: 2/5" badge.

The queue itself already worked, but nothing told the user that a ticket was
waiting or where in the line it stood. ``get_queue_info(ticket_id)`` is what the
ticket API serialises into every ticket ({queued, queue_position, queue_length}),
so the board card and the detail dialog can render the badge.

What matters here: the positions are 1-based in PROCESSING order (the ticket
dispatched next is 1), the running ticket does not count as waiting, and an id
nobody knows must come back as "not queued" instead of raising — the serialiser
calls this for every ticket on the board.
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
    """Blocks the AI on the ticket it was called with until the test frees it."""

    def __init__(self):
        self.started = []
        self._done = {}

    async def __call__(self, ticket_id, owner):
        self.started.append(ticket_id)
        ev = self._done.setdefault(ticket_id, asyncio.Event())
        await ev.wait()

    def finish(self, ticket_id):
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


async def test_queue_info_reports_position_and_length_for_waiting_tickets(runner):
    a, b, c = _make_ticket("A"), _make_ticket("B"), _make_ticket("C")

    # A occupies the single AI slot; B and C wait behind it.
    for tid in (a, b, c):
        await tp.enqueue_ticket_for_ai(tid, None)
    await _settle()
    assert tp.ai_queue_snapshot() == (a, [b, c])

    first = tp.get_queue_info(b)
    assert first == {"queued": True, "queue_position": 1, "queue_length": 2}

    second = tp.get_queue_info(c)
    assert second == {"queued": True, "queue_position": 2, "queue_length": 2}

    # The ticket the AI is working on right now is not "waiting"…
    running = tp.get_queue_info(a)
    assert running["queued"] is False
    assert running["queue_position"] is None
    assert running["queue_length"] == 2

    # …and neither is a ticket the pipeline has never seen (must not raise).
    unrelated = tp.get_queue_info(str(uuid.uuid4()))
    assert unrelated["queued"] is False
    assert unrelated["queue_position"] is None
    assert unrelated["queue_length"] == 2


async def test_queue_info_follows_the_queue_as_it_advances(runner):
    a, b, c = _make_ticket("A"), _make_ticket("B"), _make_ticket("C")

    for tid in (a, b, c):
        await tp.enqueue_ticket_for_ai(tid, None)
    await _settle()

    # A finishes -> B starts, C moves up to position 1.
    runner.finish(a)
    await _settle()
    assert tp.get_queue_info(b) == {"queued": False, "queue_position": None, "queue_length": 1}
    assert tp.get_queue_info(c) == {"queued": True, "queue_position": 1, "queue_length": 1}

    # Last one starts -> nothing is queued any more, the badge disappears.
    runner.finish(b)
    await _settle()
    assert tp.get_queue_info(c) == {"queued": False, "queue_position": None, "queue_length": 0}

    runner.finish(c)
    await _settle()


def test_queue_info_never_raises_on_an_empty_queue():
    assert tp.get_queue_info(None) == {"queued": False, "queue_position": None, "queue_length": 0}
    assert tp.get_queue_info("nope") == {"queued": False, "queue_position": None, "queue_length": 0}
