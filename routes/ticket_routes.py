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
import os
import re
import uuid
import logging
from typing import Dict, Any, Optional, List

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import func

from core.database import (
    SessionLocal, Ticket, TicketAttachment, TicketComment, TicketEvent, TicketGroup,
    TICKET_STATUSES,
)
from src.auth_helpers import require_user
from src.ticket_attachment_storage import (
    delete_attachment_file,
    load_attachment_file,
    save_attachment_file,
)
from src.upload_limits import (
    TICKET_ATTACHMENT_ALLOWED_TYPES,
    TICKET_ATTACHMENT_MAX_BYTES,
    format_byte_limit,
)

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
    skills: Optional[list] = None           # skill names (Brain → Skills) for the AI pipeline
    source: str = "user"
    session_id: Optional[str] = None
    parent_id: Optional[str] = None         # ticket this one originated from
    group: Optional[str] = None             # group name; unknown names are auto-created


class TicketUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    assignee: Optional[str] = None
    labels: Optional[list] = None
    skills: Optional[list] = None           # skill names; [] clears the attachment
    agent_session_id: Optional[str] = None
    parent_id: Optional[str] = None         # set to "" to unlink
    group: Optional[str] = None             # group name; set to "" to ungroup


class GroupCreate(BaseModel):
    name: str
    workspace: Optional[str] = None         # absolute workspace root; "" = the configured coder workspace
    folder: Optional[str] = None            # subfolder of that root; defaults to a slug of the name
    color: Optional[str] = None
    description: Optional[str] = None
    skills: Optional[list] = None           # default skills for every ticket in the group


class GroupUpdate(BaseModel):
    name: Optional[str] = None              # renaming also renames it on all its tickets
    workspace: Optional[str] = None         # set to "" to fall back to the coder workspace
    folder: Optional[str] = None            # set to "" for "the workspace root itself"
    color: Optional[str] = None
    description: Optional[str] = None
    skills: Optional[list] = None           # default skills; [] clears them


class MoveRequest(BaseModel):
    status: Optional[str] = None            # target column; None keeps current
    position: Optional[int] = None          # target index within the column


class ReorderRequest(BaseModel):
    status: Optional[str] = None
    ids: List[str] = []


class CommentCreate(BaseModel):
    body: str
    author: Optional[str] = None


class ArchiveDoneRequest(BaseModel):
    group: Optional[str] = None   # None = all groups, "" = ungrouped only, name = that group


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

# Chip colors cycled through when a group is created without an explicit color.
_GROUP_COLORS = ["#8b5cf6", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#ec4899", "#14b8a6", "#6366f1"]


def slugify_folder(name: str) -> str:
    """Derive a safe workspace subfolder name from a group name."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", (name or "").strip().lower()).strip("-._")
    return slug or "project"


def safe_group_folder(folder: Optional[str]) -> Optional[str]:
    """Normalize a workspace-relative group folder; None if it can't be made safe.

    The pipeline joins this under the coder workspace, so it must stay relative
    and free of parent-directory escapes. Nested folders ("clients/acme") are
    allowed. Empty string is valid and means "the whole workspace".
    """
    f = (folder or "").strip().replace("\\", "/").strip("/")
    if not f:
        return ""
    parts = [p for p in f.split("/") if p not in ("", ".")]
    if any(p == ".." or p.startswith("~") for p in parts):
        return None
    # Windows drive letters ("C:") would make os.path.join discard the base.
    if any(":" in p for p in parts):
        return None
    return "/".join(parts)


def safe_group_workspace(workspace: Optional[str]) -> Optional[str]:
    """Normalize a group's own workspace ROOT; None if it can't be used.

    Unlike :func:`safe_group_folder` (relative, joined under the coder
    workspace) this is an absolute directory the group owns outright, so two
    groups can point at two unrelated checkouts. It must be an existing, real,
    non-sensitive directory — the same bar :func:`src.tool_execution.vet_workspace`
    applies before an agent is ever bound to it. Empty string is valid and
    means "use the configured coder workspace".
    """
    raw = (workspace or "").strip()
    if not raw:
        return ""
    from src.tool_execution import vet_workspace
    return vet_workspace(raw)


# Dependency/build dirs that are never sensible project folders; hidden dirs
# (".git", ".venv", …) are skipped by the leading-dot check.
_FOLDER_SCAN_SKIP = {"node_modules", "__pycache__", "venv", "dist", "build", "target"}


def list_workspace_folders(base: str, depth: int = 2, limit: int = 200) -> List[str]:
    """Existing subfolders of the coder workspace, as group-folder suggestions.

    Shallow scan (``depth`` levels, so nested folders like "clients/acme" show
    up too), skipping hidden and dependency/build dirs, capped at ``limit`` so
    a huge mounted workspace can't flood the response.
    """
    if not base or not os.path.isdir(base):
        return []
    out: List[str] = []

    def _scan(dir_path: str, rel: str, level: int) -> None:
        if level > depth or len(out) >= limit:
            return
        try:
            entries = sorted(os.scandir(dir_path), key=lambda e: e.name.lower())
        except OSError:
            return
        for entry in entries:
            if len(out) >= limit:
                return
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if entry.name.startswith(".") or entry.name in _FOLDER_SCAN_SKIP:
                continue
            rel_path = f"{rel}/{entry.name}" if rel else entry.name
            out.append(rel_path)
            _scan(entry.path, rel_path, level + 1)

    _scan(os.path.realpath(base), "", 1)
    return out


def _get_group(db, owner: Optional[str], name: str) -> Optional[TicketGroup]:
    """Look up a group by (owner, name), case-insensitively."""
    name = (name or "").strip()
    if not name:
        return None
    q = db.query(TicketGroup).filter(func.lower(TicketGroup.name) == name.lower())
    if owner is not None:
        q = q.filter(TicketGroup.owner == owner)
    return q.first()


def _ensure_group(db, owner: Optional[str], name: str,
                  folder: Optional[str] = None, color: Optional[str] = None,
                  description: Optional[str] = None,
                  workspace: Optional[str] = None) -> Optional[TicketGroup]:
    """Get the group by name or create it (folder defaults to a slug of the name).

    Returns None only for an unusable name/folder/workspace. Does NOT commit —
    callers batch it with their ticket writes.
    """
    name = (name or "").strip()
    if not name:
        return None
    g = _get_group(db, owner, name)
    if g:
        return g
    safe = safe_group_folder(folder if folder is not None else slugify_folder(name))
    if safe is None:
        return None
    safe_ws = safe_group_workspace(workspace)
    if safe_ws is None:
        return None
    count = db.query(func.count(TicketGroup.id)).scalar() or 0
    g = TicketGroup(
        id=str(uuid.uuid4()), owner=owner, name=name[:100], folder=safe,
        workspace=safe_ws or None,
        color=color or _GROUP_COLORS[count % len(_GROUP_COLORS)],
        description=description,
    )
    db.add(g)
    return g


def _group_to_dict(g: TicketGroup, ticket_count: Optional[int] = None) -> Dict[str, Any]:
    skills = None
    if getattr(g, "skills", None):
        try:
            skills = json.loads(g.skills)
        except (json.JSONDecodeError, TypeError):
            skills = None
    d = {
        "id": g.id,
        "name": g.name,
        "workspace": getattr(g, "workspace", None) or "",
        "folder": g.folder or "",
        "color": g.color,
        "description": g.description,
        "skills": skills,
        "created_at": g.created_at.isoformat() + "Z" if g.created_at else None,
    }
    if ticket_count is not None:
        d["ticket_count"] = ticket_count
    return d


def _clean_skill_list(value) -> list:
    """Sanitize a client-sent skills list: strings only, trimmed, deduped, capped.

    Skill names are soft references (like labels) — existence is NOT enforced
    here, because a skill can be deleted after assignment and the pipeline
    skips missing ones gracefully.
    """
    out, seen = [], set()
    for item in (value or []):
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(name[:200])
        if len(out) >= 20:
            break
    return out


def _queue_info(ticket_id: str) -> Dict[str, Any]:
    """Queue state of a ticket ({queued, queue_position, queue_length}).

    Imported lazily (and defensively): serialising a ticket must not fail just
    because the pipeline module can't be imported in some context.
    """
    try:
        from src.ticket_pipeline import get_queue_info
        return get_queue_info(ticket_id)
    except Exception:
        return {"queued": False, "queue_position": None, "queue_length": 0}


def _ticket_to_dict(t: Ticket, comment_count: Optional[int] = None) -> Dict[str, Any]:
    labels = None
    if t.labels:
        try:
            labels = json.loads(t.labels)
        except (json.JSONDecodeError, TypeError):
            labels = None
    skills = None
    if getattr(t, "skills", None):
        try:
            skills = json.loads(t.skills)
        except (json.JSONDecodeError, TypeError):
            skills = None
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
        "skills": skills,
        "source": t.source,
        "session_id": t.session_id,
        "group": getattr(t, "group_name", None),
        "parent_id": getattr(t, "parent_id", None),
        "agent_session_id": getattr(t, "agent_session_id", None),
        "pipeline_state": pipeline_state,
        "archived": bool(getattr(t, "archived", False)),
        # Timestamps are stored as naive UTC (utcnow_naive) — append "Z" so the
        # browser parses them as UTC, matching task/document/assistant routes.
        "created_at": t.created_at.isoformat() + "Z" if t.created_at else None,
        "updated_at": t.updated_at.isoformat() + "Z" if t.updated_at else None,
    }
    # "Assign to AI" queue state, so the UI can show an "In Queue: 2/5" badge.
    # Computed fresh on every serialisation (the queue lives in memory) — never
    # cached, so a position always reflects the queue at response time.
    d.update(_queue_info(t.id))
    if comment_count is not None:
        d["comment_count"] = comment_count
    return d


def _comment_to_dict(c: TicketComment) -> Dict[str, Any]:
    meta = None
    raw_meta = getattr(c, "meta", None)
    if raw_meta:
        try:
            meta = json.loads(raw_meta)
        except (json.JSONDecodeError, TypeError):
            meta = None
    return {
        "id": c.id,
        "ticket_id": c.ticket_id,
        "author": c.author,
        "body": c.body,
        "meta": meta,
        "created_at": c.created_at.isoformat() + "Z" if c.created_at else None,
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
        "created_at": e.created_at.isoformat() + "Z" if e.created_at else None,
    }


def _attachment_to_dict(a: TicketAttachment) -> Dict[str, Any]:
    return {
        "id": a.id,
        "ticket_id": a.ticket_id,
        "file_name": a.original_name,
        "mime_type": a.mime_type,
        "size_bytes": a.size_bytes,
        "uploaded_by": a.uploaded_by,
        "url": f"/api/tickets/{a.ticket_id}/attachments/{a.id}/file",
        "created_at": a.created_at.isoformat() + "Z" if a.created_at else None,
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
    def list_tickets(request: Request, status: Optional[str] = None, group: Optional[str] = None,
                     archived: bool = False):
        user = _owner(request)
        db = SessionLocal()
        try:
            q = db.query(Ticket)
            if user is not None:
                q = q.filter(Ticket.owner == user)
            if status:
                q = q.filter(Ticket.status == status)
            if group is not None:
                # group="" filters to ungrouped tickets; a name filters to that group.
                if group == "":
                    q = q.filter((Ticket.group_name.is_(None)) | (Ticket.group_name == ""))
                else:
                    q = q.filter(func.lower(Ticket.group_name) == group.lower())
            if archived:
                # Archive view: most recently archived first (position is meaningless here).
                q = q.filter(Ticket.archived == True)  # noqa: E712
                tickets = q.order_by(Ticket.updated_at.desc()).all()
            else:
                q = q.filter((Ticket.archived.is_(None)) | (Ticket.archived == False))  # noqa: E712
                tickets = q.order_by(Ticket.position.asc(), Ticket.updated_at.desc()).all()
            acq = db.query(func.count(Ticket.id)).filter(Ticket.archived == True)  # noqa: E712
            if user is not None:
                acq = acq.filter(Ticket.owner == user)
            archived_count = acq.scalar() or 0
            # One grouped query for comment counts (avoids N+1).
            counts = dict(
                db.query(TicketComment.ticket_id, func.count(TicketComment.id))
                .group_by(TicketComment.ticket_id)
                .all()
            )
            gq = db.query(TicketGroup)
            if user is not None:
                gq = gq.filter(TicketGroup.owner == user)
            groups = gq.order_by(TicketGroup.name.asc()).all()
            return {
                "tickets": [_ticket_to_dict(t, comment_count=counts.get(t.id, 0)) for t in tickets],
                "statuses": TICKET_STATUSES,
                "groups": [_group_to_dict(g) for g in groups],
                "archived_count": int(archived_count),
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
            # Optional origin link — silently dropped if the parent doesn't
            # exist (or belongs to someone else) so a stale id can't 404 a create.
            parent = None
            if body.parent_id:
                parent = db.query(Ticket).filter(Ticket.id == body.parent_id).first()
                if parent and user is not None and parent.owner != user:
                    parent = None
            group = _ensure_group(db, user, body.group) if body.group else None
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
                skills=json.dumps(_clean_skill_list(body.skills)) if body.skills else None,
                source=body.source or "user",
                session_id=body.session_id,
                parent_id=parent.id if parent else None,
                group_name=group.name if group else None,
            )
            db.add(ticket)
            _log_event(db, ticket.id, "created", user, to_value=status)
            if group:
                _log_event(db, ticket.id, "edited", user, field="group", to_value=group.name)
            if parent:
                _log_event(db, ticket.id, "linked", user, field="parent", to_value=parent.id)
                _log_event(db, parent.id, "linked", user, field="child", to_value=ticket.id)
            db.commit()
            db.refresh(ticket)
            return _ticket_to_dict(ticket, comment_count=0)
        finally:
            db.close()

    # ------------------------------------------------------------------ groups
    # NOTE: registered before the /{ticket_id} routes — FastAPI matches in
    # registration order, so "/groups" must not be captured as a ticket id.

    @router.get("/groups")
    def list_groups(request: Request):
        user = _owner(request)
        db = SessionLocal()
        try:
            q = db.query(TicketGroup)
            if user is not None:
                q = q.filter(TicketGroup.owner == user)
            groups = q.order_by(TicketGroup.name.asc()).all()
            tq = db.query(func.lower(Ticket.group_name), func.count(Ticket.id))
            if user is not None:
                tq = tq.filter(Ticket.owner == user)
            counts = dict(tq.group_by(func.lower(Ticket.group_name)).all())
            return {"groups": [
                _group_to_dict(g, ticket_count=counts.get((g.name or "").lower(), 0)) for g in groups
            ]}
        finally:
            db.close()

    @router.get("/groups/workspace")
    def group_workspace_info(request: Request, workspace: Optional[str] = None):
        """Workspace info for the group dialogs + settings hints.

        Resolves the default workspace the same way the pipeline does (the
        Settings → Ticket AI Agents value wins, else the
        ODYSSEUS_TICKET_WORKSPACE env default that docker-compose bind-mounts)
        and lists its existing subfolders so they can be suggested as group
        folders.

        Pass ``?workspace=/some/root`` to inspect a group's own workspace root
        instead: the response then reports whether that root is usable
        (``valid``) and lists ITS subfolders, so the dialog can validate the
        path and offer folders without the user guessing.
        """
        _owner(request)
        from src.ticket_pipeline import get_stage_config
        settings_ws = (get_stage_config("coder").get("workspace") or "").strip()
        env_ws = (os.environ.get("ODYSSEUS_TICKET_WORKSPACE") or "").strip()
        default_ws = settings_ws or env_ws
        requested = (workspace or "").strip()
        if requested:
            resolved = safe_group_workspace(requested)
            return {
                "workspace": resolved or requested,
                "source": "group",
                "default_workspace": default_ws,
                "env_workspace": env_ws,
                "valid": resolved is not None and resolved != "",
                "folders": list_workspace_folders(resolved or ""),
            }
        return {
            "workspace": default_ws,
            "source": "settings" if settings_ws else ("env" if env_ws else None),
            "default_workspace": default_ws,
            "env_workspace": env_ws,
            "valid": bool(default_ws),
            "folders": list_workspace_folders(default_ws),
        }

    @router.get("/ai-activity")
    def ai_activity(request: Request):
        """Is the ticket board's AI working, and how many tickets wait in line?

        Feeds the Board entry's sidebar indicator — the same pulsing dot Deep
        Research shows while it runs, with the queue length where research puts
        its round ("R1"). Deliberately tiny and count-only: the sidebar polls it
        while the board panel is closed, so it must not serialise tickets.

        Registered before the "/{ticket_id}" routes so the literal path isn't
        captured as a ticket id.
        """
        _owner(request)
        try:
            from src.ticket_pipeline import board_activity
            return board_activity()
        except Exception:
            return {"running": False, "active": 0, "queue_length": 0}

    @router.post("/groups")
    def create_group(request: Request, body: GroupCreate):
        user = _owner(request)
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(400, "A group name is required")
        db = SessionLocal()
        try:
            if _get_group(db, user, name):
                raise HTTPException(409, f"A group named '{name}' already exists")
            if body.folder is not None and safe_group_folder(body.folder) is None:
                raise HTTPException(400, "Invalid folder: it must be a relative path inside the workspace")
            if body.workspace is not None and safe_group_workspace(body.workspace) is None:
                raise HTTPException(400, "Invalid workspace: it must be an existing, non-sensitive directory")
            g = _ensure_group(db, user, name, folder=body.folder,
                              color=body.color, description=body.description,
                              workspace=body.workspace)
            if not g:
                raise HTTPException(400, "Invalid group name")
            if body.skills:
                cleaned = _clean_skill_list(body.skills)
                g.skills = json.dumps(cleaned) if cleaned else None
            db.commit()
            db.refresh(g)
            return _group_to_dict(g, ticket_count=0)
        finally:
            db.close()

    def _get_owned_group(db, group_id: str, user: Optional[str]) -> TicketGroup:
        g = db.query(TicketGroup).filter(TicketGroup.id == group_id).first()
        if not g or (user is not None and g.owner != user):
            raise HTTPException(404, "Group not found")
        return g

    @router.put("/groups/{group_id}")
    def update_group(request: Request, group_id: str, body: GroupUpdate):
        user = _owner(request)
        db = SessionLocal()
        try:
            g = _get_owned_group(db, group_id, user)
            if body.name is not None:
                new_name = body.name.strip()
                if not new_name:
                    raise HTTPException(400, "The group name cannot be empty")
                clash = _get_group(db, user, new_name)
                if clash and clash.id != g.id:
                    raise HTTPException(409, f"A group named '{new_name}' already exists")
                if new_name != g.name:
                    # Keep the soft reference on the tickets in sync.
                    tq = db.query(Ticket).filter(func.lower(Ticket.group_name) == g.name.lower())
                    if user is not None:
                        tq = tq.filter(Ticket.owner == user)
                    for t in tq.all():
                        t.group_name = new_name
                    g.name = new_name[:100]
            if body.workspace is not None:
                safe_ws = safe_group_workspace(body.workspace)
                if safe_ws is None:
                    raise HTTPException(400, "Invalid workspace: it must be an existing, non-sensitive directory")
                g.workspace = safe_ws or None
            if body.folder is not None:
                safe = safe_group_folder(body.folder)
                if safe is None:
                    raise HTTPException(400, "Invalid folder: it must be a relative path inside the workspace")
                g.folder = safe
            if body.color is not None:
                g.color = body.color or None
            if body.description is not None:
                g.description = body.description or None
            if body.skills is not None:
                cleaned = _clean_skill_list(body.skills)
                g.skills = json.dumps(cleaned) if cleaned else None
            db.commit()
            db.refresh(g)
            return _group_to_dict(g)
        finally:
            db.close()

    @router.delete("/groups/{group_id}")
    def delete_group(request: Request, group_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            g = _get_owned_group(db, group_id, user)
            # Soft reference: tickets survive, they just become ungrouped.
            tq = db.query(Ticket).filter(func.lower(Ticket.group_name) == g.name.lower())
            if user is not None:
                tq = tq.filter(Ticket.owner == user)
            for t in tq.all():
                t.group_name = None
            db.delete(g)
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    # Registered BEFORE the /{ticket_id} routes, otherwise "archive-done" is
    # swallowed as a ticket id.
    @router.post("/archive-done")
    def archive_done(request: Request, body: ArchiveDoneRequest = ArchiveDoneRequest()):
        """Move every Done ticket (optionally of one group) into the archive."""
        user = _owner(request)
        db = SessionLocal()
        try:
            q = db.query(Ticket).filter(Ticket.status == "Done")
            if user is not None:
                q = q.filter(Ticket.owner == user)
            q = q.filter((Ticket.archived.is_(None)) | (Ticket.archived == False))  # noqa: E712
            group = body.group if body else None
            if group is not None:
                if group == "":
                    q = q.filter((Ticket.group_name.is_(None)) | (Ticket.group_name == ""))
                else:
                    q = q.filter(func.lower(Ticket.group_name) == group.lower())
            rows = q.all()
            for t in rows:
                t.archived = True
                _log_event(db, t.id, "archived", user, field="status", from_value=t.status)
            db.commit()
            return {"ok": True, "archived": len(rows)}
        finally:
            db.close()

    @router.post("/{ticket_id}/archive")
    def archive_ticket(request: Request, ticket_id: str):
        """Hide a ticket from the board without deleting anything."""
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)
            if getattr(t, "archived", False):
                return {"ok": True, "archived": True}
            t.archived = True
            _log_event(db, t.id, "archived", user, field="status", from_value=t.status)
            # Close the gap the ticket leaves behind in its column.
            _renumber_column(db, user, t.status, exclude_id=t.id)
            db.commit()
            db.refresh(t)
            return _ticket_to_dict(t)
        finally:
            db.close()

    @router.post("/{ticket_id}/unarchive")
    def unarchive_ticket(request: Request, ticket_id: str):
        """Put an archived ticket back at the end of its stored column."""
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)
            if t.status not in TICKET_STATUSES:
                t.status = "New"
            t.archived = False
            siblings = _renumber_column(db, user, t.status, exclude_id=t.id)
            t.position = len(siblings)
            _log_event(db, t.id, "unarchived", user, field="status", to_value=t.status)
            db.commit()
            db.refresh(t)
            return _ticket_to_dict(t)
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
            attachments = (
                db.query(TicketAttachment)
                .filter(TicketAttachment.ticket_id == ticket_id)
                .order_by(TicketAttachment.created_at.asc())
                .all()
            )
            data = _ticket_to_dict(t, comment_count=len(comments))
            data["comments"] = [_comment_to_dict(c) for c in comments]
            data["history"] = [_event_to_dict(e) for e in events]
            data["attachments"] = [_attachment_to_dict(a) for a in attachments]
            # Linked tickets: the origin this one came from + follow-ups derived from it.
            parent = None
            if getattr(t, "parent_id", None):
                p = db.query(Ticket).filter(Ticket.id == t.parent_id).first()
                if p and (user is None or p.owner == user):
                    parent = {"id": p.id, "title": p.title, "status": p.status}
            children_q = db.query(Ticket).filter(Ticket.parent_id == t.id)
            if user is not None:
                children_q = children_q.filter(Ticket.owner == user)
            data["parent"] = parent
            data["children"] = [
                {"id": c.id, "title": c.title, "status": c.status}
                for c in children_q.order_by(Ticket.created_at.asc()).all()
            ]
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
            if body.skills is not None:
                cleaned = _clean_skill_list(body.skills)
                new_val = json.dumps(cleaned) if cleaned else None
                if new_val != getattr(t, "skills", None):
                    _log_event(db, t.id, "edited", user, field="skills",
                               to_value=", ".join(cleaned) if cleaned else None)
                    t.skills = new_val
            if body.group is not None:
                new_group = body.group.strip()
                old_group = getattr(t, "group_name", None) or ""
                if new_group.lower() != old_group.lower():
                    if new_group:
                        g = _ensure_group(db, user, new_group)
                        if not g:
                            raise HTTPException(400, "Invalid group name")
                        t.group_name = g.name
                    else:
                        t.group_name = None
                    _log_event(db, t.id, "edited", user, field="group",
                               from_value=old_group or None, to_value=t.group_name)
            if body.agent_session_id is not None:
                t.agent_session_id = body.agent_session_id
            if body.parent_id is not None:
                new_pid = (body.parent_id or "").strip() or None
                if new_pid != (getattr(t, "parent_id", None) or None):
                    if new_pid:
                        p = db.query(Ticket).filter(Ticket.id == new_pid).first()
                        if not p or (user is not None and p.owner != user) or p.id == t.id:
                            raise HTTPException(400, "Parent ticket not found")
                        _log_event(db, t.id, "linked", user, field="parent", to_value=p.id)
                        _log_event(db, p.id, "linked", user, field="child", to_value=t.id)
                        t.parent_id = p.id
                    else:
                        _log_event(db, t.id, "linked", user, field="parent",
                                   from_value=t.parent_id, to_value=None)
                        t.parent_id = None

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
            if getattr(t, "archived", False):
                raise HTTPException(400, "This ticket is archived — restore it from the archive first.")
            if t.status != "New":
                raise HTTPException(400, "A ticket can only be handed to the AI from the 'New' column.")
        finally:
            db.close()

        from src.ticket_pipeline import (ai_queue_snapshot, enqueue_ticket_for_ai,
                                         missing_config, is_active)
        # In-memory "busy" check — a stale persisted 'running' after a restart
        # must not lock the ticket out of re-assignment forever.
        if is_active(ticket_id):
            raise HTTPException(409, "This ticket is already being worked on by the AI.")
        missing = missing_config()
        if missing:
            raise HTTPException(400, "Not all AI agents are configured (Settings → Ticket AI Agents): "
                                     + ", ".join(missing))
        # Never start a second concurrent AI run: if an agent is already working
        # on some ticket, this one waits in the FIFO queue and is started
        # automatically once that run has fully finished.
        ok = await enqueue_ticket_for_ai(ticket_id, user)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": "Too many active AI pipelines. Please wait a moment and try again."},
                status_code=429,
            )
        current, waiting = ai_queue_snapshot()
        if ticket_id in waiting:
            return JSONResponse(
                {"ok": True, "queued": True, "position": waiting.index(ticket_id) + 1},
                status_code=202,
            )
        return JSONResponse({"ok": True, "stage": "formulator"}, status_code=202)

    @router.post("/{ticket_id}/stop-ai")
    async def stop_ai(request: Request, ticket_id: str):
        """Stop the AI pipeline for a ticket (cancels the in-flight stage)."""
        user = _owner(request)
        db = SessionLocal()
        try:
            _get_owned(db, ticket_id, user)
        finally:
            db.close()

        from src.ticket_pipeline import stop as stop_pipeline
        stopped = await stop_pipeline(ticket_id, user)
        if not stopped:
            raise HTTPException(409, "No AI pipeline is running for this ticket.")
        return {"ok": True}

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
            # A deleted ticket must not keep its slot in the AI queue — it would
            # be dispatched later and start a run on a ticket that is gone.
            try:
                from src.ticket_pipeline import forget_ticket
                forget_ticket(ticket_id)
            except Exception:
                logger.debug("ticket delete: queue cleanup failed", exc_info=True)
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

    # ------------------------------------------------------------------ attachments
    #
    # Image attachments on tickets (e.g. a screenshot of a UI bug). Storage of
    # the bytes reuses src/ticket_attachment_storage.py (itself built on the
    # same secure_filename()/UUID-name pattern as the project's generic
    # src/upload_handler.py); the DB row is a TicketAttachment, following the
    # exact ORM style already used for TicketComment/TicketEvent above.

    ALLOWED_ATTACHMENT_TYPES_MSG = ", ".join(sorted(TICKET_ATTACHMENT_ALLOWED_TYPES))

    def _attachment_or_404(db, ticket_id: str, attachment_id: str) -> TicketAttachment:
        a = db.query(TicketAttachment).filter(
            TicketAttachment.id == attachment_id,
            TicketAttachment.ticket_id == ticket_id,
        ).first()
        if not a:
            raise HTTPException(404, "Attachment not found")
        return a

    @router.post("/{ticket_id}/attachments")
    async def upload_attachment(request: Request, ticket_id: str, file: UploadFile = File(...)):
        user = _owner(request)
        db = SessionLocal()
        try:
            t = _get_owned(db, ticket_id, user)

            content_type = (file.content_type or "").split(";")[0].strip().lower()
            _, ext = os.path.splitext((file.filename or "").lower())
            allowed_exts = TICKET_ATTACHMENT_ALLOWED_TYPES.get(content_type)
            if not allowed_exts or ext not in allowed_exts:
                raise HTTPException(
                    400,
                    "Unsupported file type. Allowed types: " + ALLOWED_ATTACHMENT_TYPES_MSG,
                )

            content = await file.read(TICKET_ATTACHMENT_MAX_BYTES + 1)
            if len(content) > TICKET_ATTACHMENT_MAX_BYTES:
                raise HTTPException(
                    400,
                    f"File exceeds {format_byte_limit(TICKET_ATTACHMENT_MAX_BYTES)} limit",
                )
            if not content:
                raise HTTPException(400, "File is empty")

            original_name = file.filename or "attachment"
            stored_name = save_attachment_file(content, original_name, content_type)

            attachment = TicketAttachment(
                id=str(uuid.uuid4()),
                ticket_id=t.id,
                stored_name=stored_name,
                original_name=original_name,
                mime_type=content_type,
                size_bytes=len(content),
                uploaded_by=user,
            )
            db.add(attachment)
            _log_event(db, ticket_id, "attached", user, to_value=original_name)
            db.commit()
            db.refresh(attachment)
            return _attachment_to_dict(attachment)
        finally:
            db.close()

    @router.get("/{ticket_id}/attachments/{attachment_id}/file")
    def get_attachment_file(request: Request, ticket_id: str, attachment_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            _get_owned(db, ticket_id, user)
            a = _attachment_or_404(db, ticket_id, attachment_id)
            try:
                content = load_attachment_file(a.stored_name)
            except (FileNotFoundError, ValueError):
                raise HTTPException(404, "Attachment file not found")
            return Response(content=content, media_type=a.mime_type)
        finally:
            db.close()

    @router.delete("/{ticket_id}/attachments/{attachment_id}")
    def delete_attachment(request: Request, ticket_id: str, attachment_id: str):
        user = _owner(request)
        db = SessionLocal()
        try:
            _get_owned(db, ticket_id, user)
            a = _attachment_or_404(db, ticket_id, attachment_id)
            delete_attachment_file(a.stored_name)
            db.delete(a)
            _log_event(db, ticket_id, "attachment_deleted", user, to_value=a.original_name)
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    return router
