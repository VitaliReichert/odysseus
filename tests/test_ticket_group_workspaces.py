"""Per-group workspaces and the ticket-title workspace override.

A ticket group can now own an absolute workspace ROOT of its own (not just a
subfolder of the one shared coder workspace), and the pipeline keeps a grouped
ticket inside it. The single documented escape hatch is an explicit
``[workspace: /path]`` in the TICKET TITLE. These tests pin:

- ``safe_group_workspace`` vetting (empty = fall back, bogus = rejected),
- the group's own root replacing the coder workspace, with its folder applied
  underneath it and escapes still refused,
- the title override winning over the group, and a grouped ticket without one
  never leaving its group's workspace,
- create_group/update_group accepting and persisting the workspace via the
  manage_tickets tool.
"""

import asyncio
import json

import pytest

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketGroup
from routes.ticket_routes import _ensure_group, _get_group, safe_group_workspace
from src.ticket_pipeline import _group_workspace, _ticket_workspace, _title_workspace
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


def _make_group(name, *, workspace=None, folder=None):
    db = SessionLocal()
    try:
        g = _ensure_group(db, None, name)
        if workspace is not None:
            g.workspace = workspace     # raw, so escape cases bypass the sanitizer
        if folder is not None:
            g.folder = folder
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# safe_group_workspace
# ---------------------------------------------------------------------------

def test_safe_group_workspace_empty_means_fallback():
    assert safe_group_workspace("") == ""
    assert safe_group_workspace(None) == ""
    assert safe_group_workspace("   ") == ""


def test_safe_group_workspace_accepts_a_real_directory(tmp_path):
    assert safe_group_workspace(str(tmp_path)) == str(tmp_path.resolve())


def test_safe_group_workspace_rejects_nonexistent(tmp_path):
    assert safe_group_workspace(str(tmp_path / "nope")) is None


def test_safe_group_workspace_rejects_sensitive_dir(tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    assert safe_group_workspace(str(ssh)) is None


# ---------------------------------------------------------------------------
# _group_workspace with a group-owned root
# ---------------------------------------------------------------------------

def test_group_root_replaces_the_coder_workspace(tmp_path):
    base = tmp_path / "shared"
    base.mkdir()
    own = tmp_path / "own-checkout"
    own.mkdir()
    _make_group("Alpha", workspace=str(own), folder="")
    assert _group_workspace(str(base), None, "Alpha") == str(own)


def test_group_folder_applies_under_the_group_root(tmp_path):
    base = tmp_path / "shared"
    base.mkdir()
    own = tmp_path / "own-checkout"
    own.mkdir()
    _make_group("Beta", workspace=str(own), folder="svc")
    ws = _group_workspace(str(base), None, "Beta")
    assert ws == str(own / "svc")
    assert (own / "svc").is_dir()          # created on first use


def test_group_folder_cannot_escape_the_group_root(tmp_path):
    base = tmp_path / "shared"
    base.mkdir()
    own = tmp_path / "own-checkout"
    own.mkdir()
    _make_group("Evil", workspace=str(own), folder="../outside")
    assert _group_workspace(str(base), None, "Evil") is None


def test_missing_group_root_falls_back_to_the_default_workspace(tmp_path, caplog):
    """A configured path that does not exist must not dead-end the run: the
    agent still spawns, in the previous default, and the log names the path."""
    base = tmp_path / "shared"
    base.mkdir()
    gone = str(tmp_path / "gone")
    _make_group("Ghost", workspace=gone, folder="")
    with caplog.at_level("ERROR"):
        assert _group_workspace(str(base), None, "Ghost") == str(base)
    assert any(gone in rec.getMessage() for rec in caplog.records)


def test_off_limits_group_root_is_still_rejected(tmp_path):
    """A root that EXISTS but is deliberately unusable (sensitive dir) keeps
    failing hard — falling back there would quietly widen access."""
    base = tmp_path / "shared"
    base.mkdir()
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    _make_group("Sensitive", workspace=str(ssh), folder="")
    assert _group_workspace(str(base), None, "Sensitive") is None


def test_group_without_root_still_uses_the_coder_workspace(tmp_path):
    base = tmp_path / "shared"
    base.mkdir()
    _make_group("Legacy", workspace=None, folder="legacy")
    assert _group_workspace(str(base), None, "Legacy") == str(base / "legacy")


# ---------------------------------------------------------------------------
# The ticket-title override
# ---------------------------------------------------------------------------

def test_title_workspace_parses_bracket_and_paren_forms(tmp_path):
    assert _title_workspace(f"Fix the importer [workspace: {tmp_path}]") == str(tmp_path.resolve())
    assert _title_workspace(f"Fix the importer (workspace={tmp_path})") == str(tmp_path.resolve())
    assert _title_workspace(f"Fix it [WORKSPACE : {tmp_path}]") == str(tmp_path.resolve())


def test_title_without_a_workspace_returns_none():
    assert _title_workspace("Just a normal ticket title") is None
    assert _title_workspace("") is None
    assert _title_workspace(None) is None


def test_title_workspace_must_still_be_vetted(tmp_path):
    assert _title_workspace(f"Do it [workspace: {tmp_path / 'missing'}]") is None


def test_title_override_beats_the_group(tmp_path, monkeypatch):
    import src.ticket_pipeline as tp
    base = tmp_path / "shared"
    base.mkdir()
    own = tmp_path / "group-root"
    own.mkdir()
    other = tmp_path / "other-checkout"
    other.mkdir()
    _make_group("Gamma", workspace=str(own), folder="")
    monkeypatch.setattr(tp, "_coder_workspace", lambda: str(base))

    # No override → the group's workspace.
    assert _ticket_workspace(None, "Gamma", "Plain title") == str(own)
    # Title names one explicitly → that one wins.
    assert _ticket_workspace(None, "Gamma", f"Plain title [workspace: {other}]") == str(other)


def test_ungrouped_ticket_uses_the_coder_workspace(tmp_path, monkeypatch):
    import src.ticket_pipeline as tp
    base = tmp_path / "shared"
    base.mkdir()
    monkeypatch.setattr(tp, "_coder_workspace", lambda: str(base))
    assert _ticket_workspace(None, None, "No group here") == str(base)


# ---------------------------------------------------------------------------
# manage_tickets group actions
# ---------------------------------------------------------------------------

def test_create_group_with_workspace(tmp_path):
    own = tmp_path / "acme"
    own.mkdir()
    out = _run({"action": "create_group", "group": "Acme", "workspace": str(own), "folder": ""})
    assert out["exit_code"] == 0
    db = SessionLocal()
    try:
        g = _get_group(db, None, "Acme")
        assert g.workspace == str(own.resolve())
    finally:
        db.close()


def test_create_group_rejects_a_bogus_workspace(tmp_path):
    out = _run({"action": "create_group", "group": "Bogus", "workspace": str(tmp_path / "nope")})
    assert out["exit_code"] == 1
    assert "workspace" in out["error"].lower()


def test_update_group_sets_and_clears_the_workspace(tmp_path):
    own = tmp_path / "proj"
    own.mkdir()
    _run({"action": "create_group", "group": "Delta"})
    assert _run({"action": "update_group", "group": "Delta", "workspace": str(own)})["exit_code"] == 0
    db = SessionLocal()
    try:
        assert _get_group(db, None, "Delta").workspace == str(own.resolve())
    finally:
        db.close()
    assert _run({"action": "update_group", "group": "Delta", "workspace": ""})["exit_code"] == 0
    db = SessionLocal()
    try:
        assert _get_group(db, None, "Delta").workspace is None
    finally:
        db.close()
