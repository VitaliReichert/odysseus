"""Ticket groups (projects) — grouping, the manage_tickets group actions, and
the per-group workspace scoping of the AI pipeline.

A group bundles tickets that belong to one project and maps to a subfolder of
the coder workspace; the pipeline confines its agents to that subfolder so
several projects can share one workspace. These tests pin:

- folder sanitization (no ../ escapes, no absolute/drive paths),
- the manage_tickets group actions (create/list/set/update/delete),
- group auto-creation on assignment,
- _group_workspace confinement (escape → None, folder auto-created),
- the Tool-RAG German keywords surfacing manage_tickets for grouping requests.
"""

import asyncio
import json

import pytest

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketGroup
from routes.ticket_routes import (
    _ensure_group, _get_group, list_workspace_folders, safe_group_folder, slugify_folder,
)
from src.tools.tickets import do_manage_tickets


@pytest.fixture(autouse=True)
def _clean_tables():
    cdb.Base.metadata.create_all(cdb.engine)
    db = SessionLocal()
    try:
        db.query(Ticket).delete()
        db.query(TicketGroup).delete()
        db.commit()
    finally:
        db.close()
    yield


def _run(args, owner=None):
    return asyncio.run(do_manage_tickets(json.dumps(args), owner=owner))


# ---------------------------------------------------------------------------
# Folder sanitization
# ---------------------------------------------------------------------------

def test_slugify_folder():
    assert slugify_folder("My App!") == "my-app"
    assert slugify_folder("  Kunden / ACME  ") == "kunden-acme"
    assert slugify_folder("") == "project"


@pytest.mark.parametrize("raw,expected", [
    ("", ""),
    ("my-app", "my-app"),
    ("clients/acme", "clients/acme"),
    ("./a/./b/", "a/b"),
    ("a\\b", "a/b"),
    ("/leading/slash", "leading/slash"),
    ("../evil", None),
    ("a/../b", None),
    ("~home", None),
    ("C:/windows", None),
])
def test_safe_group_folder(raw, expected):
    assert safe_group_folder(raw) == expected


# ---------------------------------------------------------------------------
# Workspace folder suggestions (GET /api/tickets/groups/workspace)
# ---------------------------------------------------------------------------

def test_list_workspace_folders(tmp_path):
    (tmp_path / "proj-a").mkdir()
    (tmp_path / "proj-b" / "nested").mkdir(parents=True)
    (tmp_path / "proj-b" / "nested" / "too-deep").mkdir()   # beyond depth=2
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "proj-a" / "file.txt").write_text("not a dir")
    assert list_workspace_folders(str(tmp_path)) == ["proj-a", "proj-b", "proj-b/nested"]


def test_list_workspace_folders_unusable_base():
    assert list_workspace_folders("") == []
    assert list_workspace_folders("/does/not/exist") == []


def test_list_workspace_folders_cap(tmp_path):
    for i in range(30):
        (tmp_path / f"dir-{i:02d}").mkdir()
    assert len(list_workspace_folders(str(tmp_path), limit=10)) == 10


# ---------------------------------------------------------------------------
# manage_tickets group actions
# ---------------------------------------------------------------------------

def test_create_group_and_list_groups():
    res = _run({"action": "create_group", "name": "Odysseus", "description": "main project"})
    assert res["exit_code"] == 0
    db = SessionLocal()
    try:
        g = _get_group(db, None, "odysseus")   # case-insensitive
        assert g is not None
        assert g.folder == "odysseus"          # defaults to a slug of the name
        assert g.color                          # palette color assigned
    finally:
        db.close()

    res = _run({"action": "list_groups"})
    assert res["exit_code"] == 0
    assert "Odysseus" in res["results"]
    assert "folder: odysseus" in res["results"]


def test_create_group_rejects_escaping_folder():
    res = _run({"action": "create_group", "name": "Evil", "folder": "../outside"})
    assert res["exit_code"] == 1
    assert "folder" in res["error"].lower()


def test_create_ticket_with_group_auto_creates_group():
    res = _run({"action": "create", "title": "Build the parser", "group": "Compiler"})
    assert res["exit_code"] == 0
    assert "Compiler" in res["response"]
    db = SessionLocal()
    try:
        t = db.query(Ticket).first()
        assert t.group_name == "Compiler"
        assert _get_group(db, None, "Compiler") is not None
    finally:
        db.close()


def test_set_group_and_ungroup():
    _run({"action": "create", "title": "A ticket"})
    db = SessionLocal()
    tid = db.query(Ticket).first().id
    db.close()

    res = _run({"action": "set_group", "id": tid[:8], "group": "Side Project"})
    assert res["exit_code"] == 0
    db = SessionLocal()
    assert db.query(Ticket).first().group_name == "Side Project"
    db.close()

    # "" ungroups (also reachable via the 'ungroup' alias)
    res = _run({"action": "ungroup", "id": tid[:8]})
    assert res["exit_code"] == 0
    db = SessionLocal()
    assert db.query(Ticket).first().group_name is None
    db.close()


def test_list_filters_by_group():
    _run({"action": "create", "title": "In group", "group": "ProjA"})
    _run({"action": "create", "title": "Outside"})
    res = _run({"action": "list", "group": "proja"})
    assert res["exit_code"] == 0
    assert "In group" in res["results"]
    assert "Outside" not in res["results"]


def test_update_group_rename_cascades_to_tickets():
    _run({"action": "create", "title": "T1", "group": "OldName"})
    res = _run({"action": "update_group", "name": "OldName", "new_name": "NewName"})
    assert res["exit_code"] == 0
    db = SessionLocal()
    try:
        assert db.query(Ticket).first().group_name == "NewName"
        assert _get_group(db, None, "NewName") is not None
        assert _get_group(db, None, "OldName") is None
    finally:
        db.close()


def test_delete_group_keeps_tickets_ungrouped():
    _run({"action": "create", "title": "Survivor", "group": "Doomed"})
    res = _run({"action": "delete_group", "name": "Doomed"})
    assert res["exit_code"] == 0
    db = SessionLocal()
    try:
        t = db.query(Ticket).first()
        assert t is not None and t.group_name is None
        assert db.query(TicketGroup).count() == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Pipeline workspace scoping
# ---------------------------------------------------------------------------

def _make_group(name, folder):
    db = SessionLocal()
    try:
        g = _ensure_group(db, None, name)
        g.folder = folder      # set raw so escape cases bypass the sanitizer
        db.commit()
    finally:
        db.close()


def test_group_workspace_creates_and_confines_subfolder(tmp_path):
    from src.ticket_pipeline import _group_workspace
    base = str(tmp_path)
    _make_group("ProjA", "proj-a")
    ws = _group_workspace(base, None, "ProjA")
    assert ws == str(tmp_path / "proj-a")
    assert (tmp_path / "proj-a").is_dir()      # created on first use


def test_group_workspace_rejects_escape(tmp_path):
    from src.ticket_pipeline import _group_workspace
    (tmp_path / "ws").mkdir()
    # Corrupt/malicious folder value straight in the DB (sanitizer bypassed):
    _make_group("Evil", "../outside")
    assert _group_workspace(str(tmp_path / "ws"), None, "Evil") is None


def test_group_workspace_falls_back_to_base(tmp_path):
    from src.ticket_pipeline import _group_workspace
    base = str(tmp_path)
    _make_group("Whole", "")                    # empty folder = whole workspace
    assert _group_workspace(base, None, "Whole") == base
    # Dangling reference (group row deleted) also means the whole workspace.
    assert _group_workspace(base, None, "NoSuchGroup") == base


# ---------------------------------------------------------------------------
# Tool-RAG keywords (German grouping requests must surface manage_tickets)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("phrase", [
    "gruppiere die tickets nach projekt",
    "füge eine gruppierung für das backend hinzu",
    "zeig mir die ticketgruppe frontend",
])
def test_grouping_phrases_force_include_manage_tickets(phrase):
    from src.tool_index import ToolIndex
    ti = ToolIndex.__new__(ToolIndex)          # skip __init__ (no ChromaDB/fastembed)
    ti.retrieve = lambda query, k=8: []
    assert "manage_tickets" in ti.get_tools_for_query(phrase)
