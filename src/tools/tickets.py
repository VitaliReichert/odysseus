"""Kanban ticket-domain tool implementations.

Holds the manage_tickets tool so an AI agent can list, view, create, update,
move, comment on, and delete Kanban board tickets. Mirrors do_manage_notes
(src/tools/notes.py). ``src.tool_implementations`` re-exports this for
backward-compatible imports.

Move / history logic is shared with the REST layer by importing the module-level
helpers from routes.ticket_routes, keeping the audit trail identical whether a
ticket is changed from the UI or by an agent (notes.py imports from
routes.calendar_routes the same way).
"""
import logging
import uuid as _uuid
from typing import Dict, Optional

from src.tools._common import _parse_tool_args

logger = logging.getLogger(__name__)


async def do_manage_tickets(content: str, owner: Optional[str] = None) -> Dict:
    """Handle manage_tickets tool calls: CRUD + move + comment on Kanban tickets."""
    from sqlalchemy import func as _func
    from core.database import SessionLocal, Ticket, TicketComment, TicketEvent, TICKET_STATUSES
    from routes.ticket_routes import _log_event, _renumber_column

    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    raw_action = (args.get("action") or "").replace("-", "_").strip().lower()
    _ACTION_ALIASES = {
        "new": "create", "add": "create", "save": "create",
        "edit": "update", "modify": "update",
        "remove": "delete",
        "comment_on": "comment", "add_comment": "comment",
        "list_all": "list", "find": "list", "search": "list",
        "show": "view", "get": "view",
    }
    action = _ACTION_ALIASES.get(raw_action, raw_action)
    actor = owner or "agent"
    db = SessionLocal()

    def _by_prefix(tid: str):
        if not tid:
            return None
        q = db.query(Ticket).filter(Ticket.id.startswith(tid))
        if owner:
            q = q.filter(Ticket.owner == owner)
        return q.first()

    def _visible(t) -> bool:
        if not owner:
            return True
        return getattr(t, "owner", None) == owner

    def _fmt_list(tickets) -> str:
        by = {s: [] for s in TICKET_STATUSES}
        for t in tickets:
            by[t.status if t.status in by else "New"].append(t)
        lines = []
        for s in TICKET_STATUSES:
            col = by[s]
            lines.append(f"### {s} ({len(col)})")
            for t in sorted(col, key=lambda x: x.position or 0):
                prio = f" !{t.priority}" if t.priority else ""
                who = f" @{t.assignee}" if t.assignee else ""
                lines.append(f"- [{t.id[:8]}] {t.title or '(untitled)'}{prio}{who}")
        return "\n".join(lines)

    def _fmt_detail(t) -> str:
        lines = [
            f"**{t.title or '(untitled)'}** [{t.id[:8]}]",
            f"Column: {t.status} · Priority: {t.priority or '—'} · Assignee: {t.assignee or '—'}",
        ]
        if t.description:
            lines.append("\n" + t.description)
        comments = (
            db.query(TicketComment)
            .filter(TicketComment.ticket_id == t.id)
            .order_by(TicketComment.created_at.asc())
            .all()
        )
        if comments:
            lines.append("\nComments:")
            for c in comments:
                lines.append(f"- {c.author or '?'}: {c.body}")
        events = (
            db.query(TicketEvent)
            .filter(TicketEvent.ticket_id == t.id)
            .order_by(TicketEvent.created_at.asc())
            .all()
        )
        if events:
            lines.append("\nHistory:")
            for e in events:
                if e.event_type == "created":
                    desc = f"created in {e.to_value}"
                elif e.event_type == "moved":
                    desc = f"moved {e.from_value} -> {e.to_value}"
                elif e.event_type == "edited":
                    desc = f"edited {e.field}"
                elif e.event_type == "commented":
                    desc = "commented"
                else:
                    desc = e.event_type
                lines.append(f"- {e.actor or '?'}: {desc}")
        return "\n".join(lines)

    try:
        if action == "list":
            q = db.query(Ticket)
            if owner is not None:
                q = q.filter(Ticket.owner == owner)
            status_filter = str(args.get("status") or "").strip()
            if status_filter in TICKET_STATUSES:
                q = q.filter(Ticket.status == status_filter)
            tickets = q.order_by(Ticket.position.asc()).all()
            if not tickets:
                return {"response": "No tickets on the board.", "exit_code": 0}
            return {"results": _fmt_list(tickets), "exit_code": 0}

        elif action == "view":
            t = _by_prefix(args.get("id", ""))
            if not t or not _visible(t):
                return {"error": f"Ticket '{args.get('id', '')}' not found", "exit_code": 1}
            return {"results": _fmt_detail(t), "exit_code": 0}

        elif action == "create":
            title = (args.get("title") or args.get("text") or "").strip()
            if not title:
                return {"error": "A title is required to create a ticket", "exit_code": 1}
            status = args.get("status") if args.get("status") in TICKET_STATUSES else "New"
            cnt = db.query(_func.count(Ticket.id)).filter(Ticket.status == status)
            if owner is not None:
                cnt = cnt.filter(Ticket.owner == owner)
            position = cnt.scalar() or 0
            t = Ticket(
                id=str(_uuid.uuid4()),
                owner=owner,
                title=title,
                description=args.get("description"),
                status=status,
                position=position,
                priority=args.get("priority"),
                assignee=args.get("assignee"),
                source="agent",
                session_id=args.get("session_id"),
            )
            db.add(t)
            _log_event(db, t.id, "created", actor, to_value=status)
            db.commit()
            return {
                "response": f"Ticket created: \"{title}\" in {status} (id: {t.id[:8]})",
                "ticket_id": t.id,
                "open_url": f"/#open=board&ticket={t.id}",
                "exit_code": 0,
            }

        elif action == "update":
            t = _by_prefix(args.get("id", ""))
            if not t or not _visible(t):
                return {"error": f"Ticket '{args.get('id', '')}' not found", "exit_code": 1}
            changed = False
            for field in ("title", "description", "priority", "assignee"):
                if field in args and args[field] is not None and getattr(t, field) != args[field]:
                    _log_event(db, t.id, "edited", actor, field=field,
                               from_value=str(getattr(t, field) or ""), to_value=str(args[field]))
                    setattr(t, field, args[field])
                    changed = True
            if not changed:
                return {"response": "No changes applied.", "exit_code": 0}
            db.commit()
            return {"response": f"Ticket updated: \"{t.title}\"", "exit_code": 0}

        elif action == "move":
            t = _by_prefix(args.get("id", ""))
            if not t or not _visible(t):
                return {"error": f"Ticket '{args.get('id', '')}' not found", "exit_code": 1}
            new_status = args.get("status") or args.get("column")
            if new_status not in TICKET_STATUSES:
                return {"error": f"Invalid column '{new_status}'. Use one of: {', '.join(TICKET_STATUSES)}",
                        "exit_code": 1}
            old_status = t.status
            if old_status != new_status:
                siblings = _renumber_column(db, owner, new_status, exclude_id=t.id)
                t.status = new_status
                t.position = len(siblings)
                _log_event(db, t.id, "moved", actor, field="status",
                           from_value=old_status, to_value=new_status)
                _renumber_column(db, owner, old_status, exclude_id=t.id)
                db.commit()
            return {"response": f"Ticket \"{t.title}\" moved to {new_status}", "exit_code": 0}

        elif action == "comment":
            t = _by_prefix(args.get("id", ""))
            if not t or not _visible(t):
                return {"error": f"Ticket '{args.get('id', '')}' not found", "exit_code": 1}
            body = (args.get("comment") or args.get("body") or args.get("text") or "").strip()
            if not body:
                return {"error": "A comment body is required", "exit_code": 1}
            db.add(TicketComment(id=str(_uuid.uuid4()), ticket_id=t.id, author=actor, body=body))
            _log_event(db, t.id, "commented", actor)
            db.commit()
            return {"response": f"Comment added to \"{t.title}\"", "exit_code": 0}

        elif action == "delete":
            t = _by_prefix(args.get("id", ""))
            if not t or not _visible(t):
                return {"error": f"Ticket '{args.get('id', '')}' not found", "exit_code": 1}
            title = t.title
            db.delete(t)
            db.commit()
            return {"response": f"Deleted ticket: \"{title or '(untitled)'}\"", "exit_code": 0}

        else:
            return {
                "error": f"Unknown action: {action}. Use list/view/create/update/move/comment/delete",
                "exit_code": 1,
            }
    except Exception as e:
        logger.error(f"manage_tickets error: {e}")
        return {"error": str(e), "exit_code": 1}
    finally:
        db.close()
