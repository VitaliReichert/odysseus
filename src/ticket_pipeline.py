"""AI ticket pipeline — the "Assign to AI" engine for the Kanban board.

Three role agents drive a ticket across the fixed columns
``New -> Ready -> Working -> Reviewable -> Done``:

- **Formulator** rewrites a raw New ticket into a clear, implementation-ready
  spec (fixed Goal/Context/Steps/Acceptance-criteria/Out-of-scope structure,
  grounded in the coder workspace via read-only tools when configured; the
  core task stays identical) and the ticket advances to Ready.
- **Coder** implements the spec inside a bound *workspace* directory using the
  file/shell tools, claiming the ticket into Working, then advancing it to
  Reviewable.
- **Reviewer** verifies that exactly the spec was implemented (adds nothing),
  files follow-up tickets for good extra ideas (they wait in New until the
  user assigns them manually), and moves the ticket to Done (PASS), back to
  Ready for a bounded coder retry (FAIL/CHANGES), or back to New for a bounded
  Formulator re-spec when the specification itself is unusable (RESPEC).

Design notes:
- **Harness-authoritative**: this module owns every column transition and
  writes the comments deterministically. The agents only do the work — a small
  local model is never relied upon to move the ticket or to remember to comment.
- Reuses the exact machinery scheduled crew tasks use: ``stream_agent_loop``
  (src/agent_loop.py), the enabled->disabled tool inversion + grace-summary loop
  (src/task_scheduler.py), ``resolve_endpoint_by_id`` (src/endpoint_resolver.py),
  and the ticket audit helpers ``_log_event``/``_renumber_column``
  (routes/ticket_routes.py).
- Per-ticket state lives in the ``Ticket.pipeline_state`` JSON column; this
  module is its only writer.

Config comes from ``settings["ticket_agents"]`` (see DEFAULT_SETTINGS in
src/settings.py), edited in Settings -> Ticket AI Agents.
"""

import asyncio
import json
import logging
import os
import re
import uuid
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

STAGES = ("formulator", "coder", "reviewer")

# Guards
MAX_CODER_RETRIES = 2       # reviewer FAIL/CHANGES bounces to the coder at most this many times
MAX_SPEC_RETRIES = 1        # reviewer RESPEC bounces to the formulator at most this many times
                            # (each re-spec restarts the whole F->C->R chain, so keep it tight)
CODER_EMPTY_RETRIES = 2     # extra coder attempts after an empty model response
CODER_EMPTY_BACKOFF_S = 20.0  # wait before each empty-response retry (rides out rate-limit bursts)
MAX_ACTIVE_PIPELINES = 3    # soft cap on concurrent pipelines (Semaphore(1) still serialises model work)
# Default per-stage agent-loop round caps. Deliberately tight: the loop
# re-sends the whole transcript every round, so the cap is the pipeline's main
# token lever. Override per stage via settings ticket_agents.<stage>.max_rounds.
_STAGE_MAX_ROUNDS = {"formulator": 10, "coder": 25, "reviewer": 15}

# Fixed, NON-editable core-task preamble prepended to each stage's editable
# system prompt. Encodes each role's invariant so the operator's prompt can only
# refine, never subvert, the role.
CORE_PREAMBLE = {
    "formulator": (
        "You are the Formulator in an automated ticket pipeline. Rewrite the raw ticket below into a "
        "precise, self-contained specification that a SMALLER AI coder model can implement without "
        "guessing. The coder sees ONLY your specification — never the original ticket text — so carry "
        "over every relevant detail. KEEP THE CORE TASK IDENTICAL: make it clearer and more precise; "
        "do NOT add scope, remove scope, or invent new requirements. If the ticket is ambiguous, choose "
        "the most conservative reading and note that under Context — do not expand the task.\n"
        "If a workspace directory is given, FIRST inspect the real code with the read-only tools "
        "(ls, glob, grep, read_file) and reference actual file paths, function and class names in the "
        "spec. Never state a path or name you have not verified. You also have bash/python for "
        "inspection: run commands freely, and install any helper tools you need for analysis "
        "(pip install, apt-get install, npm install — the system is yours, like a normal dev machine). "
        "Just do not modify the project files in the workspace: your deliverable is the spec, not code. "
        "Leave git alone: do not read the git history or run git commands — ground the spec in the "
        "files as they are on disk right now; commits are exclusively the user's business.\n"
        "If the ticket refers to earlier work or assumes context you cannot see ('again', 'like "
        "before', 'you installed the wrong package') use ticket_lookup: list the board, then view "
        "the relevant ticket(s) — their descriptions, comments and history — and carry the facts "
        "you learn into the spec. The current ticket's 'Origin ticket' link (shown in view) is "
        "usually the one meant. ticket_lookup is read-only; never try to move or edit tickets.\n"
        "URLS ARE GROUND TRUTH: if the ticket references a URL, you MUST web_fetch it FIRST and base "
        "the spec on what the page actually says — the real name of the tool, its exact install "
        "command(s), its docs. Follow links to installation/README pages when needed; use web_search "
        "if the page alone is not enough. NEVER assume a same-named package on npm/PyPI/apt is the "
        "right one — name collisions are common; confirm identity from the page content (its "
        "description must match) before naming a package in the spec. Put the verified install "
        "commands AND the source URL into the spec, and make one Acceptance criterion that the "
        "installed tool really is the one from that URL (e.g. its CLI runs and its --help/output "
        "matches the page's description). The coder has NO web access — it can only run what you "
        "wrote down, so every command, package name and fact it needs must be stated verbatim in "
        "the spec.\n"
        "DELIVERABLE TYPE — decide it BEFORE writing the spec: if the ticket asks for a text the user "
        "will READ (an explanation, guide, concept, summary, poem, story — not code, and not a file "
        "the ticket explicitly wants in the workspace), the deliverable is a LIBRARY DOCUMENT. Write "
        "the Steps so the coder creates exactly ONE document with the create_document tool (state its "
        "exact title in the spec) and the Acceptance criteria so the reviewer checks that document "
        "via manage_documents. Do NOT invent a workspace file path (like notes.txt or gedicht.txt) "
        "for such content. Workspace files are only for code and for files the ticket explicitly "
        "places in the workspace.\n"
        "Write the specification in exactly this markdown structure:\n"
        "## Goal\nOne or two sentences: what must work when the ticket is done.\n"
        "## Context\nFacts the coder needs: current behaviour, involved files (paths), constraints.\n"
        "## Steps\nNumbered, concrete implementation steps — one action each, with file path where known.\n"
        "## Acceptance criteria\nA '- [ ]' checklist of objectively verifiable outcomes (the reviewer will test exactly these).\n"
        "## Out of scope\nWhat must NOT be changed.\n"
        "Avoid vague words like 'improve' or 'handle properly' — state the exact expected behaviour "
        "(inputs, outputs, error cases). Do NOT move the ticket or change its status — the system does "
        "that automatically. Reply with the specification only: no greetings, no explanations before or after it."
    ),
    "coder": (
        "You are the Coder in an automated ticket pipeline. Implement EXACTLY the specification below "
        "inside the bound workspace directory, using the file and shell tools. Call get_workspace first. "
        "Work through the spec's Steps in order, satisfy every Acceptance criterion, and respect its "
        "Out-of-scope section — add nothing extra. Where feasible, run the code / tests to verify "
        "your work. Project files you create or change must stay inside the workspace, but the shell "
        "is NOT sandboxed: you may and should install anything the task needs on the system "
        "(pip install, apt-get install, npm install, downloading tools — like Claude Code on a dev "
        "machine). Never refuse or skip a step because it needs a system install; install it and "
        "continue. If the ticket itself asks you to install or set up a tool, doing that IS the task.\n"
        "When the spec gives exact install commands or package names, run EXACTLY those — never "
        "substitute a similarly-named package or a different package manager. After installing a "
        "tool, RUN it (e.g. --help or a smoke test) to prove it is the tool the spec describes. If "
        "the spec is missing a fact you would have to guess (a package name, a URL's content), do "
        "not guess: state precisely what is missing in your summary so the reviewer can bounce it.\n"
        "EXCEPTION — document deliverables: if the spec's deliverable is a DOCUMENT for the user "
        "(an explanation, guide, concept, write-up — not code), create it with the create_document "
        "tool so it appears in the user's document library. Use workspace files only for code and "
        "for files the spec explicitly places in the workspace.\n"
        "GIT IS OFF-LIMITS: never commit, branch, tag, push or otherwise touch git — the user alone "
        "decides if and when anything is committed. Do not read the git history for context either; "
        "everything you need is in the spec and the files on disk.\n"
        "Do NOT move the ticket or change its status — the system "
        "handles column transitions. When finished, end your reply with a SHORT bullet-point summary "
        "(what you changed, what you verified — for a created document, include its exact title)."
    ),
    "reviewer": (
        "You are the Reviewer in an automated ticket pipeline. Decide whether the specification below "
        "was implemented in the workspace — completely, correctly, and with nothing extra. Do not trust "
        "the coder's summary: verify in the code itself. You have read/grep/glob/ls plus bash/python to "
        "run code and tests, but NO write tools — you must not add or change anything in the project. "
        "The shell is not sandboxed: installing tools or dependencies on the system that you need to "
        "run the code or its tests (pip/apt-get/npm install) is allowed and encouraged — never fail a "
        "criterion just because a dependency was missing on your side.\n"
        "GIT IS NOT EVIDENCE: never use git (log, diff, show, status, blame) to judge the work. "
        "Nothing in this pipeline commits — the user alone manages commits — so a clean working tree "
        "or an unrelated last commit says NOTHING about what the coder did. Judge only the files as "
        "they exist in the workspace right now, and by running them.\n"
        "If the spec builds on earlier tickets and you need their context, read them with the "
        "read-only ticket_lookup tool (list, then view — includes comments and history).\n"
        "If the spec references a URL as its source, web_fetch that page and verify the result against "
        "the PAGE, not only against the spec's text: an installed package must demonstrably be the "
        "tool the page describes (run its CLI / check its description), not a same-named package from "
        "a registry. A wrong-but-name-matching install is NOT MET.\n"
        "If the spec's deliverable is a document in the user's library, verify it with manage_documents "
        "(action=list to find it, action=read to check its content) — read only, never delete or tidy.\n"
        "Procedure:\n"
        "1. Read the specification, especially its Acceptance criteria.\n"
        "2. Inspect the workspace and read every file the spec touches.\n"
        "3. Where feasible, RUN the code or tests instead of only reading.\n"
        "4. For EACH acceptance criterion output one line: 'MET: <criterion> — <evidence>' or "
        "'NOT MET: <criterion> — <what is wrong>'.\n"
        "5. If anything is NOT MET, add a section 'REQUIRED CHANGES:' listing concrete minimal fixes "
        "(file + what to change) for the coder.\n"
        "You may add one 'EXTRA: <short title> — <one sentence>' line per good OUT-OF-SCOPE idea (each "
        "becomes a separate ticket the user can approve; extras are never run automatically). "
        "Never put required fixes in EXTRA lines.\n"
        "Your reply MUST END with a line that is exactly one of these four:\n"
        "VERDICT: PASS\n"
        "VERDICT: FAIL\n"
        "VERDICT: CHANGES\n"
        "VERDICT: RESPEC\n"
        "PASS = every criterion MET, nothing missing; CHANGES = mostly correct but specific fixes are "
        "needed; FAIL = core task not implemented or fundamentally broken; RESPEC = the SPECIFICATION "
        "itself is unusable — no verifiable acceptance criteria, an exploration narrative instead of "
        "requirements, or contradictory/missing core requirements — so no coder attempt can fix it and "
        "the ticket must go back to the Formulator. When you choose RESPEC, add a section "
        "'SPEC PROBLEMS:' listing concretely what the Formulator must fix; use RESPEC only for spec "
        "defects, never for implementation gaps (those are FAIL/CHANGES). If you are unsure, or you "
        "could not verify a criterion, choose CHANGES — never PASS. Do NOT move the ticket or change "
        "its status — the system does that."
    ),
}

# Stage-specific "out of steps" instruction for the grace-summary fallback in
# _run_agent. The generic "summarize what you accomplished" is wrong for two
# stages: the formulator's answer becomes the ticket description verbatim (a
# progress summary would corrupt the spec), and the reviewer's answer must
# still end in a parseable VERDICT line.
_GRACE_TASK = {
    "formulator": (
        "Write the final specification NOW from what you have seen so far, in the required structure "
        "(## Goal / ## Context / ## Steps / ## Acceptance criteria / ## Out of scope). "
        "Output only the specification."
    ),
    "coder": "Summarize what you changed and what is still pending, as short bullet points.",
    "reviewer": (
        "Give your final review NOW from what you inspected: one MET/NOT MET line per acceptance "
        "criterion, then end with 'VERDICT: PASS', 'VERDICT: FAIL', 'VERDICT: CHANGES' or "
        "'VERDICT: RESPEC' (spec unusable). If you could not verify enough, use VERDICT: CHANGES."
    ),
}

# Per-role tool allowlists (exact set exposed to the model). The coder set is
# assembled at runtime from TASK_DEFAULT_SHELL_TOOLS. The reviewer can run tests
# (bash/python) but deliberately has NO write_file/edit_file.
#
# NOTE: no ``manage_tickets`` here. The pipeline is harness-authoritative — this
# module owns every column transition and creates follow-up tickets from the
# reviewer's ``EXTRA:`` lines. Exposing (let alone forcing) manage_tickets makes
# a small local model try to move the ticket itself — which fights the harness
# and, in fenced-tool mode, makes the reviewer emit a tool call instead of its
# ``VERDICT`` text (an empty response that stalls the pipeline).
# ``ticket_lookup`` is the safe alternative: read-only board/ticket access
# (list/view incl. comments + history) so a stage can look up earlier tickets
# the current one refers to, without any way to move or edit them.
_FORMULATOR_TOOLS: Set[str] = {"read_file", "grep", "glob", "ls", "get_workspace",
                               "bash", "python", "web_fetch", "web_search", "ticket_lookup"}
_REVIEWER_TOOLS: Set[str] = {"bash", "python", "read_file", "grep", "glob", "ls", "get_workspace",
                             "manage_documents", "web_fetch", "web_search", "ticket_lookup"}
# On top of TASK_DEFAULT_SHELL_TOOLS: library-document tools, so tickets whose
# deliverable is a write-up ("explain how X works", "write a guide") land in
# the user's document library via the same create_document flow the chat uses —
# not as loose files in the workspace. The reviewer gets manage_documents
# (list/read) so it can verify such tickets.
_CODER_EXTRA_TOOLS: Set[str] = {"create_document", "manage_documents"}


# ── Concurrency / idempotency (mirror TaskScheduler) ────────────────────────
_active: Set[str] = set()                 # ticket_ids with a stage in flight
_active_lock = asyncio.Lock()
_model_sem = asyncio.Semaphore(1)         # one model-backed run at a time
_bg_tasks: Set[asyncio.Task] = set()      # strong refs so tasks aren't GC'd mid-run
_pipeline_tasks: Dict[str, asyncio.Task] = {}   # ticket_id -> its running pipeline task (for stop())


def _spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return t


# ── Settings / config ───────────────────────────────────────────────────────
def get_stage_config(stage: str) -> Dict:
    """Return the settings config dict for a stage (never None)."""
    from src.settings import get_setting
    agents = get_setting("ticket_agents", {}) or {}
    cfg = agents.get(stage) or {}
    return cfg if isinstance(cfg, dict) else {}


def _coder_workspace() -> str:
    """Workspace dir the pipeline agents work in.

    Settings value wins; otherwise fall back to the deployment default
    (docker-compose bind-mounts the host ./workspace dir to /app/workspace and
    sets ODYSSEUS_TICKET_WORKSPACE) so the pipeline works out of the box and
    the produced code stays inspectable from the host.
    """
    ws = (get_stage_config("coder").get("workspace") or "").strip()
    return ws or (os.environ.get("ODYSSEUS_TICKET_WORKSPACE") or "").strip()


def _group_workspace(base: str, owner: Optional[str], group_name: str) -> Optional[str]:
    """Resolve a grouped ticket's workspace: the group's subfolder under ``base``.

    A group with no folder (or a dangling group reference) means the whole
    workspace. The subfolder is created on first use — that IS the flow for a
    fresh project — but only after confining the resolved path to ``base``, so
    a malicious/broken folder value can never grant access outside it.
    Returns None when the folder escapes the workspace or can't be used.
    """
    from core.database import SessionLocal
    from routes.ticket_routes import _get_group
    from src.tool_execution import vet_workspace
    db = SessionLocal()
    try:
        g = _get_group(db, owner, group_name)
        folder = (g.folder or "").strip() if g else ""
    finally:
        db.close()
    if not folder:
        return base
    base_real = os.path.realpath(base)
    joined = os.path.realpath(os.path.join(base_real, folder))
    if joined != base_real and not joined.startswith(base_real + os.sep):
        return None
    try:
        os.makedirs(joined, exist_ok=True)
    except OSError:
        return None
    return vet_workspace(joined)


# ── DB helpers (short-lived sessions, matching the route/tool convention) ────
def _load_ticket(db, ticket_id: str, owner: Optional[str]):
    from core.database import Ticket
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        return None
    if owner is not None and t.owner != owner:
        return None
    return t


def _get_state(ticket_id: str, owner: Optional[str] = None) -> Dict:
    from core.database import SessionLocal
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t or not t.pipeline_state:
            return {}
        try:
            return json.loads(t.pipeline_state) or {}
        except (json.JSONDecodeError, TypeError):
            return {}
    finally:
        db.close()


def _update_state(ticket_id: str, owner: Optional[str] = None, **updates) -> Dict:
    """Merge ``updates`` into pipeline_state and persist. Returns the new state."""
    from core.database import SessionLocal
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return {}
        state: Dict = {}
        if t.pipeline_state:
            try:
                state = json.loads(t.pipeline_state) or {}
            except (json.JSONDecodeError, TypeError):
                state = {}
        state.update(updates)
        t.pipeline_state = json.dumps(state)
        db.commit()
        return state
    finally:
        db.close()


def _post_comment(ticket_id: str, author: str, body: str, meta: Optional[Dict] = None) -> None:
    """Append a ticket comment + history event (deterministic; never trusts the model).

    ``meta`` is server-written JSON side data (e.g. per-stage token usage) —
    stored in the comment's meta column, shown as a badge in the board UI."""
    from core.database import SessionLocal, TicketComment
    from routes.ticket_routes import _log_event
    body = (body or "").strip()
    if not body:
        return
    db = SessionLocal()
    try:
        db.add(TicketComment(id=str(uuid.uuid4()), ticket_id=ticket_id, author=author, body=body,
                             meta=json.dumps(meta) if meta else None))
        _log_event(db, ticket_id, "commented", author)
        db.commit()
    except Exception:
        logger.exception("ticket_pipeline: failed to post comment on %s", ticket_id)
    finally:
        db.close()


def _add_tokens(ticket_id: str, owner: Optional[str], usage: Optional[Dict]) -> None:
    """Accumulate a stage run's token usage into pipeline_state["tokens"].

    The total survives re-assignments deliberately — it is the ticket's
    lifetime AI cost, not just the latest run's."""
    if not usage or not (usage.get("tokens_in") or usage.get("tokens_out")):
        return
    tokens = _get_state(ticket_id, owner).get("tokens") or {}
    _update_state(ticket_id, owner, tokens={
        "in": int(tokens.get("in") or 0) + int(usage.get("tokens_in") or 0),
        "out": int(tokens.get("out") or 0) + int(usage.get("tokens_out") or 0),
    })


def _move(ticket_id: str, owner: Optional[str], new_status: str, actor: str) -> None:
    """Authoritatively move a ticket to ``new_status`` (renumber both columns + audit)."""
    from core.database import SessionLocal, TICKET_STATUSES
    from routes.ticket_routes import _log_event, _renumber_column
    if new_status not in TICKET_STATUSES:
        return
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return
        old = t.status
        if old == new_status:
            return
        siblings = _renumber_column(db, owner, new_status, exclude_id=t.id)
        t.status = new_status
        t.position = len(siblings)
        _log_event(db, t.id, "moved", actor, field="status", from_value=old, to_value=new_status)
        _renumber_column(db, owner, old, exclude_id=t.id)
        db.commit()
    finally:
        db.close()


def _set_description(ticket_id: str, owner: Optional[str], new_desc: str, actor: str) -> None:
    from core.database import SessionLocal
    from routes.ticket_routes import _log_event
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return
        old = t.description or ""
        if old == new_desc:
            return
        _log_event(db, t.id, "edited", actor, field="description")
        t.description = new_desc
        db.commit()
    finally:
        db.close()


def _ticket_snapshot(ticket_id: str, owner: Optional[str], comment_limit: int = 12) -> Optional[Dict]:
    """Read the ticket + recent comments into a plain dict for prompt building."""
    from core.database import SessionLocal, TicketComment
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return None
        comments = (
            db.query(TicketComment)
            .filter(TicketComment.ticket_id == ticket_id)
            .order_by(TicketComment.created_at.asc())
            .all()
        )
        return {
            "id": t.id,
            "title": t.title or "(untitled)",
            "description": t.description or "",
            "status": t.status,
            "group": getattr(t, "group_name", None),
            "comments": [{"author": c.author or "?", "body": c.body} for c in comments[-comment_limit:]],
        }
    finally:
        db.close()


# ── Prompt building ─────────────────────────────────────────────────────────
def _comments_block(snap: Dict) -> str:
    if not snap.get("comments"):
        return ""
    lines = [f"- {c['author']}: {c['body']}" for c in snap["comments"]]
    return "\n\nPrevious comments (most recent last):\n" + "\n".join(lines)


def _build_user_message(stage: str, snap: Dict, workspace: Optional[str], feedback: Optional[str]) -> str:
    title = snap["title"]
    desc = snap["description"] or "(no description)"
    # For grouped tickets the workspace is already the group's project folder —
    # tell the agent so it treats that folder as the entire project.
    group_note = ""
    if snap.get("group"):
        group_note = (f"\nThis ticket belongs to the project group '{snap['group']}'. The workspace "
                      "directory above is that project's folder — it is the whole project; work only there.")
    if stage == "formulator":
        msg = f"# Ticket to reformulate\n\nTitle: {title}\n\nCurrent description:\n{desc}"
        if workspace:
            msg += f"\n\nWorkspace directory (inspect it to ground your spec in the real code — do not modify it): {workspace}{group_note}"
        if feedback:
            msg += (
                "\n\nThe Reviewer REJECTED the previous specification (it is the current description "
                "above). Write a proper spec this time — the core task stays the one the original "
                "ticket asked for (see the comments/history if needed). Fix exactly these problems:\n"
                f"{feedback}"
            )
        return msg + _comments_block(snap)
    if stage == "coder":
        msg = (
            f"# Implement this ticket\n\nTitle: {title}\n\nSpecification:\n{desc}\n\n"
            f"Workspace directory (all your file/shell work happens here): {workspace}{group_note}"
            f"{_comments_block(snap)}"
        )
        if feedback:
            msg += f"\n\nThe reviewer asked for these changes — address them:\n{feedback}"
        return msg
    # reviewer
    return (
        f"# Review this implementation\n\nTitle: {title}\n\nSpecification the coder had to implement:\n{desc}\n\n"
        f"Workspace directory to inspect/test: {workspace}{group_note}{_comments_block(snap)}\n\n"
        "Verify the spec was met exactly, then give your VERDICT (and any EXTRA ideas)."
    )


def _compute_tools(stage: str) -> Tuple[Set[str], Set[str]]:
    """Return (relevant_tools_allowlist, disabled_tools_denylist) for a stage."""
    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
    from src.settings import get_setting
    from src.task_scheduler import TASK_DEFAULT_SHELL_TOOLS

    if stage == "coder":
        allow = set(TASK_DEFAULT_SHELL_TOOLS) | _CODER_EXTRA_TOOLS
    elif stage == "reviewer":
        allow = set(_REVIEWER_TOOLS)
    else:
        allow = set(_FORMULATOR_TOOLS)

    global_disabled = set(get_setting("disabled_tools", []) or [])
    all_tools = set(BUILTIN_TOOL_DESCRIPTIONS.keys())
    relevant = allow - global_disabled
    disabled = (all_tools - allow) | global_disabled
    return relevant, disabled


# ── Agent run ───────────────────────────────────────────────────────────────
async def _run_agent(
    *, system: str, user: str, chat_url: str, model: str, headers: Dict,
    owner: Optional[str], workspace: Optional[str], relevant: Set[str], disabled: Set[str],
    max_rounds: int,
    grace_task: str = "Summarize what you accomplished and what's still pending. Be concise.",
) -> Tuple[str, Optional[Dict]]:
    """Drive stream_agent_loop to completion, collecting the final text.

    Mirrors TaskScheduler._run_agent_loop: same event parsing + grace-summary
    fallback so a rounds-exhausted run still yields something.

    Returns ``(text, usage)`` where usage is the loop's final token metrics
    (``{"tokens_in": int, "tokens_out": int}``) or None if no metrics event
    arrived (the grace-summary call is not counted — no usage is reported).
    """
    from src.agent_loop import stream_agent_loop

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    full_text = ""
    tool_results: List[str] = []
    usage: Optional[Dict] = None

    async with _model_sem:
        async for event_str in stream_agent_loop(
            endpoint_url=chat_url,
            model=model,
            messages=messages,
            headers=headers,
            owner=owner,
            disabled_tools=disabled or None,
            relevant_tools=relevant,
            # No forced tool: the harness (not the model) moves the ticket and
            # creates follow-ups. Forcing a tool here made the reviewer emit an
            # empty response instead of its VERDICT text.
            forced_tools=None,
            workspace=workspace,
            max_rounds=max_rounds,
            workload="background",
        ):
            if event_str.startswith("data: ") and not event_str.startswith("data: [DONE]"):
                try:
                    data = json.loads(event_str[6:])
                    if "delta" in data:
                        if data.get("thinking"):
                            continue
                        full_text += data["delta"]
                    elif data.get("type") == "tool_output":
                        ts = data.get("stdout") or data.get("output") or data.get("result") or ""
                        if isinstance(ts, str) and ts.strip():
                            tool_results.append(f"[{data.get('tool', '?')}] {ts[:500]}")
                    elif data.get("type") == "metrics":
                        md = data.get("data") or {}
                        try:
                            usage = {"tokens_in": int(md.get("input_tokens") or 0),
                                     "tokens_out": int(md.get("output_tokens") or 0)}
                        except (TypeError, ValueError):
                            usage = None
                except (json.JSONDecodeError, KeyError):
                    pass

    if not full_text.strip():
        try:
            from src.task_endpoint import task_llm_call_async
            grace = "You ran out of steps. "
            grace += (
                "Here's what your tools returned:\n" + "\n".join(tool_results[-5:])
                if tool_results else "No tool results were captured."
            )
            grace += "\n\n" + grace_task
            full_text = await task_llm_call_async(
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": grace},
                ],
                fallback_url=chat_url,
                fallback_model=model,
                fallback_headers=headers,
                owner=owner or None,
                timeout=30,
            ) or ""
            full_text = full_text.strip()
        except Exception as e:
            logger.warning("ticket_pipeline: grace summary failed: %s", e)
            if tool_results:
                full_text = "\n".join(tool_results[-5:])

    return full_text or "(no output)", usage


# ── Small text utilities ─────────────────────────────────────────────────────
def _short(text: str, max_lines: int = 6, max_chars: int = 600) -> str:
    """Trim model output to a compact, comment-sized snippet."""
    text = (text or "").strip()
    if not text:
        return ""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    snippet = "\n".join(lines[:max_lines])
    if len(snippet) > max_chars:
        snippet = snippet[:max_chars].rstrip() + "…"
    return snippet


_COMMENT_MAX_CHARS = 15000   # runaway guard only — not a display trim


def _full(text: str) -> str:
    """Full agent output for a ticket comment, capped only against runaways.

    Stage comments used to go through _short(), which cut the agent's
    reasoning mid-sentence after 6 lines. The comment is the ONLY place this
    output exists, so store it whole; the board UI collapses long comments
    behind a "Show more" toggle instead.
    """
    text = (text or "").strip()
    if len(text) > _COMMENT_MAX_CHARS:
        text = text[:_COMMENT_MAX_CHARS].rstrip() + "\n… [truncated]"
    return text


# Line-anchored so a stray "…change verdict: pass once fixed" in prose can't flip
# a FAIL to PASS. The reviewer preamble puts "VERDICT: …" on its own line.
_VERDICT_RE = re.compile(r"^\s*verdict\s*[:\-]\s*(pass|fail|changes|respec)", re.I | re.M)
_EXTRA_RE = re.compile(r"^\s*extra\s*[:\-]\s*(.+?)\s*$", re.I | re.M)

# Markers of a non-answer: _run_agent's placeholder, or the LLM core's canned
# "empty response" string that a model returns when it produces no text at all.
_EMPTY_MARKERS = ("(no output)", "the model returned an empty response")


def _looks_empty(text: str) -> bool:
    """True if the model produced no usable content (blank or a canned error)."""
    t = (text or "").strip().lower()
    return (not t) or any(t.startswith(m) for m in _EMPTY_MARKERS)


def _parse_verdict(text: str) -> Tuple[str, List[str]]:
    matches = _VERDICT_RE.findall(text or "")
    verdict = matches[-1].upper() if matches else "CHANGES"  # ambiguous => never auto-PASS
    extras = [m.strip() for m in _EXTRA_RE.findall(text or "") if m.strip()]
    # De-dupe, cap to a sane number
    seen, uniq = set(), []
    for e in extras:
        k = e.lower()
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    return verdict, uniq[:5]


def _review_feedback(text: str) -> str:
    """Coder-bound feedback: the full reviewer notes minus VERDICT/EXTRA control lines.

    A head-cut via _short() would keep only the FIRST lines — but the reviewer
    puts its REQUIRED CHANGES list at the END, right before the verdict, so
    the coder would get generic notes and lose the actual fix list.

    No display trim here: this text is the next stage's ONLY view of the
    review (and the bounce comment's body), so a 1500-char cap cut the fix
    list mid-sentence. Guard only against runaways, tail-first — the end
    (REQUIRED CHANGES / SPEC PROBLEMS) is the part the next stage needs.
    """
    lines = [ln for ln in (text or "").splitlines()
             if not _VERDICT_RE.match(ln) and not _EXTRA_RE.match(ln)]
    out = "\n".join(lines).strip()
    if len(out) > _COMMENT_MAX_CHARS:
        out = "[… start truncated]\n" + out[-_COMMENT_MAX_CHARS:].lstrip()
    return out


_VERDICT_WORD_RE = re.compile(r"\b(pass|fail|changes|respec)\b", re.I)


async def _extract_verdict(ticket_id: str, owner: Optional[str], review_text: str) -> Optional[str]:
    """Second-chance verdict: ask the reviewer model to classify its own review.

    Small local models often review correctly but forget the required
    ``VERDICT:`` line (or return only a tool call). Rather than read that as
    CHANGES and loop the coder, ask once — tersely — for a single-word verdict.
    Returns 'PASS'|'FAIL'|'CHANGES' or None if the model still gives nothing.
    """
    resolved = _resolve_stage("reviewer", owner)
    if not resolved:
        return None
    chat_url, model, headers = resolved
    snap = _ticket_snapshot(ticket_id, owner) or {}
    spec = (snap.get("description") or "").strip()
    review = (review_text or "").strip()
    if _looks_empty(review):
        review = "(the reviewer produced no written notes)"
    # Tail-cut the review, not head-cut: the reviewer's conclusion (NOT MET
    # lines, REQUIRED CHANGES/SPEC PROBLEMS) sits at the END of its notes.
    if len(review) > 4000:
        review = "[… start truncated]\n" + review[-4000:].lstrip()
    prompt = (
        "Grade whether a coding task was correctly implemented.\n\n"
        f"SPECIFICATION:\n{spec[:3000]}\n\n"
        f"REVIEWER NOTES:\n{review}\n\n"
        "Answer with EXACTLY ONE WORD on a single line — one of: PASS, FAIL, CHANGES, RESPEC.\n"
        "PASS = spec fully and correctly implemented. FAIL = not implemented or broken. "
        "CHANGES = mostly done but needs fixes. RESPEC = the specification itself is unusable "
        "(no verifiable criteria / not an implementable spec). Output only the word."
    )
    try:
        from src.task_endpoint import task_llm_call_async
        out = await task_llm_call_async(
            messages=[{"role": "user", "content": prompt}],
            fallback_url=chat_url, fallback_model=model, fallback_headers=headers,
            owner=owner or None, timeout=30,
        ) or ""
    except Exception as e:
        logger.warning("ticket_pipeline: verdict extraction failed: %s", e)
        return None
    m = _VERDICT_WORD_RE.search(out or "")
    return m.group(1).upper() if m else None


# ── Stage resolution ─────────────────────────────────────────────────────────
def _resolve_stage(stage: str, owner: Optional[str]) -> Optional[Tuple[str, str, Dict]]:
    """(chat_url, model, headers) for a stage's configured model, or None."""
    from src.endpoint_resolver import resolve_endpoint_by_id
    cfg = get_stage_config(stage)
    return resolve_endpoint_by_id((cfg.get("endpoint_id") or "").strip(),
                                  (cfg.get("model") or "").strip() or None,
                                  owner)


# ── Child ticket creation (reviewer EXTRA ideas) ─────────────────────────────
def _create_child_ticket(owner: Optional[str], title: str,
                         parent_title: str = "", parent_id: Optional[str] = None,
                         group_name: Optional[str] = None) -> str:
    """Create a follow-up ticket in New (source=agent), linked to its origin ticket.

    The child is deliberately NOT enrolled in the pipeline. Reviewer extras
    used to auto-run through the full three-stage pipeline (up to 5 per review,
    two depth levels deep) — a single ticket could fan out into dozens of
    model runs and burn the whole usage budget. Every extra idea now waits in
    New until the user approves it via "Assign to AI"."""
    from core.database import SessionLocal, Ticket
    from sqlalchemy import func as _func
    from routes.ticket_routes import _log_event
    db = SessionLocal()
    try:
        cnt = db.query(_func.count(Ticket.id)).filter(Ticket.status == "New")
        if owner is not None:
            cnt = cnt.filter(Ticket.owner == owner)
        position = cnt.scalar() or 0
        cid = str(uuid.uuid4())
        # The child's Formulator sees only title+description — carry the full
        # idea text and the parent context over, not just a boilerplate line.
        desc = "Follow-up proposed by the Reviewer (out of scope of the original ticket"
        desc += f" '{parent_title}'" if parent_title else ""
        desc += f").\nIdea: {title}"
        t = Ticket(
            id=cid, owner=owner, title=title[:200] or "Follow-up",
            description=desc,
            status="New", position=position, source="agent", pipeline_state=None,
            parent_id=parent_id,
            # Follow-ups stay in the parent's project group (same workspace folder).
            group_name=group_name,
        )
        db.add(t)
        _log_event(db, cid, "created", "Reviewer", to_value="New")
        if parent_id:
            _log_event(db, cid, "linked", "Reviewer", field="parent", to_value=parent_id)
            _log_event(db, parent_id, "linked", "Reviewer", field="child", to_value=cid)
        db.commit()
        return cid
    finally:
        db.close()


# ── The stages ───────────────────────────────────────────────────────────────
async def _run_stage(stage: str, ticket_id: str, owner: Optional[str],
                     feedback: Optional[str] = None) -> Tuple[str, Optional[Dict]]:
    """Run one stage's agent. Returns (text, token usage). Caller handles routing.

    Raises RuntimeError('__disabled__') / RuntimeError('__misconfig__:<msg>') for
    the caller to park/skip gracefully.
    """
    cfg = get_stage_config(stage)
    name = cfg.get("name") or stage.capitalize()
    if not cfg.get("enabled"):
        raise RuntimeError("__disabled__")

    resolved = _resolve_stage(stage, owner)
    if not resolved:
        raise RuntimeError(f"__misconfig__:Model for '{name}' is not configured or is disabled.")
    chat_url, model, headers = resolved

    snap = _ticket_snapshot(ticket_id, owner)
    if not snap:
        raise RuntimeError("__misconfig__:Ticket not found.")

    # Coder/reviewer require the workspace; the formulator gets it too (its
    # tools are read-only) so the spec can cite real paths and symbols instead
    # of guessed ones — but optionally: a blind rewrite still beats none.
    # A grouped ticket narrows the workspace to the group's project subfolder.
    from src.tool_execution import vet_workspace
    workspace = vet_workspace(_coder_workspace())
    if workspace and snap.get("group"):
        workspace = _group_workspace(workspace, owner, snap["group"])
        if not workspace:
            raise RuntimeError(f"__misconfig__:The workspace folder for group '{snap['group']}' is "
                               "invalid — it must be a usable folder inside the coder workspace.")
    if stage in ("coder", "reviewer") and not workspace:
        raise RuntimeError("__misconfig__:The Coder workspace directory is not set or is invalid.")

    system = CORE_PREAMBLE[stage] + ("\n\n" + cfg["system_prompt"].strip() if cfg.get("system_prompt") else "")
    user = _build_user_message(stage, snap, workspace, feedback)
    relevant, disabled = _compute_tools(stage)

    # Settings override for the round cap (0/empty = stage default).
    try:
        max_rounds = int(cfg.get("max_rounds") or 0)
    except (TypeError, ValueError):
        max_rounds = 0
    if max_rounds <= 0:
        max_rounds = _STAGE_MAX_ROUNDS.get(stage, 15)

    logger.info("ticket_pipeline: running %s on ticket %s (model=%s, max_rounds=%d)",
                stage, ticket_id[:8], model, max_rounds)
    return await _run_agent(
        system=system, user=user, chat_url=chat_url, model=model, headers=headers,
        owner=owner, workspace=workspace, relevant=relevant, disabled=disabled,
        max_rounds=max_rounds,
        grace_task=_GRACE_TASK.get(stage, "Summarize what you accomplished and what's still pending. Be concise."),
    )


# ── Orchestration ────────────────────────────────────────────────────────────
async def _drive(ticket_id: str, owner: Optional[str]) -> None:
    """Run the state machine for one ticket until it terminates."""
    state = _get_state(ticket_id, owner)
    stage = state.get("stage") or "formulator"
    feedback = state.get("feedback")
    coder_empty_runs = 0

    while stage:
        _update_state(ticket_id, owner, status="running", stage=stage)
        cfg = get_stage_config(stage)
        name = cfg.get("name") or stage.capitalize()

        # The Coder claims the ticket into the Working column while it implements
        # (from New/Ready on first run, or from Ready on a reviewer bounce-back).
        if stage == "coder" and cfg.get("enabled"):
            _move(ticket_id, owner, "Working", name)

        try:
            result = await _run_stage(stage, ticket_id, owner, feedback=feedback)
        except RuntimeError as e:
            msg = str(e)
            if msg == "__disabled__":
                # Skip a deliberately disabled stage (advance to the next column).
                _post_comment(ticket_id, "System", f"⏭️ Stage '{name}' is disabled – skipped.")
                stage = _skip_stage(ticket_id, owner, stage)
                feedback = None
                continue
            if msg.startswith("__misconfig__:"):
                _post_comment(ticket_id, "System", f"⚠️ {msg.split(':', 1)[1]} — pipeline paused.")
                _update_state(ticket_id, owner, status="error")
                return
            raise

        # Tests may stub _run_stage with bare text; real runs return (text, usage).
        text, usage = result if isinstance(result, tuple) else (result, None)
        # Count every run against the ticket total — including empty/failed ones,
        # whose input tokens were billed all the same.
        _add_tokens(ticket_id, owner, usage)
        meta = {"stage": stage, **usage} if usage else None

        # Stage succeeded — route by stage.
        if stage == "formulator":
            spec = text.strip()
            # Only replace the description with a plausible spec — a canned
            # empty-response marker or a few stray words must not destroy the
            # original ticket text (it is the coder's ONLY task source).
            if not _looks_empty(spec) and len(spec) >= 40:
                _set_description(ticket_id, owner, spec, name)
                _post_comment(ticket_id, name, "✎ Ticket reformulated (core task unchanged). → Ready\n" + _full(spec), meta=meta)
            else:
                _post_comment(ticket_id, name, "⚠️ The Formulator returned no usable spec — keeping the original description. → Ready", meta=meta)
            _move(ticket_id, owner, "Ready", name)
            feedback = None
            _update_state(ticket_id, owner, feedback=None)
            stage = "coder"

        elif stage == "coder":
            # An empty response (blank or the LLM core's canned "empty
            # response" string) means NOTHING was implemented — the run died
            # instantly (endpoint hiccup / rate-limit burst right after the
            # previous stage). Advancing anyway sent the reviewer chasing an
            # empty git diff and burned the review budget on no-ops. Retry
            # with a backoff instead; if it stays empty, park the ticket.
            if _looks_empty(text):
                coder_empty_runs += 1
                if coder_empty_runs <= CODER_EMPTY_RETRIES:
                    _post_comment(ticket_id, name,
                                  f"⚠️ The Coder model returned no output — retrying in "
                                  f"{CODER_EMPTY_BACKOFF_S:.0f}s (attempt {coder_empty_runs}/{CODER_EMPTY_RETRIES}).",
                                  meta=meta)
                    await asyncio.sleep(CODER_EMPTY_BACKOFF_S)
                    continue  # stage stays "coder"; reviewer feedback is preserved
                _post_comment(ticket_id, name,
                              f"⚠️ The Coder model returned no output after {CODER_EMPTY_RETRIES + 1} attempts — "
                              "nothing was implemented. Pipeline paused; ticket moved back to Ready. "
                              "Check the Coder model/endpoint (Settings → Ticket AI Agents), then re-assign to AI.",
                              meta=meta)
                _move(ticket_id, owner, "Ready", name)
                _update_state(ticket_id, owner, status="error", stage=None)
                return
            coder_empty_runs = 0
            _post_comment(ticket_id, name, "🛠️ Implementation in the workspace complete. → Reviewable\n" + _full(text), meta=meta)
            _move(ticket_id, owner, "Reviewable", name)
            feedback = None
            _update_state(ticket_id, owner, feedback=None)
            stage = "reviewer"

        elif stage == "reviewer":
            # If the reviewer didn't emit a VERDICT line, give it one terse
            # second chance to classify (small models often forget the format).
            # Only if THAT also fails do we park — never loop the coder on a
            # reviewer that simply can't produce a verdict.
            if not _VERDICT_RE.search(text or ""):
                extracted = await _extract_verdict(ticket_id, owner, text)
                if extracted:
                    base = "" if _looks_empty(text) else text.strip() + "\n\n"
                    text = base + "VERDICT: " + extracted
                else:
                    _post_comment(
                        ticket_id, name,
                        "⚠️ The reviewer model did not return a usable VERDICT. Pipeline paused in Reviewable.\n"
                        "Tip: pick a more reliable/larger model for the reviewer (e.g. a qwen3 model), "
                        "or increase num_ctx on the Ollama server.",
                        meta=meta,
                    )
                    _update_state(ticket_id, owner, status="error", stage=None)
                    stage = None
                    continue
            verdict, extras = _parse_verdict(text)
            # File child tickets for extra ideas — they NEVER run automatically;
            # the user reviews each one and starts it via "Assign to AI".
            parent_snap = (_ticket_snapshot(ticket_id, owner) or {}) if extras else {}
            parent_title = parent_snap.get("title", "")
            for extra in extras:
                _create_child_ticket(owner, extra,
                                     parent_title=parent_title, parent_id=ticket_id,
                                     group_name=parent_snap.get("group"))
                _post_comment(ticket_id, name,
                              f"➕ Extra idea → new ticket in New (assign it to the AI manually to run it): {extra}")

            if verdict == "PASS":
                _post_comment(ticket_id, name, "✅ Review passed – specification met. → Done\n" + _full(text), meta=meta)
                _move(ticket_id, owner, "Done", name)
                _update_state(ticket_id, owner, status="done", stage=None)
                stage = None
            elif verdict == "RESPEC":
                # The spec itself is unusable — no coder retry can fix that.
                # Bounce to the Formulator (bounded) with the reviewer's notes,
                # and give the fresh spec a full set of coder attempts.
                respecs = int(state.get("spec_retries") or 0)
                if respecs >= MAX_SPEC_RETRIES:
                    _post_comment(ticket_id, name,
                                  f"🚧 Review 'RESPEC' after {respecs} re-spec(s) – the specification is still "
                                  "unusable; please check manually. (stays in Reviewable)\n" + _full(text),
                                  meta=meta)
                    _update_state(ticket_id, owner, status="error")
                    stage = None
                else:
                    feedback = _review_feedback(text) or _short(text, max_lines=8, max_chars=1000)
                    _post_comment(ticket_id, name,
                                  f"📝 Review 'RESPEC' – the specification is unusable; back to the Formulator "
                                  f"(re-spec {respecs + 1}/{MAX_SPEC_RETRIES}). → New\n" + _full(feedback),
                                  meta=meta)
                    _move(ticket_id, owner, "New", name)
                    state = _update_state(ticket_id, owner, spec_retries=respecs + 1,
                                          coder_retries=0, feedback=feedback)
                    stage = "formulator"
            else:
                retries = int(state.get("coder_retries") or 0)
                if retries >= MAX_CODER_RETRIES:
                    _post_comment(ticket_id, name, f"🚧 Review '{verdict}' after {retries} revisions – please check manually. (stays in Reviewable)\n" + _full(text), meta=meta)
                    _update_state(ticket_id, owner, status="error")
                    stage = None
                else:
                    feedback = _review_feedback(text) or _short(text, max_lines=8, max_chars=1000)
                    _post_comment(ticket_id, name, f"🔁 Review '{verdict}' – back to the Coder (attempt {retries + 1}/{MAX_CODER_RETRIES}). → Ready\n" + _full(feedback), meta=meta)
                    _move(ticket_id, owner, "Ready", name)
                    state = _update_state(ticket_id, owner, coder_retries=retries + 1, feedback=feedback)
                    stage = "coder"
        else:
            stage = None

    if _get_state(ticket_id, owner).get("status") == "running":
        _update_state(ticket_id, owner, status="idle")


def _skip_stage(ticket_id: str, owner: Optional[str], stage: str) -> Optional[str]:
    """Advance the ticket past a disabled stage and return the next stage name."""
    if stage == "formulator":
        _move(ticket_id, owner, "Ready", "System")
        return "coder"
    if stage == "coder":
        _move(ticket_id, owner, "Reviewable", "System")
        return "reviewer"
    # reviewer disabled -> nothing left to do
    _move(ticket_id, owner, "Done", "System")
    _update_state(ticket_id, owner, status="done", stage=None)
    return None


async def _run_pipeline(ticket_id: str, owner: Optional[str]) -> None:
    """Claim the ticket and drive it through the pipeline (one at a time)."""
    async with _active_lock:
        if ticket_id in _active:
            logger.info("ticket_pipeline: %s already in flight, skipping duplicate", ticket_id[:8])
            return
        _active.add(ticket_id)
        task = asyncio.current_task()
        if task is not None:
            _pipeline_tasks[ticket_id] = task
    try:
        # stop() may have raced the spawn (requested before this task ever ran) —
        # honour it instead of resurrecting a pipeline the user just stopped.
        if _get_state(ticket_id, owner).get("status") == "stopped":
            return
        await _drive(ticket_id, owner)
    except asyncio.CancelledError:
        # Deliberate stop via stop() — record it and end the task cleanly.
        logger.info("ticket_pipeline: %s stopped by user", ticket_id[:8])
        _post_comment(ticket_id, "System", "⏹️ AI pipeline stopped by user.")
        _update_state(ticket_id, owner, status="stopped", stage=None, feedback=None)
    except Exception as e:
        logger.exception("ticket_pipeline: unhandled error for %s", ticket_id)
        _post_comment(ticket_id, "System", f"⚠️ Pipeline error: {str(e)[:200]} — paused.")
        _update_state(ticket_id, owner, status="error")
    finally:
        async with _active_lock:
            _active.discard(ticket_id)
            _pipeline_tasks.pop(ticket_id, None)


# ── Public API ───────────────────────────────────────────────────────────────
def is_active(ticket_id: str) -> bool:
    """True if a pipeline stage is currently in flight for this ticket (in-memory).

    This is the authoritative "busy" signal — unlike a persisted
    ``pipeline_state.status == 'running'`` it can't get stuck after a crash/
    restart (``_active`` starts empty), so a stale run never permanently blocks
    re-assignment.
    """
    return ticket_id in _active


def missing_config() -> List[str]:
    """Return human-readable blockers that prevent starting the pipeline.

    A DISABLED stage is not a blocker — the pipeline skips it (`_skip_stage`),
    so e.g. a coder-only setup is perfectly runnable. A stage blocks only when
    it is enabled but unusable: no endpoint, or the coder without a workspace.
    All stages disabled means there is nothing to run — that IS a blocker."""
    blockers = []
    any_enabled = False
    for stage in STAGES:
        cfg = get_stage_config(stage)
        name = cfg.get("name") or stage.capitalize()
        if not cfg.get("enabled"):
            continue
        any_enabled = True
        if not (cfg.get("endpoint_id") or "").strip():
            blockers.append(name)
        elif stage == "coder" and not _coder_workspace():
            blockers.append(f"{name} (Workspace)")
    if not any_enabled:
        blockers.append("all stages disabled — enable at least one")
    return blockers


async def stop(ticket_id: str, owner: Optional[str]) -> bool:
    """Stop the AI pipeline for a ticket. Returns True if anything was stopped.

    Cancels the in-flight asyncio task (the CancelledError handler in
    _run_pipeline records the stop). If no task is in flight but the persisted
    state still says queued/running (e.g. stale after a restart), just mark the
    state stopped so the ticket unlocks for re-assignment.
    """
    async with _active_lock:
        task = _pipeline_tasks.get(ticket_id)
    if task is not None and not task.done():
        task.cancel()
        return True
    state = _get_state(ticket_id, owner)
    if state.get("status") in ("queued", "running"):
        _update_state(ticket_id, owner, status="stopped", stage=None, feedback=None)
        _post_comment(ticket_id, "System", "⏹️ AI pipeline stopped.")
        return True
    return False


async def enroll_and_start(ticket_id: str, owner: Optional[str]) -> bool:
    """Enrol a New ticket into the pipeline and kick off the Formulator in the background.

    Returns False if the concurrency cap is hit (caller maps to HTTP 429).
    """
    if len(_active) >= MAX_ACTIVE_PIPELINES:
        logger.warning("ticket_pipeline: active-pipeline cap (%d) reached; rejecting %s",
                       MAX_ACTIVE_PIPELINES, ticket_id[:8])
        return False
    _update_state(
        ticket_id, owner,
        enrolled=True, stage="formulator",
        status="queued", coder_retries=0, spec_retries=0, feedback=None,
    )
    _spawn(_run_pipeline(ticket_id, owner))
    return True
