"""Board archive — archive/unarchive tickets without ever deleting data.

Same TestClient + isolated sqlite engine pattern as
tests/test_ticket_attachments.py: a temp-file SQLite DB created with
Base.metadata.create_all, routes.ticket_routes.SessionLocal monkeypatched to
point at it, and the router mounted on a bare FastAPI app.

Covers the archive acceptance criteria: archiving hides a ticket from the
board list and shows it under ?archived=true, "archive all Done" leaves the
other columns untouched, unarchiving restores the ticket into its original
column, archived tickets stay fully readable (comments + history), and
assign-ai refuses an archived ticket with HTTP 400.
"""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from core.database import Base


def _ticket_routes_module():
    import routes.ticket_routes as ticket_routes
    return ticket_routes


@pytest.fixture
def client(tmp_path, monkeypatch):
    # Auth off: require_user() resolves to "" -> owner None (single-user mode).
    monkeypatch.setenv("AUTH_ENABLED", "false")
    ticket_routes = _ticket_routes_module()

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
    return TestClient(app)


def _create(client, title, status="New", group=None):
    body = {"title": title, "status": status}
    if group is not None:
        body["group"] = group
    resp = client.post("/api/tickets", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _titles(payload):
    return sorted(t["title"] for t in payload["tickets"])


def test_archive_hides_ticket_from_board_and_lists_it_in_the_archive(client):
    keep = _create(client, "Stays on the board")
    gone = _create(client, "Goes to the archive")

    resp = client.post(f"/api/tickets/{gone['id']}/archive")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["archived"] is True
    assert data["status"] == "New"          # status is preserved

    board = client.get("/api/tickets").json()
    assert _titles(board) == [keep["title"]]
    assert board["archived_count"] == 1
    assert board["tickets"][0]["archived"] is False

    archive = client.get("/api/tickets?archived=true").json()
    assert _titles(archive) == [gone["title"]]
    assert archive["archived_count"] == 1
    assert archive["tickets"][0]["archived"] is True


def test_archive_done_archives_every_done_ticket_only(client):
    done1 = _create(client, "Done one", status="Done")
    done2 = _create(client, "Done two", status="Done")
    working = _create(client, "Still working", status="Working")
    new = _create(client, "Brand new", status="New")

    resp = client.post("/api/tickets/archive-done", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "archived": 2}

    board = client.get("/api/tickets").json()
    assert _titles(board) == sorted([working["title"], new["title"]])
    assert board["archived_count"] == 2

    archive = client.get("/api/tickets?archived=true").json()
    assert _titles(archive) == sorted([done1["title"], done2["title"]])

    # Nothing was deleted and the stored column survived archiving.
    assert all(t["status"] == "Done" for t in archive["tickets"])

    # Re-running it archives nothing more.
    again = client.post("/api/tickets/archive-done", json={})
    assert again.json() == {"ok": True, "archived": 0}


def test_archive_done_respects_the_group_filter(client):
    a = _create(client, "Alpha done", status="Done", group="Alpha")
    b = _create(client, "Beta done", status="Done", group="Beta")

    resp = client.post("/api/tickets/archive-done", json={"group": "alpha"})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "archived": 1}

    archive = client.get("/api/tickets?archived=true").json()
    assert _titles(archive) == [a["title"]]

    board = client.get("/api/tickets").json()
    assert _titles(board) == [b["title"]]


def test_unarchive_puts_the_ticket_back_into_its_original_column(client):
    first = _create(client, "First reviewable", status="Reviewable")
    ticket = _create(client, "Restored later", status="Reviewable")

    client.post(f"/api/tickets/{ticket['id']}/archive")
    assert _titles(client.get("/api/tickets").json()) == [first["title"]]

    resp = client.post(f"/api/tickets/{ticket['id']}/unarchive")
    assert resp.status_code == 200, resp.text
    restored = resp.json()
    assert restored["archived"] is False
    assert restored["status"] == "Reviewable"
    assert restored["position"] == 1          # appended at the end of its column

    board = client.get("/api/tickets").json()
    assert _titles(board) == sorted([first["title"], ticket["title"]])
    assert board["archived_count"] == 0

    history = client.get(f"/api/tickets/{ticket['id']}").json()["history"]
    types = [e["event_type"] for e in history]
    assert "archived" in types
    assert "unarchived" in types


def test_archived_ticket_stays_readable_with_comments_and_history(client):
    ticket = _create(client, "Has a comment", status="Done")
    comment = client.post(
        f"/api/tickets/{ticket['id']}/comments", json={"body": "looks good"}
    )
    assert comment.status_code == 200, comment.text

    client.post(f"/api/tickets/{ticket['id']}/archive")

    detail = client.get(f"/api/tickets/{ticket['id']}")
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["archived"] is True
    assert data["status"] == "Done"
    assert [c["body"] for c in data["comments"]] == ["looks good"]
    assert any(e["event_type"] == "archived" for e in data["history"])


def test_assign_ai_on_an_archived_ticket_returns_400(client):
    ticket = _create(client, "Archived, not for the AI", status="New")
    client.post(f"/api/tickets/{ticket['id']}/archive")

    resp = client.post(f"/api/tickets/{ticket['id']}/assign-ai")
    assert resp.status_code == 400, resp.text
    assert "archive" in resp.json()["detail"].lower()


def test_archive_of_unknown_ticket_is_404(client):
    resp = client.post(f"/api/tickets/{uuid.uuid4()}/archive")
    assert resp.status_code == 404
