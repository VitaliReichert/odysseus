"""Kanban board ticket routes.

REST surface under /api/tickets, mirroring routes/note_routes.py conventions:
a setup_ticket_routes(...) factory returns an APIRouter, every handler takes
`request: Request` and resolves the owner via require_user, DB sessions are
opened/closed manually per handler, and ownership violations return 404 (not
403) to avoid leaking existence.

Tickets move across five fixed columns (New/Ready/Working/Reviewable/Done).
Every meaningful change (creation, column move, field edit, comment) is recorded
as an immutable TicketEvent so the full history of a ticket is always available.
"""

import json
import uuid
import logging
from typing import Dict, Any, Optional, List

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func

from core.database import SessionLocal, Ticket, TicketComment, TicketEvent, TICKET_STATUSES
from src.auth_helpers import require_user

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class TicketCreate(BaseModel):
    title: str = ""
    description: Optional[str] = None
    status: Optional[str] = None            # defaults to "New" when omitted
    priority: Optional[str] = None
    assignee: Optional[str] = None
    labels: Optional[list] = None
    source: str = "user"
    session_id: Optional[str] = None


class TicketUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    assignee: Optional[str] = None
    labels: Optional[list] = None
    agent_session_id: Optional[str] = None


class MoveRequest(BaseModel):
    status: Optional[str] = None            # target column; None keeps current
    position: Optional[int] = None          # target index within the column


class ReorderRequest(BaseModel):
    status: Optional[str] = None
    ids: List[str] = []


class CommentCreate(BaseModel):
    body: str
    author: Optional[str] = None


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

def _ticket_to_dict(t: Ticket, comment_count: Optional[int] = None) -> Dict[str, Any]:
    labels = None
    if t.labels:
        try:
            labels = json.loads(t.labels)
        except (json.JSONDecodeError, TypeError):
            labels = None
    pipeline_state = None
    raw_state = getattr(t, "pipeline_state", None)
    if raw_state:
        try:
            pipeline_state = json.loads(raw_state)
        except (json.JSONDecodeError, TypeError):
            pipeline_state = None
    d = {
        "id": t.id,
        "owner": t.owner,
        "title": t.title,
        "description": t.description,
        "status": t.status,
        "position": t.position or 0,
        "priority": t.priority,
        "assignee": t.assignee,
        "labels": labels,
        "source": t.source,
        "session_id": t.session_id,
        "agent_session_id": getattr(t, "agent_session_id", None),
        "pipeline_state": pipeline_state,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }
    if comment_count is not None:
        d["comment_count"] = comment_count
    return d


def _comment_to_dict(c: TicketComment) -> Dict[str, Any]:
    return {
        "id": c.id,
        "ticket_id": c.ticket_id,
        "author": c.author,
        "body": c.body,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _event_to_dict(e: TicketEvent) -> Dict[str, Any]:
    return {
        "id": e.id,
        "ticket_id": e.ticket_id,
        "event_type": e.event_type,
        "field": e.field,
        "from_value": e.from_value,
        "to_value": e.to_value,
        "actor": e.actor,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }


def _log_event(db, ticket_id: str, event_type: str, actor: Optional[str],
               field: Optional[str] = None, from_value: Optional[str] = None,
               to_value: Optional[str] = None) -> None:
    """Append a history row. Caller is responsible for db.commit()."""
    db.add(TicketEvent(
        id=str(uuid.uuid4()),
        ticket_id=ticket_id,
        event_type=event_type,
        field=field,
        from_value=from_value,
        to_value=to_value,
        actor=actor,
    ))


def _renumber_column(db, user: Optional[str], status: str, exclude_id: Optional[str] = None) -> List[Ticket]:
    """Return the column's tickets ordered, with positions renumbered 0..n."""
    q = db.query(Ticket).filter(Ticket.status == status)
    if user is not None:
        q = q.filter(Ticket.owner == user)
    if exclude_id is not None:
        q = q.filter(Ticket.id != exclude_id)
    rows = q.order_by(Ticket.position.asc(), Ticket.updated_at.asc()).all()
    for i, row in enumerate(rows):
        row.position = i
    return rows


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------

def setup_ticket_routes(task_scheduler=None, upload_handler=None):
    router = APIRouter(prefix="/api/tickets", tags=["tickets"])

    def _owner(request: Request) -> Optional[str]:
        # require_user fails closed (401) when auth is configured; documented
        # single-user / anonymous modes resolve to "" -> normalized to None.
        return require_user(request) or None

    def _get_owned(db, ticket_id: str, user: Optional[str]) -> Ticket:
        t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
        if not t:
            raise HTTPException(404, "Ticket not found")
        if user is not None and t.owner != user:
            raise HTTPException(404, "Ticket not found")
        return t

    @router.get("")
    def list_tickets(request: Request, status: Optional[str] = None):
        user = _owner(request)
        db = SessionLocal()
        try:
            q = db.query(Ticket)
            if user is not None:
                q = q.filter(Ticket.owner == user)
            if status:
                q = q.filter(Ticket.status == status)
            tickets = q.order_by(Ticket.position.asc(), Ticket.updated_at.desc()).all()
            # One grouped query for comment counts (avoids N+1).
            counts = dict(
                db.query(TicketComment.ticket_id, func.count(TicketComment.id))
                .group_by(TicketComment.ticket_id)
                .all()
            )
            return {
                "tickets": [_ticket_to_dict(t, comment_count=counts.get(t.id, 0)) for t in tickets],
                "statuses": TICKET_STATUSES,
            }
        finally:
            db.close()

    @router.post("")
    def create_ticket(request: Request, body: TicketCreate):
        user = _owner(request)
        status = body.status if body.status in TICKET_STATUSES else "New"
        db = SessionLocal()
        try:
            # New tickets land at the bottom of their column.
            existing = db.query(func.count(Ticket.id)).filter(Ticket.status == status)
            if user is not None:
                existing = existing.filter(Ticket.owner == user)
            position = existing.scalar() or 0
            ticket = Ticket(
                id=str(uuid.uuid4()),
                owner=user,
                title=body.title or "Untitled",
                description=body.description,
                status=status,
                position=position,
                priority=body.priority,
                assignee=body.assignee,
                labels=json.dumps(body.labels) if body.labels is not None else None,
                source=body.source or "user",
                session_id=body.session_id,
            )
            db.add(ticket)
            _log_event(db, ticket.id, "created", user, to_value=status)
            db.commit()
            db.refresh(ticket)
            return _ticket_to_dict(ticket, comment_count=0)
        finally:
            db.close()

    @router.get("/{ticket_id}")
    def get_ticket(request: Request, ticket_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)
            comments = (
                db.query(TicketComment)
                .filter(TicketComment.ticket_id == ticket_id)
                .order_by(TicketComment.created_at.asc())
                .all()
            )
            events = (
                db.query(TicketEvent)
                .filter(TicketEvent.ticket_id == ticket_id)
                .order_by(TicketEvent.created_at.asc())
                .all()
            )
            data = _ticket_to_dict(t, comment_count=len(comments))
            data["comments"] = [_comment_to_dict(c) for c in comments]
            data["history"] = [_event_to_dict(e) for e in events]
            return data
        finally:
            db.close()

    @router.put("/{ticket_id}")
    def update_ticket(request: Request, ticket_id: str, body: TicketUpdate):
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)

            if body.title is not None and body.title != t.title:
                _log_event(db, t.id, "edited", user, field="title",
                           from_value=t.title, to_value=body.title)
                t.title = body.title
            if body.description is not None and body.description != t.description:
                _log_event(db, t.id, "edited", user, field="description")
                t.description = body.description
            if body.priority is not None and body.priority != t.priority:
                _log_event(db, t.id, "edited", user, field="priority",
                           from_value=t.priority, to_value=body.priority)
                t.priority = body.priority
            if body.assignee is not None and body.assignee != t.assignee:
                _log_event(db, t.id, "edited", user, field="assignee",
                           from_value=t.assignee, to_value=body.assignee)
                t.assignee = body.assignee
            if body.labels is not None:
                t.labels = json.dumps(body.labels)
            if body.agent_session_id is not None:
                t.agent_session_id = body.agent_session_id

            # Status changes through PUT are treated as a move to the end of the
            # target column (drag-and-drop uses the dedicated /move endpoint).
            if body.status is not None and body.status != t.status:
                if body.status not in TICKET_STATUSES:
                    raise HTTPException(400, f"Invalid status: {body.status}")
                old_status = t.status
                new_status = body.status
                siblings = _renumber_column(db, user, new_status, exclude_id=t.id)
                t.status = new_status
                t.position = len(siblings)
                _log_event(db, t.id, "moved", user, field="status",
                           from_value=old_status, to_value=new_status)
                _renumber_column(db, user, old_status, exclude_id=t.id)

            db.commit()
            db.refresh(t)
            return _ticket_to_dict(t)
        finally:
            db.close()

    @router.post("/{ticket_id}/move")
    def move_ticket(request: Request, ticket_id: str, body: MoveRequest):
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)
            old_status = t.status
            new_status = body.status if body.status is not None else old_status
            if new_status not in TICKET_STATUSES:
                raise HTTPException(400, f"Invalid status: {new_status}")

            siblings = _renumber_column(db, user, new_status, exclude_id=t.id)
            idx = body.position if body.position is not None else len(siblings)
            idx = max(0, min(idx, len(siblings)))
            siblings.insert(idx, t)
            for i, row in enumerate(siblings):
                row.position = i
            t.status = new_status

            if old_status != new_status:
                _log_event(db, t.id, "moved", user, field="status",
                           from_value=old_status, to_value=new_status)
                _renumber_column(db, user, old_status, exclude_id=t.id)

            db.commit()
            db.refresh(t)
            return _ticket_to_dict(t)
        finally:
            db.close()

    @router.post("/{ticket_id}/assign-ai")
    async def assign_ai(request: Request, ticket_id: str):
        """Hand a New ticket to the AI pipeline (Formulierer -> Coder -> Reviewer)."""
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)
            if t.status != "New":
                raise HTTPException(400, "Ein Ticket kann nur aus der Spalte 'New' an die KI übergeben werden.")
        finally:
            db.close()

        from src.ticket_pipeline import enroll_and_start, missing_config, is_active
        # In-memory "busy" check — a stale persisted 'running' after a restart
        # must not lock the ticket out of re-assignment forever.
        if is_active(ticket_id):
            raise HTTPException(409, "Dieses Ticket wird bereits von der KI bearbeitet.")
        missing = missing_config()
        if missing:
            raise HTTPException(400, "Nicht alle KI-Agenten sind eingerichtet (Settings → Ticket AI Agents): "
                                     + ", ".join(missing))
        ok = await enroll_and_start(ticket_id, user, depth=0)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": "Zu viele aktive KI-Pipelines. Bitte kurz warten und erneut versuchen."},
                status_code=429,
            )
        return JSONResponse({"ok": True, "stage": "formulator"}, status_code=202)

    @router.post("/reorder")
    def reorder_tickets(request: Request, body: ReorderRequest):
        user = _owner(request)
        db = SessionLocal()
        try:
            for i, tid in enumerate(body.ids):
                t = db.query(Ticket).filter(Ticket.id == tid).first()
                if not t:
                    continue
                if user is not None and t.owner != user:
                    continue
                t.position = i
                if body.status and t.status != body.status:
                    t.status = body.status
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    @router.delete("/{ticket_id}")
    def delete_ticket(request: Request, ticket_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)
            status = t.status
            db.delete(t)          # comments + events cascade (PRAGMA foreign_keys=ON)
            db.commit()
            _renumber_column(db, user, status)
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    # ------------------------------------------------------------------ comments

    @router.get("/{ticket_id}/comments")
    def list_comments(request: Request, ticket_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            _get_owned(db, ticket_id, user)
            comments = (
                db.query(TicketComment)
                .filter(TicketComment.ticket_id == ticket_id)
                .order_by(TicketComment.created_at.asc())
                .all()
            )
            return {"comments": [_comment_to_dict(c) for c in comments]}
        finally:
            db.close()

    @router.post("/{ticket_id}/comments")
    def add_comment(request: Request, ticket_id: str, body: CommentCreate):
        user = _owner(request)
        text = (body.body or "").strip()
        if not text:
            raise HTTPException(400, "Comment body is required")
        db = SessionLocal()
        try:
            _get_owned(db, ticket_id, user)
            author = body.author or user
            comment = TicketComment(
                id=str(uuid.uuid4()),
                ticket_id=ticket_id,
                author=author,
                body=text,
            )
            db.add(comment)
            _log_event(db, ticket_id, "commented", author)
            db.commit()
            db.refresh(comment)
            return _comment_to_dict(comment)
        finally:
            db.close()

    @router.delete("/{ticket_id}/comments/{comment_id}")
    def delete_comment(request: Request, ticket_id: str, comment_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            _get_owned(db, ticket_id, user)
            c = db.query(TicketComment).filter(
                TicketComment.id == comment_id,
                TicketComment.ticket_id == ticket_id,
            ).first()
            if not c:
                raise HTTPException(404, "Comment not found")
            db.delete(c)
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    # ------------------------------------------------------------------ history

    @router.get("/{ticket_id}/history")
    def ticket_history(request: Request, ticket_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            _get_owned(db, ticket_id, user)
            events = (
                db.query(TicketEvent)
                .filter(TicketEvent.ticket_id == ticket_id)
                .order_by(TicketEvent.created_at.asc())
                .all()
            )
            return {"history": [_event_to_dict(e) for e in events]}
        finally:
            db.close()

    return router
