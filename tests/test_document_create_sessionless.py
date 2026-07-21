"""create_document without a chat session (ticket pipeline / background agents).

The chat flow creates documents bound to a session and inherits the session's
owner. Pipeline stage agents run session-less; they must still be able to
create LIBRARY documents: unlinked (session_id NULL, like a doc whose chat
session was deleted), owned by the ctx owner — and without repointing the
process-global active-document pointer of whatever the user has open.
"""

import asyncio

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from src.database import SessionLocal, Document, DocumentVersion
from src.agent_tools.document_tools import (
    CreateDocumentTool,
    get_active_document,
    set_active_document,
)


@pytest.fixture(autouse=True)
def _clean_documents():
    cdb.Base.metadata.create_all(cdb.engine)
    db = SessionLocal()
    try:
        db.query(DocumentVersion).delete()
        db.query(Document).delete()
        db.commit()
    finally:
        db.close()
    set_active_document(None)
    yield
    set_active_document(None)


def _create(content, owner):
    return asyncio.run(CreateDocumentTool().execute(content, {"session_id": None, "owner": owner}))


def test_sessionless_create_lands_in_owner_library():
    res = _create("Wie funktioniert X\nmarkdown\n# Erklärung\nSo funktioniert es.", "alice")
    assert res.get("doc_id"), res
    db = SessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == res["doc_id"]).first()
        assert doc is not None
        assert doc.owner == "alice"          # owner-scoped → visible in alice's library
        assert doc.session_id is None        # unlinked, not tied to any chat
        assert doc.title == "Wie funktioniert X"
        assert doc.is_active is True
        assert "So funktioniert es." in doc.current_content
    finally:
        db.close()


def test_sessionless_create_without_owner_single_user_mode():
    res = _create("Notes\ntext\nhello", None)
    assert res.get("doc_id"), res
    db = SessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == res["doc_id"]).first()
        assert doc.owner is None and doc.session_id is None
    finally:
        db.close()


def test_sessionless_create_does_not_steal_active_document():
    set_active_document("someone-elses-open-doc")
    _create("Background doc\ntext\nbody", "alice")
    assert get_active_document() == "someone-elses-open-doc"


def test_session_bound_create_still_guards_foreign_sessions():
    # Unchanged chat-path behavior: a session id that doesn't exist (or belongs
    # to someone else) is rejected when an owner is asserted.
    res = asyncio.run(CreateDocumentTool().execute(
        "T\ntext\nbody", {"session_id": "no-such-session", "owner": "alice"}))
    assert "error" in res
