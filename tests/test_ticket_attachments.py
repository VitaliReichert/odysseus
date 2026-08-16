"""Ticket image attachments — upload/validate/retrieve/delete.

Mirrors the TestClient + isolated sqlite engine pattern used by
tests/test_gallery_filename_confinement.py: a real (temp-file) SQLite DB is
created with Base.metadata.create_all, routes.ticket_routes.SessionLocal is
monkeypatched to point at it, and the router is mounted on a bare FastAPI app.

Covers the ticket-attachments acceptance criteria: successful upload,
rejection of a disallowed file type, rejection of an oversized file, 404 for
an unknown ticket, retrieval of an uploaded attachment (bytes + content-type),
and deletion (row + file removed, 404 afterwards).
"""

import io
import os
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from core.database import Base, Ticket


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _ticket_routes_module():
    import routes.ticket_routes as ticket_routes
    return ticket_routes


@pytest.fixture
def client(tmp_path, monkeypatch):
    # Auth off for these tests: require_user() then resolves to "" -> owner
    # None, same single-user mode the rest of the ticket route tests exercise.
    monkeypatch.setenv("AUTH_ENABLED", "false")
    ticket_routes = _ticket_routes_module()

    engine = create_engine(
        f"sqlite:///{tmp_path / 'tickets.db'}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    db = SessionLocal()
    ticket_id = str(uuid.uuid4())
    try:
        db.add(Ticket(id=ticket_id, owner=None, title="UI bug", status="New"))
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(ticket_routes, "SessionLocal", SessionLocal)

    storage_dir = tmp_path / "ticket_attachments"
    import src.ticket_attachment_storage as storage
    # ticket_routes calls save/load/delete_attachment_file() directly, and
    # those functions read the module-global TICKET_ATTACHMENTS_DIR on every
    # call, so patching it here on the storage module redirects all of them
    # into a throwaway per-test directory.
    monkeypatch.setattr(storage, "TICKET_ATTACHMENTS_DIR", str(storage_dir))

    app = FastAPI()
    app.include_router(ticket_routes.setup_ticket_routes())
    test_client = TestClient(app)
    test_client.ticket_id = ticket_id
    test_client.storage_dir = storage_dir
    return test_client


def test_upload_png_succeeds_and_appears_in_attachment_list(client):
    resp = client.post(
        f"/api/tickets/{client.ticket_id}/attachments",
        files={"file": ("bug.png", PNG_BYTES, "image/png")},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["file_name"] == "bug.png"
    assert data["mime_type"] == "image/png"
    assert data["size_bytes"] == len(PNG_BYTES)
    assert "url" in data and data["id"] in data["url"]

    detail = client.get(f"/api/tickets/{client.ticket_id}").json()
    assert len(detail["attachments"]) == 1
    assert detail["attachments"][0]["id"] == data["id"]


def test_upload_pdf_succeeds_and_appears_in_attachment_list(client):
    pdf_bytes = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< >>\nendobj\n%%EOF"
    resp = client.post(
        f"/api/tickets/{client.ticket_id}/attachments",
        files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["file_name"] == "report.pdf"
    assert data["mime_type"] == "application/pdf"
    assert data["size_bytes"] == len(pdf_bytes)
    assert "url" in data and data["id"] in data["url"]

    detail = client.get(f"/api/tickets/{client.ticket_id}").json()
    assert len(detail["attachments"]) == 1
    assert detail["attachments"][0]["id"] == data["id"]


def test_upload_rejects_disallowed_file_type(client):
    resp = client.post(
        f"/api/tickets/{client.ticket_id}/attachments",
        files={"file": ("notes.txt", b"hello world", "text/plain")},
    )
    assert resp.status_code == 400
    body = resp.json()
    detail = body.get("detail") or body.get("error") or ""
    assert "png" in detail.lower() and "jpeg" in detail.lower()

    detail_resp = client.get(f"/api/tickets/{client.ticket_id}").json()
    assert detail_resp["attachments"] == []


def test_upload_rejects_oversized_file(client):
    big = b"\xff" * (5 * 1024 * 1024 + 1)
    resp = client.post(
        f"/api/tickets/{client.ticket_id}/attachments",
        files={"file": ("big.png", big, "image/png")},
    )
    assert resp.status_code == 400
    body = resp.json()
    detail = body.get("detail") or body.get("error") or ""
    assert "5 mb" in detail.lower() or "5mb" in detail.lower()

    detail_resp = client.get(f"/api/tickets/{client.ticket_id}").json()
    assert detail_resp["attachments"] == []


def test_upload_exactly_at_5mb_limit_succeeds(client):
    exactly_5mb = b"\xaa" * (5 * 1024 * 1024)
    resp = client.post(
        f"/api/tickets/{client.ticket_id}/attachments",
        files={"file": ("edge.png", exactly_5mb, "image/png")},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["size_bytes"] == 5 * 1024 * 1024


def test_upload_to_nonexistent_ticket_returns_404(client):
    resp = client.post(
        "/api/tickets/does-not-exist/attachments",
        files={"file": ("bug.png", PNG_BYTES, "image/png")},
    )
    assert resp.status_code == 404


def test_retrieve_uploaded_attachment_returns_bytes_and_mime(client):
    upload = client.post(
        f"/api/tickets/{client.ticket_id}/attachments",
        files={"file": ("bug.png", PNG_BYTES, "image/png")},
    ).json()

    resp = client.get(upload["url"])
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/png")
    assert resp.content == PNG_BYTES


def test_retrieve_unknown_attachment_returns_404(client):
    resp = client.get(f"/api/tickets/{client.ticket_id}/attachments/does-not-exist/file")
    assert resp.status_code == 404


def test_delete_attachment_removes_record_and_file(client):
    upload = client.post(
        f"/api/tickets/{client.ticket_id}/attachments",
        files={"file": ("bug.png", PNG_BYTES, "image/png")},
    ).json()

    stored_files = list(client.storage_dir.glob("*"))
    assert len(stored_files) == 1

    resp = client.delete(f"/api/tickets/{client.ticket_id}/attachments/{upload['id']}")
    assert resp.status_code == 200
    assert resp.json().get("ok") is True

    assert list(client.storage_dir.glob("*")) == []

    detail = client.get(f"/api/tickets/{client.ticket_id}").json()
    assert detail["attachments"] == []

    resp2 = client.get(upload["url"])
    assert resp2.status_code == 404


def test_delete_unknown_attachment_returns_404(client):
    resp = client.delete(f"/api/tickets/{client.ticket_id}/attachments/does-not-exist")
    assert resp.status_code == 404
