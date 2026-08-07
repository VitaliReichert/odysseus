"""Per-ticket skill attachment: Brain skills flow into the AI pipeline.

A ticket can carry a list of installed skill names (chosen in the board's
detail dialog). The pipeline injects each skill's SKILL.md into the CODER's
and REVIEWER's context (follow / verify-adherence respectively); the
FORMULATOR gets only the names so specs reference skills instead of
restating them. Skill names are soft references — deleted skills are
skipped, never fatal.
"""
import asyncio
import json
import uuid

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import core.database as cdb
from core.database import SessionLocal, Ticket, TicketComment
from routes.ticket_routes import _clean_skill_list, _ticket_to_dict
import src.ticket_pipeline as tp

_SKILL_MD = ("---\nname: frontend-design\n---\n# Frontend Design\n"
             "## Procedure\nUse the design tokens; never inline hex colors.")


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


def _make_ticket(skills=None):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="T", description="Build the page.",
                      status="New", position=0,
                      skills=json.dumps(skills) if skills else None))
        db.commit()
    finally:
        db.close()
    return tid


# ── route helpers ────────────────────────────────────────────────────────────

def test_clean_skill_list_sanitizes():
    raw = ["  frontend-design ", "frontend-design", "FRONTEND-DESIGN", 42, "", None, "b"]
    assert _clean_skill_list(raw) == ["frontend-design", "b"]


def test_clean_skill_list_caps_at_twenty():
    assert len(_clean_skill_list([f"s{i}" for i in range(50)])) == 20


def test_ticket_to_dict_round_trips_skills():
    tid = _make_ticket(["frontend-design", "api-conventions"])
    db = SessionLocal()
    try:
        t = db.query(Ticket).filter(Ticket.id == tid).first()
        assert _ticket_to_dict(t)["skills"] == ["frontend-design", "api-conventions"]
    finally:
        db.close()


def test_ticket_to_dict_no_skills_is_none():
    tid = _make_ticket()
    db = SessionLocal()
    try:
        t = db.query(Ticket).filter(Ticket.id == tid).first()
        assert _ticket_to_dict(t)["skills"] is None
    finally:
        db.close()


# ── pipeline snapshot ────────────────────────────────────────────────────────

def test_snapshot_carries_skills():
    tid = _make_ticket(["frontend-design"])
    snap = tp._ticket_snapshot(tid, None)
    assert snap["skills"] == ["frontend-design"]


def test_snapshot_merges_group_default_skills():
    from core.database import TicketGroup
    db = SessionLocal()
    try:
        db.add(TicketGroup(id=str(uuid.uuid4()), owner=None, name="Web",
                           skills=json.dumps(["frontend-design", "api-conventions"])))
        db.commit()
    finally:
        db.close()
    tid = _make_ticket(["api-conventions", "testing"])  # overlaps one group default
    db = SessionLocal()
    try:
        db.query(Ticket).filter(Ticket.id == tid).update({"group_name": "Web"})
        db.commit()
    finally:
        db.close()
    snap = tp._ticket_snapshot(tid, None)
    # Ticket's own skills first, group defaults appended, overlap deduped.
    assert snap["skills"] == ["api-conventions", "testing", "frontend-design"]


def test_snapshot_group_without_defaults_changes_nothing():
    from core.database import TicketGroup
    db = SessionLocal()
    try:
        db.add(TicketGroup(id=str(uuid.uuid4()), owner=None, name="Plain"))
        db.commit()
    finally:
        db.close()
    tid = _make_ticket(["testing"])
    db = SessionLocal()
    try:
        db.query(Ticket).filter(Ticket.id == tid).update({"group_name": "Plain"})
        db.commit()
    finally:
        db.close()
    assert tp._ticket_snapshot(tid, None)["skills"] == ["testing"]


def test_group_to_dict_round_trips_skills():
    from core.database import TicketGroup
    from routes.ticket_routes import _group_to_dict
    g = TicketGroup(id=str(uuid.uuid4()), owner=None, name="Web",
                    skills=json.dumps(["frontend-design"]))
    assert _group_to_dict(g)["skills"] == ["frontend-design"]
    assert _group_to_dict(TicketGroup(id="x", owner=None, name="Y"))["skills"] is None


def test_snapshot_tolerates_corrupt_skills_json():
    tid = _make_ticket()
    db = SessionLocal()
    try:
        db.query(Ticket).filter(Ticket.id == tid).update({"skills": "{not json"})
        db.commit()
    finally:
        db.close()
    assert tp._ticket_snapshot(tid, None)["skills"] == []


# ── pipeline context injection ───────────────────────────────────────────────

@pytest.fixture
def fake_skill_store(monkeypatch):
    import services.memory.skills as sk

    def fake_read(self, name, owner=None):
        return _SKILL_MD if name == "frontend-design" else None
    monkeypatch.setattr(sk.SkillsManager, "read_skill_md", fake_read)
    yield


def test_coder_gets_full_skill_content(fake_skill_store):
    ctx = tp._skills_context("coder", ["frontend-design"], None)
    assert "## Skill: frontend-design" in ctx
    assert "never inline hex colors" in ctx
    assert "follow their procedures" in ctx


def test_reviewer_gets_full_skill_content(fake_skill_store):
    ctx = tp._skills_context("reviewer", ["frontend-design"], None)
    assert "never inline hex colors" in ctx
    assert "verify the implementation adheres" in ctx


def test_formulator_gets_names_only(fake_skill_store):
    ctx = tp._skills_context("formulator", ["frontend-design"], None)
    assert "frontend-design" in ctx
    assert "never inline hex colors" not in ctx


def test_missing_skill_is_skipped(fake_skill_store):
    ctx = tp._skills_context("coder", ["frontend-design", "deleted-skill"], None)
    assert "## Skill: frontend-design" in ctx
    assert "deleted-skill" not in ctx
    # ALL skills missing -> no block at all
    assert tp._skills_context("coder", ["deleted-skill"], None) == ""


def test_no_skills_no_block():
    assert tp._skills_context("coder", [], None) == ""
    assert tp._skills_context("formulator", None, None) == ""


# ── the whole skill goes in ──────────────────────────────────────────────────
# A real imported skill (ui-ux-pro-max) is ~13.5k chars. Under the old 8k cap
# it arrived cut off mid-procedure and the coder had to go dig the rest out of
# the skill directory itself, so the caps below have to clear that comfortably.

@pytest.fixture
def big_skill_store(monkeypatch):
    import services.memory.skills as sk

    def fake_read(self, name, owner=None):
        if name == "big":
            return "---\nname: big\n---\n# Big\n" + ("x" * 40_000) + "\nTAIL-MARKER"
        if name == "huge":
            return "---\nname: huge\n---\n# Huge\n" + ("y" * 200_000)
        return None
    monkeypatch.setattr(sk.SkillsManager, "read_skill_md", fake_read)
    yield


def test_realistic_skill_is_not_truncated(big_skill_store):
    """40k chars — several times the largest real skill — arrives whole."""
    ctx = tp._skills_context("coder", ["big"], None)
    assert "TAIL-MARKER" in ctx
    assert "truncated" not in ctx


def test_pathological_skill_is_clipped_with_a_pointer(big_skill_store):
    ctx = tp._skills_context("coder", ["huge"], None)
    assert len(ctx) < tp._SKILL_MAX_CHARS + 2_000
    assert "truncated" in ctx
    # The clip has to say where the rest lives, or the agent is stuck.
    assert "'huge'" in ctx


def test_total_budget_caps_many_big_skills(big_skill_store):
    ctx = tp._skills_context("coder", ["big"] * 12, None)
    assert len(ctx) <= tp._SKILLS_TOTAL_MAX_CHARS + 2_000


def test_no_attached_skill_is_silently_dropped(monkeypatch):
    """Overflow the budget: whatever does not fit must still be named."""
    import services.memory.skills as sk
    monkeypatch.setattr(
        sk.SkillsManager, "read_skill_md",
        lambda self, name, owner=None: "z" * 59_000,
    )
    names = ["a", "b", "c", "d", "e"]
    ctx = tp._skills_context("coder", names, None)

    included = {n for n in names if f"## Skill: {n}" in ctx}
    left_out = [n for n in names if n not in included]
    assert included, "the first skills must still make it in"
    assert left_out, "fixture is meant to overflow the budget"

    tail = ctx.rsplit("left out here for space", 1)[-1]
    for n in left_out:
        assert n in tail, f"{n} vanished without a trace"
    assert len(ctx) <= tp._SKILLS_TOTAL_MAX_CHARS + 2_000


def test_large_skill_arrives_whole(monkeypatch):
    """50k chars used to come back clipped to 8k; attached skills now go in whole."""
    import services.memory.skills as sk
    monkeypatch.setattr(sk.SkillsManager, "read_skill_md",
                        lambda self, name, owner=None: "x" * 50_000)
    ctx = tp._skills_context("coder", ["big-skill"], None)
    assert "truncated" not in ctx
    assert len(ctx) > 50_000
