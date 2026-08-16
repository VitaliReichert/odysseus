"""Sidebar "board is working" indicator — ``board_activity`` + /api/tickets/ai-activity.

Deep Research shows a pulsing green dot on its sidebar entry while it runs, with
its round ("R1") next to it. The ticket board now shows the same dot, with the
number of tickets waiting in the "Assign to AI" queue in place of the round.

The dot is global (one AI slot for the whole board) and must be visible while the
board window is closed, so the frontend polls a tiny count-only endpoint instead
of the ticket list. These tests pin what that endpoint reports:

- idle board -> running False, queue_length 0,
- a ticket holding the AI slot -> running True,
- waiting tickets -> counted in queue_length, the running one is NOT,
- the route is reachable as a literal path (it is registered before
  "/{ticket_id}", otherwise "ai-activity" would be parsed as a ticket id).
"""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

from core.database import Base
import src.ticket_pipeline as tp


@pytest.fixture(autouse=True)
def _empty_queue():
    """The queue is module state — never let one test leak into the next."""
    tp._ai_queue.clear()
    tp._ai_current = None
    tp._active.clear()
    yield
    tp._ai_queue.clear()
    tp._ai_current = None
    tp._active.clear()


@pytest.fixture
def client(tmp_path, monkeypatch):
    # Auth off: require_user() resolves to "" -> owner None, the same
    # single-user mode the other ticket route tests exercise.
    monkeypatch.setenv("AUTH_ENABLED", "false")
    import routes.ticket_routes as ticket_routes

    engine = create_engine(
        f"sqlite:///{tmp_path / 'tickets.db'}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(ticket_routes, "SessionLocal", SessionLocal)

    app = FastAPI()
    app.include_router(ticket_routes.setup_ticket_routes())
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# board_activity()
# ---------------------------------------------------------------------------

def test_board_activity_idle():
    assert tp.board_activity() == {"running": False, "active": 0, "queue_length": 0}


def test_board_activity_running_when_slot_taken():
    tp._ai_current = str(uuid.uuid4())
    info = tp.board_activity()
    assert info["running"] is True
    assert info["queue_length"] == 0


def test_board_activity_running_when_a_stage_is_in_flight():
    tp._active.add(str(uuid.uuid4()))
    assert tp.board_activity()["running"] is True


def test_board_activity_counts_only_waiting_tickets():
    running = str(uuid.uuid4())
    tp._ai_current = running
    tp._active.add(running)
    tp._ai_queue.append((str(uuid.uuid4()), None))
    tp._ai_queue.append((str(uuid.uuid4()), None))

    info = tp.board_activity()
    # The ticket the AI works on no longer waits — only the two behind it do.
    assert info == {"running": True, "active": 1, "queue_length": 2}


# ---------------------------------------------------------------------------
# GET /api/tickets/ai-activity
# ---------------------------------------------------------------------------

def test_ai_activity_endpoint_idle(client):
    res = client.get("/api/tickets/ai-activity")
    assert res.status_code == 200
    assert res.json() == {"running": False, "active": 0, "queue_length": 0}


def test_ai_activity_endpoint_reports_queue_length(client):
    tp._ai_current = str(uuid.uuid4())
    tp._ai_queue.append((str(uuid.uuid4()), None))
    tp._ai_queue.append((str(uuid.uuid4()), None))
    tp._ai_queue.append((str(uuid.uuid4()), None))

    body = client.get("/api/tickets/ai-activity").json()
    assert body["running"] is True
    assert body["queue_length"] == 3


def test_ai_activity_is_not_parsed_as_a_ticket_id(client):
    """A literal path must not fall through to GET /{ticket_id} (-> 404)."""
    res = client.get("/api/tickets/ai-activity")
    assert res.status_code == 200
    assert set(res.json()) == {"running", "active", "queue_length"}
