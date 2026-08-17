"""Running out of agent rounds is not "done".

The agent loop emits a ``rounds_exhausted`` event when it burns through
``max_rounds`` while still working. The ticket pipeline used to drop that event
on the floor, so a coder cut off mid-task — the real case: it was installing
Playwright's system libraries to verify its own page and never got there —
posted "🛠️ Implementation in the workspace complete", moved to Reviewable, and
(with the Reviewer disabled) auto-closed as Done. The page it shipped was still
falling back to a placeholder, and nothing in the ticket said so.

Now the flag rides back with the stage result: the coder resumes with its own
transcript, and if it still can't finish, the ticket parks in Working instead
of claiming success. A Reviewer that runs out of rounds can't be trusted to
have PASSed either.
"""

import asyncio
import json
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


@pytest.fixture
def all_stages(monkeypatch):
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": True, "name": stage.capitalize()})
    yield


def _make_ticket(status="Ready", stage="coder"):
    tid = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Ticket(id=tid, owner=None, title="Build the thing", status=status, position=0))
        db.commit()
    finally:
        db.close()
    tp._update_state(tid, None, enrolled=True, stage=stage)
    return tid


def _ticket(tid):
    db = SessionLocal()
    try:
        return db.query(Ticket).filter(Ticket.id == tid).first()
    finally:
        db.close()


def _bodies(tid):
    db = SessionLocal()
    try:
        return [c.body for c in db.query(TicketComment)
                .filter(TicketComment.ticket_id == tid)
                .order_by(TicketComment.created_at.asc()).all()]
    finally:
        db.close()


# ---------------------------------------------------------------------------
# The result contract
# ---------------------------------------------------------------------------


def test_unpack_stage_result_accepts_every_stub_shape():
    """Tests stub _run_stage with bare text or the older 2-tuple; both must work."""
    assert tp._unpack_stage_result("just text") == ("just text", None, False)
    assert tp._unpack_stage_result(("t", {"tokens_in": 1})) == ("t", {"tokens_in": 1}, False)
    assert tp._unpack_stage_result(("t", None, True)) == ("t", None, True)


# ---------------------------------------------------------------------------
# Coder
# ---------------------------------------------------------------------------


def test_capped_coder_is_not_announced_as_complete(all_stages, monkeypatch):
    """The regression: a cut-off run must never reach the Reviewer as 'complete'."""
    tid = _make_ticket()
    calls = []

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        calls.append((stage, feedback))
        if stage == "coder":
            # Narration that stops mid-task — indistinguishable from a finished
            # run by text alone, which is exactly why the flag exists.
            return "Playwright is available — let me verify. Missing system libs — installing them.", None, True
        return "Fine.\nVERDICT: PASS", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    joined = "\n".join(_bodies(tid))
    assert "Implementation in the workspace complete" not in joined
    assert "hit its step limit" in joined
    assert "ran out of steps" in joined
    # It never reached the reviewer, and the ticket did not close.
    assert [c[0] for c in calls] == ["coder"] * (tp.CODER_CAP_CONTINUATIONS + 1)
    assert _ticket(tid).status == "Working"
    state = tp._get_state(tid, None)
    assert state.get("status") == "error"
    assert state.get("stage") is None


def test_capped_coder_resumes_with_its_own_transcript(all_stages, monkeypatch):
    """The continuation must say 'resume', not 'start over' — the edits are on disk."""
    tid = _make_ticket()
    seen = []
    runs = {"n": 0}

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        seen.append(feedback)
        runs["n"] += 1
        if stage == "coder":
            if runs["n"] == 1:
                return "Wrote house.js. Now installing system libs.", None, True
            return "Finished and verified.", None, False
        return "Fine.\nVERDICT: PASS", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    assert seen[0] is None                      # first run gets no feedback
    assert "ran out of steps" in seen[1]
    assert "Do not start over" in seen[1]
    assert "Wrote house.js" in seen[1]          # its own transcript comes back
    # Having finished on the retry, the normal path resumes.
    joined = "\n".join(_bodies(tid))
    assert "Implementation in the workspace complete" in joined
    assert _ticket(tid).status == "Done"


# ---------------------------------------------------------------------------
# Reviewer
# ---------------------------------------------------------------------------


def test_capped_reviewer_pass_does_not_close_the_ticket(all_stages, monkeypatch):
    """A review that ran out of rounds never finished looking."""
    tid = _make_ticket(stage="reviewer", status="Reviewable")

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        return "Looks fine so far.\nVERDICT: PASS", None, True

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    joined = "\n".join(_bodies(tid))
    assert "Review passed" not in joined
    # One message now covers every capped verdict, not just PASS — see
    # tests/test_ticket_pipeline_respec_deadlock.py for the other three.
    assert "ran out of steps" in joined and "not a verdict" in joined
    assert _ticket(tid).status == "Reviewable"
    assert tp._get_state(tid, None).get("status") == "error"


# ---------------------------------------------------------------------------
# Token accounting
# ---------------------------------------------------------------------------


def test_cached_input_is_recorded_not_dropped(all_stages, monkeypatch):
    """`in: 50` for a 25-round run was cache traffic going uncounted."""
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        usage = {"tokens_in": 50, "tokens_out": 24976,
                 "cache_read": 812_000, "cache_write": 41_000,
                 "model": "claude-opus-5", "endpoint": "https://api.anthropic.com/v1/messages"}
        if stage == "coder":
            return "Done.", usage, False
        return "Fine.\nVERDICT: PASS", usage, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    tokens = tp._get_state(tid, None)["tokens"]
    assert tokens["cache_read"] == 2 * 812_000
    assert tokens["cache_write"] == 2 * 41_000
    entry = tokens["per_model"]["claude-opus-5"]
    assert entry["endpoint"] == "https://api.anthropic.com/v1/messages"
    assert entry["cache_read"] == 2 * 812_000

    db = SessionLocal()
    try:
        metas = [json.loads(c.meta) for c in
                 db.query(TicketComment).filter(TicketComment.ticket_id == tid).all() if c.meta]
    finally:
        db.close()
    assert all(m["cache_read"] == 812_000 and m["model"] == "claude-opus-5" for m in metas)


def test_effort_stats_land_on_the_comment_and_the_ticket(all_stages, monkeypatch):
    """"24/25 rounds" vs "3/25" is the fastest read on why a run ended."""
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        usage = {"tokens_in": 10, "tokens_out": 20, "cache_read": 0, "cache_write": 0,
                 "model": "m", "endpoint": "http://x",
                 "rounds": 25, "max_rounds": 25, "tool_calls": 61,
                 "tools": {"bash": 40, "read_file": 21}}
        if stage == "coder":
            return "Done.", usage, False
        return "Fine.\nVERDICT: PASS", usage, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    # Lifetime effort accumulates like the token totals do.
    tokens = tp._get_state(tid, None)["tokens"]
    assert tokens["rounds"] == 50 and tokens["tool_calls"] == 122

    db = SessionLocal()
    try:
        metas = [json.loads(c.meta) for c in
                 db.query(TicketComment).filter(TicketComment.ticket_id == tid).all() if c.meta]
    finally:
        db.close()
    # The cap rides along so the UI can tell "cut off" from "stopped early".
    assert all(m["rounds"] == 25 and m["max_rounds"] == 25 for m in metas)
    assert all(m["tool_calls"] == 61 for m in metas)


def test_tool_tally_is_names_and_counts_only():
    """The raw tool_events carry every command and its full output — far too
    heavy for a comment's meta column."""
    events = [{"tool": "bash", "command": "ls", "output": "x" * 50_000},
              {"tool": "bash", "command": "pwd", "output": "/"},
              {"tool": "read_file", "command": "a.py", "output": "…"},
              "not-a-dict", {"no_tool_key": 1}]
    assert tp._tool_tally(events) == {"bash": 2, "read_file": 1, "?": 1}
    # Most-used first, so the round hog is the first thing you read; ties fall
    # back to the name for a stable order.
    assert list(tp._tool_tally(events)) == ["bash", "?", "read_file"]
    assert tp._tool_tally(None) == {}


def test_each_round_becomes_its_own_paragraph(monkeypatch):
    """The deltas are raw text chunks, so without a separator the last sentence
    of one round and the first of the next were glued together in the comment:
    "…reading the working notes.Everything looks already implemented…"."""
    async def fake_stream(**kwargs):
        yield 'data: {"delta": "Reading the working notes."}\n\n'
        yield 'data: {"type": "agent_step", "round": 2}\n\n'
        yield 'data: {"delta": "Everything looks implemented."}\n\n'
        yield 'data: {"type": "agent_step", "round": 3}\n\n'
        yield 'data: {"delta": "Browser works now."}\n\n'

    import src.agent_loop as al
    monkeypatch.setattr(al, "stream_agent_loop", fake_stream)

    text, _usage, _exhausted = asyncio.run(tp._run_agent(
        system="s", user="u", chat_url="http://x", model="m", headers={},
        owner=None, workspace=None, relevant=set(), disabled=set(), max_rounds=5,
    ))
    assert text == ("Reading the working notes.\n\n"
                    "Everything looks implemented.\n\n"
                    "Browser works now.")
    assert "notes.Everything" not in text


def test_coder_prompt_matches_its_actual_privileges():
    """The container drops to uid 1000 via gosu, so `apt-get install` fails with
    EPERM. The prompt used to say the shell was "NOT sandboxed", that the coder
    "may and should" apt-get install, and to "never refuse or skip a step
    because it needs a system install" — an instruction to keep retrying
    something that can never succeed. A run died mid-`apt-get` doing exactly
    that."""
    preamble = tp.CORE_PREAMBLE["coder"]
    assert "UNPRIVILEGED" in preamble
    assert "no root and no sudo" in preamble
    assert "pip install --user" in preamble        # the path that does work
    # The old instructions must be gone, not merely contradicted elsewhere.
    assert "shell is NOT sandboxed" not in preamble
    assert "Never refuse or skip a step because it needs a system install" not in preamble


def test_coder_is_pointed_at_the_code_graph_before_grepping():
    """Installing graphify in the image does nothing on its own — the coder
    only stops re-deriving the layout every run if it is told to ask the graph
    first."""
    preamble = tp.CORE_PREAMBLE["coder"]
    assert "graphify query" in preamble
    # grep stays available, but as the fallback rather than the first move.
    assert "BEFORE YOU GREP" in preamble
    # Building the graph is the harness's job (deterministic, zero rounds), so
    # the prompt must not send the agent off to create it.
    assert "already has a current code knowledge graph" in preamble


def test_graph_is_built_before_a_stage_and_refreshed_after_the_coder(tmp_path, monkeypatch):
    """Whether a graph exists is a fact the harness can check for free — asking
    the model to run `graphify update .` spends rounds and may just not happen."""
    calls = []

    async def fake_ensure(workspace, *, rebuild=False):
        calls.append((workspace, rebuild))
        return True

    monkeypatch.setattr(tp, "_ensure_code_graph", fake_ensure)
    monkeypatch.setattr(tp, "_ticket_workspace", lambda owner, group, title=None: str(tmp_path))
    monkeypatch.setattr(tp, "get_stage_config",
                        lambda stage: {"enabled": stage == "coder", "name": stage.capitalize(),
                                       "workspace": str(tmp_path)})
    tid = _make_ticket()

    async def fake_run_stage(stage, ticket_id, owner, feedback=None):
        return "Implemented.", None, False

    monkeypatch.setattr(tp, "_run_stage", fake_run_stage)
    asyncio.run(tp._drive(tid, None))

    # _run_stage is stubbed here, so only the post-coder refresh is observable —
    # and it must be a rebuild, because the coder just changed the files.
    assert (str(tmp_path), True) in calls


def test_graph_build_never_breaks_the_pipeline(tmp_path):
    """The graph is an accelerator; the agent still has grep without it."""
    # No workspace at all, and a path that is not a directory.
    assert asyncio.run(tp._ensure_code_graph(None)) is False
    assert asyncio.run(tp._ensure_code_graph(str(tmp_path / "nope"))) is False


def test_coder_is_told_about_its_notes_file(monkeypatch):
    """The coder's only memory between runs — every run starts context-empty."""
    assert tp.NOTES_FILENAME.startswith(".")          # our bookkeeping, not the project's
    preamble = tp.CORE_PREAMBLE["coder"]
    assert tp.NOTES_FILENAME in preamble
    assert "READ IT FIRST" in preamble
    # ...and the concrete path is in the task message, rooted at the workspace
    # (for a grouped ticket that is the group's own project folder).
    snap = {"title": "T", "description": "D", "group": "Yarro", "skills": []}
    msg = tp._build_user_message("coder", snap, "/app/workspace/yarro", None)
    assert "/app/workspace/yarro/" + tp.NOTES_FILENAME in msg


def test_usage_with_only_cache_traffic_still_counts(all_stages, monkeypatch):
    """A fully-cached round reports input_tokens≈0; it must not be discarded."""
    tid = _make_ticket()
    tp._add_tokens(tid, None, {"tokens_in": 0, "tokens_out": 0, "cache_read": 90_000,
                               "cache_write": 0, "model": "m", "endpoint": "http://x"})
    assert tp._get_state(tid, None)["tokens"]["cache_read"] == 90_000
