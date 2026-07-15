"""AI ticket pipeline — the "Assign to AI" engine for the Kanban board.

Three role agents drive a ticket across the fixed columns
``New -> Ready -> Working -> Reviewable -> Done``:

- **Formulierer** rewrites a raw New ticket into a clear, implementation-ready
  spec (keeping the core task identical) and the ticket advances to Ready.
- **Coder** implements the spec inside a bound *workspace* directory using the
  file/shell tools, claiming the ticket into Working, then advancing it to
  Reviewable.
- **Reviewer** verifies that exactly the spec was implemented (adds nothing),
  spawns follow-up tickets for good extra ideas, and moves the ticket to Done
  (PASS) or back to Ready for a bounded coder retry (FAIL/CHANGES).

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
import re
import uuid
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

STAGES = ("formulator", "coder", "reviewer")

# Guards
MAX_DEPTH = 2               # reviewer-spawned child depth cap (grandchildren aren't auto-enrolled)
MAX_CODER_RETRIES = 2       # reviewer FAIL/CHANGES bounces to the coder at most this many times
MAX_ACTIVE_PIPELINES = 3    # soft cap on concurrent pipelines (Semaphore(1) still serialises model work)
_STAGE_MAX_ROUNDS = {"formulator": 20, "coder": 40, "reviewer": 25}

# Fixed, NON-editable core-task preamble prepended to each stage's editable
# system prompt. Encodes each role's invariant so the operator's prompt can only
# refine, never subvert, the role.
CORE_PREAMBLE = {
    "formulator": (
        "You are the Formulierer in an automated ticket pipeline. Rewrite the ticket below into a "
        "clear, unambiguous, implementation-ready specification for an AI coder. "
        "KEEP THE CORE TASK IDENTICAL — only make it clearer and more precise. Do NOT add scope, "
        "remove scope, or invent new requirements. Prefer short, concrete bullet points and explicit "
        "acceptance criteria. Do NOT move the ticket or change its status — the system does that "
        "automatically. Reply with the rewritten specification only (no preamble)."
    ),
    "coder": (
        "You are the Coder in an automated ticket pipeline. Implement EXACTLY the specification below "
        "inside the bound workspace directory, using the file and shell tools. Call get_workspace first. "
        "Do only what the spec says — add nothing extra. Where feasible, run the code / tests to verify "
        "your work. Stay inside the workspace. Do NOT move the ticket or change its status — the system "
        "handles column transitions. When finished, end your reply with a SHORT bullet-point summary "
        "(what you changed, what you verified)."
    ),
    "reviewer": (
        "You are the Reviewer in an automated ticket pipeline. Verify that EXACTLY the specification "
        "below was implemented in the workspace, and hunt for bugs. You must NOT add or implement any "
        "functionality — you only inspect, run, and test (use read/grep/bash/python; you have no write "
        "tools). If you find good EXTRA feature ideas that are OUT OF SCOPE, list them — they become "
        "separate tickets. Do NOT move the ticket or change its status.\n"
        "End your reply with, on their own lines:\n"
        "VERDICT: PASS   (spec fully & correctly implemented)\n"
        "   or  VERDICT: FAIL   (spec not met / bugs found)\n"
        "   or  VERDICT: CHANGES (close, but needs fixes)\n"
        "and one 'EXTRA: <short title>' line per proposed out-of-scope idea (omit if none)."
    ),
}

# Per-role tool allowlists (exact set exposed to the model). The coder set is
# assembled at runtime from TASK_DEFAULT_SHELL_TOOLS. The reviewer can run tests
# (bash/python) but deliberately has NO write_file/edit_file.
_FORMULATOR_TOOLS: Set[str] = {"manage_tickets", "read_file", "grep", "glob", "ls", "get_workspace"}
_REVIEWER_TOOLS: Set[str] = {"manage_tickets", "bash", "python", "read_file", "grep", "glob", "ls", "get_workspace"}


# ── Concurrency / idempotency (mirror TaskScheduler) ────────────────────────
_active: Set[str] = set()                 # ticket_ids with a stage in flight
_active_lock = asyncio.Lock()
_model_sem = asyncio.Semaphore(1)         # one model-backed run at a time
_bg_tasks: Set[asyncio.Task] = set()      # strong refs so tasks aren't GC'd mid-run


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
    return (get_stage_config("coder").get("workspace") or "").strip()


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


def _post_comment(ticket_id: str, author: str, body: str) -> None:
    """Append a ticket comment + history event (deterministic; never trusts the model)."""
    from core.database import SessionLocal, TicketComment
    from routes.ticket_routes import _log_event
    body = (body or "").strip()
    if not body:
        return
    db = SessionLocal()
    try:
        db.add(TicketComment(id=str(uuid.uuid4()), ticket_id=ticket_id, author=author, body=body))
        _log_event(db, ticket_id, "commented", author)
        db.commit()
    except Exception:
        logger.exception("ticket_pipeline: failed to post comment on %s", ticket_id)
    finally:
        db.close()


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
    if stage == "formulator":
        return f"# Ticket to reformulate\n\nTitle: {title}\n\nCurrent description:\n{desc}{_comments_block(snap)}"
    if stage == "coder":
        msg = (
            f"# Implement this ticket\n\nTitle: {title}\n\nSpecification:\n{desc}\n\n"
            f"Workspace directory (all your file/shell work happens here): {workspace}"
            f"{_comments_block(snap)}"
        )
        if feedback:
            msg += f"\n\nThe reviewer asked for these changes — address them:\n{feedback}"
        return msg
    # reviewer
    return (
        f"# Review this implementation\n\nTitle: {title}\n\nSpecification the coder had to implement:\n{desc}\n\n"
        f"Workspace directory to inspect/test: {workspace}{_comments_block(snap)}\n\n"
        "Verify the spec was met exactly, then give your VERDICT (and any EXTRA ideas)."
    )


def _compute_tools(stage: str) -> Tuple[Set[str], Set[str]]:
    """Return (relevant_tools_allowlist, disabled_tools_denylist) for a stage."""
    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
    from src.settings import get_setting
    from src.task_scheduler import TASK_DEFAULT_SHELL_TOOLS

    if stage == "coder":
        allow = set(TASK_DEFAULT_SHELL_TOOLS) | {"manage_tickets"}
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
) -> str:
    """Drive stream_agent_loop to completion, collecting the final text.

    Mirrors TaskScheduler._run_agent_loop: same event parsing + grace-summary
    fallback so a rounds-exhausted run still yields something.
    """
    from src.agent_loop import stream_agent_loop

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    full_text = ""
    tool_results: List[str] = []

    async with _model_sem:
        async for event_str in stream_agent_loop(
            endpoint_url=chat_url,
            model=model,
            messages=messages,
            headers=headers,
            owner=owner,
            disabled_tools=disabled or None,
            relevant_tools=relevant,
            forced_tools={"manage_tickets"},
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
            grace += "\n\nSummarize what you accomplished and what's still pending. Be concise."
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

    return full_text or "(no output)"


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


# Line-anchored so a stray "…change verdict: pass once fixed" in prose can't flip
# a FAIL to PASS. The reviewer preamble puts "VERDICT: …" on its own line.
_VERDICT_RE = re.compile(r"^\s*verdict\s*[:\-]\s*(pass|fail|changes)", re.I | re.M)
_EXTRA_RE = re.compile(r"^\s*extra\s*[:\-]\s*(.+?)\s*$", re.I | re.M)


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


# ── Stage resolution ─────────────────────────────────────────────────────────
def _resolve_stage(stage: str, owner: Optional[str]) -> Optional[Tuple[str, str, Dict]]:
    """(chat_url, model, headers) for a stage's configured model, or None."""
    from src.endpoint_resolver import resolve_endpoint_by_id
    cfg = get_stage_config(stage)
    return resolve_endpoint_by_id((cfg.get("endpoint_id") or "").strip(),
                                  (cfg.get("model") or "").strip() or None,
                                  owner)


# ── Child ticket creation (reviewer EXTRA ideas) ─────────────────────────────
def _create_child_ticket(owner: Optional[str], title: str, root_id: str, depth: int) -> Tuple[str, bool]:
    """Create a follow-up ticket in New (source=agent). Returns (id, enrolled)."""
    from core.database import SessionLocal, Ticket
    from sqlalchemy import func as _func
    from routes.ticket_routes import _log_event
    enroll = depth <= MAX_DEPTH
    db = SessionLocal()
    try:
        cnt = db.query(_func.count(Ticket.id)).filter(Ticket.status == "New")
        if owner is not None:
            cnt = cnt.filter(Ticket.owner == owner)
        position = cnt.scalar() or 0
        cid = str(uuid.uuid4())
        state = None
        if enroll:
            state = json.dumps({
                "enrolled": True, "stage": "formulator", "depth": depth,
                "root": root_id, "status": "queued", "coder_retries": 0,
            })
        t = Ticket(
            id=cid, owner=owner, title=title[:200] or "Follow-up",
            description="Vom Reviewer als Zusatz-Idee vorgeschlagen (out of scope des Ursprungstickets).",
            status="New", position=position, source="agent", pipeline_state=state,
        )
        db.add(t)
        _log_event(db, cid, "created", "Reviewer", to_value="New")
        db.commit()
        return cid, enroll
    finally:
        db.close()


# ── The stages ───────────────────────────────────────────────────────────────
async def _run_stage(stage: str, ticket_id: str, owner: Optional[str], feedback: Optional[str] = None) -> str:
    """Run one stage's agent. Returns the collected text. Caller handles routing.

    Raises RuntimeError('__disabled__') / RuntimeError('__misconfig__:<msg>') for
    the caller to park/skip gracefully.
    """
    cfg = get_stage_config(stage)
    name = cfg.get("name") or stage.capitalize()
    if not cfg.get("enabled"):
        raise RuntimeError("__disabled__")

    resolved = _resolve_stage(stage, owner)
    if not resolved:
        raise RuntimeError(f"__misconfig__:Modell für '{name}' ist nicht konfiguriert oder deaktiviert.")
    chat_url, model, headers = resolved

    workspace = None
    if stage in ("coder", "reviewer"):
        from src.tool_execution import vet_workspace
        workspace = vet_workspace(_coder_workspace())
        if not workspace:
            raise RuntimeError("__misconfig__:Coder-Arbeitsverzeichnis (Workspace) ist nicht gesetzt oder ungültig.")

    snap = _ticket_snapshot(ticket_id, owner)
    if not snap:
        raise RuntimeError("__misconfig__:Ticket nicht gefunden.")

    system = CORE_PREAMBLE[stage] + ("\n\n" + cfg["system_prompt"].strip() if cfg.get("system_prompt") else "")
    user = _build_user_message(stage, snap, workspace, feedback)
    relevant, disabled = _compute_tools(stage)

    logger.info("ticket_pipeline: running %s on ticket %s (model=%s)", stage, ticket_id[:8], model)
    return await _run_agent(
        system=system, user=user, chat_url=chat_url, model=model, headers=headers,
        owner=owner, workspace=workspace, relevant=relevant, disabled=disabled,
        max_rounds=_STAGE_MAX_ROUNDS.get(stage, 20),
    )


# ── Orchestration ────────────────────────────────────────────────────────────
async def _drive(ticket_id: str, owner: Optional[str]) -> None:
    """Run the state machine for one ticket until it terminates."""
    state = _get_state(ticket_id, owner)
    stage = state.get("stage") or "formulator"
    feedback = state.get("feedback")

    while stage:
        _update_state(ticket_id, owner, status="running", stage=stage)
        cfg = get_stage_config(stage)
        name = cfg.get("name") or stage.capitalize()

        # The Coder claims the ticket into the Working column while it implements
        # (from New/Ready on first run, or from Ready on a reviewer bounce-back).
        if stage == "coder" and cfg.get("enabled"):
            _move(ticket_id, owner, "Working", name)

        try:
            text = await _run_stage(stage, ticket_id, owner, feedback=feedback)
        except RuntimeError as e:
            msg = str(e)
            if msg == "__disabled__":
                # Skip a deliberately disabled stage (advance to the next column).
                _post_comment(ticket_id, "System", f"⏭️ Stufe '{name}' ist deaktiviert – übersprungen.")
                stage = _skip_stage(ticket_id, owner, stage)
                feedback = None
                continue
            if msg.startswith("__misconfig__:"):
                _post_comment(ticket_id, "System", f"⚠️ {msg.split(':', 1)[1]} — Pipeline pausiert.")
                _update_state(ticket_id, owner, status="error")
                return
            raise

        # Stage succeeded — route by stage.
        if stage == "formulator":
            spec = text.strip()
            if spec and spec != "(no output)":
                _set_description(ticket_id, owner, spec, name)
            _post_comment(ticket_id, name, "✎ Ticket neu formuliert (Kernaufgabe unverändert). → Ready\n" + _short(spec, max_lines=4))
            _move(ticket_id, owner, "Ready", name)
            feedback = None
            _update_state(ticket_id, owner, feedback=None)
            stage = "coder"

        elif stage == "coder":
            _post_comment(ticket_id, name, "🛠️ Umsetzung im Workspace abgeschlossen. → Reviewable\n" + _short(text))
            _move(ticket_id, owner, "Reviewable", name)
            feedback = None
            _update_state(ticket_id, owner, feedback=None)
            stage = "reviewer"

        elif stage == "reviewer":
            verdict, extras = _parse_verdict(text)
            root_id = state.get("root") or ticket_id
            depth = int(state.get("depth") or 0)
            # Spawn child tickets for extra ideas.
            for extra in extras:
                cid, enrolled = _create_child_ticket(owner, extra, root_id, depth + 1)
                if enrolled:
                    _post_comment(ticket_id, name, f"➕ Zusatz-Idee → neues Ticket in New (läuft automatisch): {extra}")
                    _spawn(_run_pipeline(cid, owner))
                else:
                    _post_comment(ticket_id, name, f"➕ Zusatz-Idee → neues Ticket in New (max. Tiefe erreicht, manuell zuweisen): {extra}")

            if verdict == "PASS":
                _post_comment(ticket_id, name, "✅ Review bestanden – Spezifikation erfüllt. → Done\n" + _short(text, max_lines=4))
                _move(ticket_id, owner, "Done", name)
                _update_state(ticket_id, owner, status="done", stage=None)
                stage = None
            else:
                retries = int(state.get("coder_retries") or 0)
                if retries >= MAX_CODER_RETRIES:
                    _post_comment(ticket_id, name, f"🚧 Review '{verdict}' nach {retries} Nachbesserungen – bitte manuell prüfen. (bleibt in Reviewable)\n" + _short(text, max_lines=4))
                    _update_state(ticket_id, owner, status="error")
                    stage = None
                else:
                    feedback = _short(text, max_lines=8, max_chars=1000)
                    _post_comment(ticket_id, name, f"🔁 Review '{verdict}' – zurück an den Coder (Versuch {retries + 1}/{MAX_CODER_RETRIES}). → Ready\n" + feedback)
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
    try:
        await _drive(ticket_id, owner)
    except Exception as e:
        logger.exception("ticket_pipeline: unhandled error for %s", ticket_id)
        _post_comment(ticket_id, "System", f"⚠️ Pipeline-Fehler: {str(e)[:200]} — pausiert.")
        _update_state(ticket_id, owner, status="error")
    finally:
        async with _active_lock:
            _active.discard(ticket_id)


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
    """Return human-readable names of stages that are not enabled+configured."""
    missing = []
    for stage in STAGES:
        cfg = get_stage_config(stage)
        name = cfg.get("name") or stage.capitalize()
        if not cfg.get("enabled") or not (cfg.get("endpoint_id") or "").strip():
            missing.append(name)
        elif stage == "coder" and not (cfg.get("workspace") or "").strip():
            missing.append(f"{name} (Workspace)")
    return missing


async def enroll_and_start(ticket_id: str, owner: Optional[str], depth: int = 0) -> bool:
    """Enrol a New ticket into the pipeline and kick off the Formulator in the background.

    Returns False if the concurrency cap is hit (caller maps to HTTP 429).
    """
    if len(_active) >= MAX_ACTIVE_PIPELINES:
        logger.warning("ticket_pipeline: active-pipeline cap (%d) reached; rejecting %s",
                       MAX_ACTIVE_PIPELINES, ticket_id[:8])
        return False
    _update_state(
        ticket_id, owner,
        enrolled=True, stage="formulator", depth=depth,
        root=(_get_state(ticket_id, owner).get("root") or ticket_id),
        status="queued", coder_retries=0, feedback=None,
    )
    _spawn(_run_pipeline(ticket_id, owner))
    return True
