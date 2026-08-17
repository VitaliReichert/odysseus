"""Kanban ticket-domain tool implementations.

Holds the manage_tickets tool so an AI agent can list, view, create, update,
move, comment on, delete Kanban board tickets — and hand a 'New' ticket to the
AI pipeline (action=assign_ai, or create with assign_ai=true), mirroring the
POST /api/tickets/{id}/assign-ai route. Mirrors do_manage_notes
(src/tools/notes.py). ``src.tool_implementations`` re-exports this for
backward-compatible imports.

Move / history logic is shared with the REST layer by importing the module-level
helpers from routes.ticket_routes, keeping the audit trail identical whether a
ticket is changed from the UI or by an agent (notes.py imports from
routes.calendar_routes the same way).
"""
import json as _json
import logging
import uuid as _uuid
from typing import Dict, Optional

from src.tools._common import _parse_tool_args

logger = logging.getLogger(__name__)


async def do_manage_tickets(content: str, owner: Optional[str] = None) -> Dict:
    """Handle manage_tickets tool calls: CRUD + move + comment on Kanban tickets."""
    from sqlalchemy import func as _func
    from core.database import SessionLocal, Ticket, TicketComment, TicketEvent, TicketGroup, TICKET_STATUSES
    from routes.ticket_routes import (_log_event, _renumber_column, _ensure_group,
                                      _get_group, safe_group_folder,
                                      safe_group_workspace)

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
        "assign": "assign_ai", "assign_to_ai": "assign_ai", "hand_to_ai": "assign_ai",
        "start_ai": "assign_ai", "run_ai": "assign_ai", "ai": "assign_ai",
        "stop": "stop_ai", "cancel": "stop_ai", "cancel_ai": "stop_ai",
        "stop_pipeline": "stop_ai", "abort": "stop_ai", "unassign": "stop_ai",
        "set_status": "move", "change_status": "move", "update_status": "move",
        "set_column": "move", "transition": "move",
        "group": "set_group", "tag": "set_group", "assign_group": "set_group",
        "set_project": "set_group", "ungroup": "set_group", "untag": "set_group",
        "groups": "list_groups", "show_groups": "list_groups", "list_projects": "list_groups",
        "new_group": "create_group", "add_group": "create_group", "create_project": "create_group",
        "edit_group": "update_group", "rename_group": "update_group",
        "remove_group": "delete_group", "drop_group": "delete_group",
        "archive_ticket": "archive", "to_archive": "archive",
        "restore": "unarchive", "from_archive": "unarchive",
        "archive_all_done": "archive_done", "clear_done": "archive_done",
    }
    action = _ACTION_ALIASES.get(raw_action, raw_action)
    # Models routinely send near-miss parameter names — normalise them instead
    # of failing with a misleading "not found".
    if not args.get("id"):
        for alt in ("ticket_id", "ticket", "uuid"):
            if args.get(alt):
                args["id"] = args[alt]
                break
    actor = owner or "agent"
    db = SessionLocal()

    def _resolve(tid):
        """Resolve a ticket by full id or unique prefix -> (ticket, error_dict).

        Normalises sloppy model input (stray whitespace/quotes, uppercase) and,
        on a miss, lists the board's real ids in the error so the calling model
        can self-correct in its next attempt instead of guessing prefixes.
        """
        tid = str(tid or "").strip().strip("'\"").lower()
        if not tid:
            return None, {"error": "A ticket id is required", "exit_code": 1}
        q = db.query(Ticket)
        if owner:
            q = q.filter(Ticket.owner == owner)
        cond = Ticket.id.startswith(tid)
        if "-" not in tid:
            # Models often strip the dashes from UUIDs — match against the
            # dash-less form too so a "full" 32-hex id still resolves.
            cond = cond | _func.replace(Ticket.id, "-", "").startswith(tid)
        matches = q.filter(cond).limit(3).all()
        if len(matches) == 1:
            return matches[0], None
        if matches:
            opts = "; ".join(f"[{m.id[:8]}] {m.title or '(untitled)'}" for m in matches)
            return None, {"error": f"Ticket id prefix '{tid}' is ambiguous — it matches: {opts}. Use a longer prefix.",
                          "exit_code": 1}
        known_q = db.query(Ticket)
        if owner:
            known_q = known_q.filter(Ticket.owner == owner)
        known = known_q.order_by(Ticket.updated_at.desc()).limit(15).all()
        if not known:
            return None, {"error": f"Ticket '{tid}' not found — the board is empty.", "exit_code": 1}
        hint = "; ".join(f"[{k.id[:8]}] {k.title or '(untitled)'}" for k in known)
        return None, {"error": (f"Ticket '{tid}' not found. Existing tickets (most recently updated first): "
                                f"{hint}. Copy one of these ids exactly (or any unique prefix of the full id)."),
                      "exit_code": 1}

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
                grp = f" #{t.group_name}" if getattr(t, "group_name", None) else ""
                lines.append(f"- [{t.id[:8]}] {t.title or '(untitled)'}{prio}{who}{grp}")
        return "\n".join(lines)

    def _fmt_archive(tickets) -> str:
        """Archived tickets have no board position — one flat list, column in ()."""
        lines = [f"### Archive ({len(tickets)})"]
        for t in tickets:
            prio = f" !{t.priority}" if t.priority else ""
            who = f" @{t.assignee}" if t.assignee else ""
            grp = f" #{t.group_name}" if getattr(t, "group_name", None) else ""
            lines.append(f"- [{t.id[:8]}] {t.title or '(untitled)'}{prio}{who}{grp} ({t.status})")
        return "\n".join(lines)

    def _fmt_detail(t) -> str:
        lines = [
            f"**{t.title or '(untitled)'}** [{t.id[:8]}]",
            f"Column: {t.status} · Priority: {t.priority or '—'} · Assignee: {t.assignee or '—'}"
            f" · Group: {getattr(t, 'group_name', None) or '—'}",
        ]
        if getattr(t, "archived", False):
            lines.append("Archived: yes")
        # The AI pipeline records a one-line verdict of its last run in
        # pipeline_state["outcome"]; surface it here so ticket_lookup /
        # action=view answer "did it work?" without reading every comment.
        raw_state = getattr(t, "pipeline_state", None)
        if raw_state:
            try:
                outcome = (_json.loads(raw_state) or {}).get("outcome")
            except (_json.JSONDecodeError, TypeError):
                outcome = None
            if isinstance(outcome, dict) and outcome.get("result"):
                lines.append(
                    f"AI result: {outcome.get('result')} — {outcome.get('summary') or ''}"
                    f" (by {outcome.get('by') or 'System'})")
        if getattr(t, "parent_id", None):
            p = db.query(Ticket).filter(Ticket.id == t.parent_id).first()
            if p:
                lines.append(f"Origin ticket: [{p.id[:8]}] {p.title or '(untitled)'} ({p.status})")
        children = db.query(Ticket).filter(Ticket.parent_id == t.id).all()
        if children:
            lines.append("Linked follow-ups: " + "; ".join(
                f"[{c.id[:8]}] {c.title or '(untitled)'} ({c.status})" for c in children))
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
                elif e.event_type == "linked":
                    desc = f"linked {e.field or 'ticket'} [{(e.to_value or '')[:8]}]"
                else:
                    desc = e.event_type
                lines.append(f"- {e.actor or '?'}: {desc}")
        return "\n".join(lines)

    async def _hand_to_ai(t) -> Dict:
        """Enrol a 'New' ticket into the AI pipeline (mirrors POST /api/tickets/{id}/assign-ai)."""
        from src.ticket_pipeline import (ai_queue_snapshot, enqueue_ticket_for_ai,
                                         is_active, missing_config)
        if getattr(t, "archived", False):
            return {"error": "This ticket is archived — restore it (action='unarchive') before handing it to the AI.",
                    "exit_code": 1}
        if t.status != "New":
            return {"error": f"A ticket can only be handed to the AI from the 'New' column (this one is in '{t.status}').",
                    "exit_code": 1}
        if is_active(t.id):
            return {"error": "This ticket is already being worked on by the AI.", "exit_code": 1}
        missing = missing_config()
        if missing:
            return {"error": "Not all AI agents are configured (Settings → Ticket AI Agents): " + ", ".join(missing),
                    "exit_code": 1}
        # Queued, not started directly: only one AI run at a time (see
        # enqueue_ticket_for_ai). Starts immediately when the AI is idle.
        if not await enqueue_ticket_for_ai(t.id, owner):
            return {"error": "Too many active AI pipelines. Please wait a moment and try again.", "exit_code": 1}
        _current, _waiting = ai_queue_snapshot()
        if t.id in _waiting:
            return {
                "response": (f"Ticket \"{t.title}\" is queued for the AI pipeline (position "
                             f"{_waiting.index(t.id) + 1}) — the AI is still working on another ticket "
                             "and starts this one automatically when it is finished."),
                "ticket_id": t.id,
                "open_url": f"/#open=board&ticket={t.id}",
                "exit_code": 0,
            }
        return {
            "response": (f"Ticket \"{t.title}\" handed to the AI pipeline (Formulator → Coder → Reviewer). "
                         "It moves across the board automatically; progress appears in the ticket comments."),
            "ticket_id": t.id,
            "open_url": f"/#open=board&ticket={t.id}",
            "exit_code": 0,
        }

    try:
        if action == "list":
            q = db.query(Ticket)
            if owner is not None:
                q = q.filter(Ticket.owner == owner)
            status_filter = str(args.get("status") or "").strip()
            if status_filter in TICKET_STATUSES:
                q = q.filter(Ticket.status == status_filter)
            group_filter = str(args.get("group") or "").strip()
            if group_filter:
                q = q.filter(_func.lower(Ticket.group_name) == group_filter.lower())
            raw_archived = args.get("archived")
            want_archived = (raw_archived is True or
                             str(raw_archived or "").strip().lower() in ("true", "1", "yes"))
            if want_archived:
                q = q.filter(Ticket.archived == True)  # noqa: E712
                tickets = q.order_by(Ticket.updated_at.desc()).all()
                if not tickets:
                    return {"response": "The archive is empty.", "exit_code": 0}
                return {"results": _fmt_archive(tickets), "exit_code": 0}
            q = q.filter((Ticket.archived.is_(None)) | (Ticket.archived == False))  # noqa: E712
            tickets = q.order_by(Ticket.position.asc()).all()
            if not tickets:
                if group_filter:
                    return {"response": f"No tickets in group '{group_filter}'.", "exit_code": 0}
                return {"response": "No tickets on the board.", "exit_code": 0}
            return {"results": _fmt_list(tickets), "exit_code": 0}

        elif action == "view":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            return {"results": _fmt_detail(t), "exit_code": 0}

        elif action == "create":
            title = (args.get("title") or args.get("text") or "").strip()
            if not title:
                return {"error": "A title is required to create a ticket", "exit_code": 1}
            status = args.get("status") if args.get("status") in TICKET_STATUSES else "New"
            # Optional origin link (this ticket arose out of another one).
            parent = None
            pid = (args.get("parent_id") or args.get("parent") or args.get("from_ticket")
                   or args.get("origin_ticket") or args.get("related_to"))
            if pid:
                parent, perr = _resolve(pid)
                if perr:
                    return perr
            cnt = db.query(_func.count(Ticket.id)).filter(Ticket.status == status)
            if owner is not None:
                cnt = cnt.filter(Ticket.owner == owner)
            position = cnt.scalar() or 0
            group = None
            gname = (args.get("group") or args.get("project") or "").strip()
            if gname:
                group = _ensure_group(db, owner, gname)
                if not group:
                    return {"error": f"Invalid group name '{gname}'", "exit_code": 1}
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
                parent_id=parent.id if parent else None,
                group_name=group.name if group else None,
            )
            db.add(t)
            _log_event(db, t.id, "created", actor, to_value=status)
            if group:
                _log_event(db, t.id, "edited", actor, field="group", to_value=group.name)
            if parent:
                _log_event(db, t.id, "linked", actor, field="parent", to_value=parent.id)
                _log_event(db, parent.id, "linked", actor, field="child", to_value=t.id)
            db.commit()
            msg = f"Ticket created: \"{title}\" in {status} (id: {t.id[:8]})"
            if group:
                msg += f", group '{group.name}'"
            if parent:
                msg += f", linked to origin ticket \"{parent.title or '(untitled)'}\" [{parent.id[:8]}]"
            if args.get("assign_ai"):
                ai = await _hand_to_ai(t)
                if ai.get("exit_code") == 0:
                    msg += ". " + ai["response"]
                else:
                    msg += f". AI hand-off failed: {ai.get('error')}"
            return {
                "response": msg,
                "ticket_id": t.id,
                "open_url": f"/#open=board&ticket={t.id}",
                "exit_code": 0,
            }

        elif action == "update":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            changed = False
            for field in ("title", "description", "priority", "assignee"):
                if field in args and args[field] is not None and getattr(t, field) != args[field]:
                    _log_event(db, t.id, "edited", actor, field=field,
                               from_value=str(getattr(t, field) or ""), to_value=str(args[field]))
                    setattr(t, field, args[field])
                    changed = True
            # Group is handled outside the loop: the column is group_name, "" un-
            # groups, and an unknown group is created on the fly.
            if "group" in args or "project" in args:
                gname = str(args.get("group") or args.get("project") or "").strip()
                old_group = getattr(t, "group_name", None) or ""
                if gname.lower() != old_group.lower():
                    if gname:
                        g = _ensure_group(db, owner, gname)
                        if not g:
                            return {"error": f"Invalid group name '{gname}'", "exit_code": 1}
                        t.group_name = g.name
                    else:
                        t.group_name = None
                    _log_event(db, t.id, "edited", actor, field="group",
                               from_value=old_group or None, to_value=t.group_name)
                    changed = True
            # Link to an origin ticket after the fact.
            pid = (args.get("parent_id") or args.get("parent") or args.get("from_ticket")
                   or args.get("origin_ticket") or args.get("related_to"))
            if pid:
                parent, perr = _resolve(pid)
                if perr:
                    return perr
                if parent.id != t.id and (getattr(t, "parent_id", None) or None) != parent.id:
                    _log_event(db, t.id, "linked", actor, field="parent", to_value=parent.id)
                    _log_event(db, parent.id, "linked", actor, field="child", to_value=t.id)
                    t.parent_id = parent.id
                    changed = True
            if not changed:
                return {"response": "No changes applied.", "exit_code": 0}
            db.commit()
            return {"response": f"Ticket updated: \"{t.title}\"", "exit_code": 0}

        elif action == "move":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            new_status = (args.get("status") or args.get("column") or args.get("to")
                          or args.get("to_status") or args.get("new_status"))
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
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            body = (args.get("comment") or args.get("body") or args.get("text") or "").strip()
            if not body:
                return {"error": "A comment body is required", "exit_code": 1}
            db.add(TicketComment(id=str(_uuid.uuid4()), ticket_id=t.id, author=actor, body=body))
            _log_event(db, t.id, "commented", actor)
            db.commit()
            return {"response": f"Comment added to \"{t.title}\"", "exit_code": 0}

        elif action == "assign_ai":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            return await _hand_to_ai(t)

        elif action == "stop_ai":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            from src.ticket_pipeline import stop as stop_pipeline
            if await stop_pipeline(t.id, owner):
                return {"response": f"AI pipeline for \"{t.title}\" stopped.", "exit_code": 0}
            return {"error": "No AI pipeline is running for this ticket.", "exit_code": 1}

        elif action == "set_group":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            gname = str(args.get("group") or args.get("project") or args.get("name") or "").strip()
            old_group = getattr(t, "group_name", None) or ""
            if gname.lower() == old_group.lower():
                return {"response": f"Ticket \"{t.title}\" is already in group '{gname}'." if gname
                        else f"Ticket \"{t.title}\" is not in any group.", "exit_code": 0}
            if gname:
                g = _ensure_group(db, owner, gname)
                if not g:
                    return {"error": f"Invalid group name '{gname}'", "exit_code": 1}
                t.group_name = g.name
            else:
                t.group_name = None
            _log_event(db, t.id, "edited", actor, field="group",
                       from_value=old_group or None, to_value=t.group_name)
            db.commit()
            if gname:
                return {"response": f"Ticket \"{t.title}\" grouped under '{t.group_name}'. "
                                    "The AI pipeline now works in that group's workspace folder.", "exit_code": 0}
            return {"response": f"Ticket \"{t.title}\" removed from its group.", "exit_code": 0}

        elif action == "list_groups":
            q = db.query(TicketGroup)
            if owner is not None:
                q = q.filter(TicketGroup.owner == owner)
            groups = q.order_by(TicketGroup.name.asc()).all()
            if not groups:
                return {"response": "No ticket groups exist yet. Create one with action='create_group' "
                                    "(name + optional workspace folder).", "exit_code": 0}
            tq = db.query(_func.lower(Ticket.group_name), _func.count(Ticket.id))
            if owner is not None:
                tq = tq.filter(Ticket.owner == owner)
            counts = dict(tq.group_by(_func.lower(Ticket.group_name)).all())
            lines = ["### Ticket groups"]
            for g in groups:
                n = counts.get((g.name or "").lower(), 0)
                root = getattr(g, "workspace", None)
                ws = f" · workspace: {root}" if root else " · workspace: (coder workspace)"
                folder = f" · folder: {g.folder}" if g.folder else " · folder: (workspace root)"
                desc = f" — {g.description}" if g.description else ""
                lines.append(f"- **{g.name}** ({n} tickets){ws}{folder}{desc}")
            return {"results": "\n".join(lines), "exit_code": 0}

        elif action == "create_group":
            gname = str(args.get("name") or args.get("group") or args.get("title") or "").strip()
            if not gname:
                return {"error": "A group name is required (parameter 'name')", "exit_code": 1}
            if _get_group(db, owner, gname):
                return {"error": f"A group named '{gname}' already exists.", "exit_code": 1}
            folder = args.get("folder")
            if folder is not None and safe_group_folder(str(folder)) is None:
                return {"error": f"Invalid folder '{folder}': it must be a relative path inside the "
                                 "workspace (no '..', no absolute paths).", "exit_code": 1}
            workspace = args.get("workspace")
            if workspace is not None and safe_group_workspace(str(workspace)) is None:
                return {"error": f"Invalid workspace '{workspace}': it must be an existing, "
                                 "non-sensitive directory.", "exit_code": 1}
            g = _ensure_group(db, owner, gname, folder=folder, workspace=workspace,
                              color=args.get("color"), description=args.get("description"))
            if not g:
                return {"error": f"Invalid group name '{gname}'", "exit_code": 1}
            db.commit()
            return {"response": f"Group '{g.name}' created (workspace: "
                                f"{getattr(g, 'workspace', None) or '(coder workspace)'}, folder: "
                                f"{g.folder or '(workspace root)'}). Every ticket in this group is worked "
                                "on there. Assign tickets to it with action='set_group'.", "exit_code": 0}

        elif action == "update_group":
            gname = str(args.get("name") or args.get("group") or "").strip()
            g = _get_group(db, owner, gname)
            if not g:
                return {"error": f"Group '{gname}' not found. Use action='list_groups' to see existing groups.",
                        "exit_code": 1}
            changed = False
            new_name = str(args.get("new_name") or "").strip()
            if new_name and new_name != g.name:
                clash = _get_group(db, owner, new_name)
                if clash and clash.id != g.id:
                    return {"error": f"A group named '{new_name}' already exists.", "exit_code": 1}
                tq = db.query(Ticket).filter(_func.lower(Ticket.group_name) == g.name.lower())
                if owner is not None:
                    tq = tq.filter(Ticket.owner == owner)
                for t in tq.all():
                    t.group_name = new_name
                g.name = new_name[:100]
                changed = True
            if "workspace" in args and args["workspace"] is not None:
                safe_ws = safe_group_workspace(str(args["workspace"]))
                if safe_ws is None:
                    return {"error": f"Invalid workspace '{args['workspace']}': it must be an existing, "
                                     "non-sensitive directory.", "exit_code": 1}
                if (safe_ws or None) != (getattr(g, "workspace", None) or None):
                    g.workspace = safe_ws or None
                    changed = True
            if "folder" in args and args["folder"] is not None:
                safe = safe_group_folder(str(args["folder"]))
                if safe is None:
                    return {"error": f"Invalid folder '{args['folder']}'", "exit_code": 1}
                if safe != (g.folder or ""):
                    g.folder = safe
                    changed = True
            for field in ("color", "description"):
                if field in args and args[field] is not None and args[field] != getattr(g, field):
                    setattr(g, field, args[field] or None)
                    changed = True
            if not changed:
                return {"response": "No changes applied.", "exit_code": 0}
            db.commit()
            return {"response": f"Group '{g.name}' updated (workspace: "
                                f"{getattr(g, 'workspace', None) or '(coder workspace)'}, folder: "
                                f"{g.folder or '(workspace root)'}).", "exit_code": 0}

        elif action == "delete_group":
            gname = str(args.get("name") or args.get("group") or "").strip()
            g = _get_group(db, owner, gname)
            if not g:
                return {"error": f"Group '{gname}' not found.", "exit_code": 1}
            tq = db.query(Ticket).filter(_func.lower(Ticket.group_name) == g.name.lower())
            if owner is not None:
                tq = tq.filter(Ticket.owner == owner)
            n = 0
            for t in tq.all():
                t.group_name = None
                n += 1
            title = g.name
            db.delete(g)
            db.commit()
            return {"response": f"Group '{title}' deleted; {n} ticket(s) are now ungrouped "
                                "(the tickets themselves were kept).", "exit_code": 0}

        elif action == "archive":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            t.archived = True
            _log_event(db, t.id, "archived", actor, field="status", from_value=t.status)
            _renumber_column(db, owner, t.status, exclude_id=t.id)
            db.commit()
            return {"response": f"Ticket \"{t.title}\" moved to the archive.", "exit_code": 0}

        elif action == "unarchive":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            if t.status not in TICKET_STATUSES:
                t.status = "New"
            t.archived = False
            siblings = _renumber_column(db, owner, t.status, exclude_id=t.id)
            t.position = len(siblings)
            _log_event(db, t.id, "unarchived", actor, field="status", to_value=t.status)
            db.commit()
            return {"response": f"Ticket \"{t.title}\" restored from the archive to '{t.status}'.",
                    "exit_code": 0}

        elif action == "archive_done":
            q = db.query(Ticket).filter(Ticket.status == "Done")
            if owner is not None:
                q = q.filter(Ticket.owner == owner)
            q = q.filter((Ticket.archived.is_(None)) | (Ticket.archived == False))  # noqa: E712
            group_filter = str(args.get("group") or "").strip()
            if group_filter:
                q = q.filter(_func.lower(Ticket.group_name) == group_filter.lower())
            rows = q.all()
            for t in rows:
                t.archived = True
                _log_event(db, t.id, "archived", actor, field="status", from_value=t.status)
            db.commit()
            if not rows:
                return {"response": "No tickets in Done to archive.", "exit_code": 0}
            return {"response": f"Archived {len(rows)} ticket(s) from Done.", "exit_code": 0}

        elif action == "delete":
            t, err = _resolve(args.get("id", ""))
            if err:
                return err
            title, tid = t.title, t.id
            db.delete(t)
            db.commit()
            # Also out of the AI queue — a deleted ticket must not be dispatched.
            try:
                from src.ticket_pipeline import forget_ticket
                forget_ticket(tid)
            except Exception:
                pass
            return {"response": f"Deleted ticket: \"{title or '(untitled)'}\"", "exit_code": 0}

        else:
            return {
                "error": (f"Unknown action: {action}. Use list/view/create/update/move/comment/assign_ai/"
                          "stop_ai/delete, archive/unarchive/archive_done "
                          "or set_group/list_groups/create_group/update_group/delete_group"),
                "exit_code": 1,
            }
    except Exception as e:
        logger.error(f"manage_tickets error: {e}")
        return {"error": str(e), "exit_code": 1}
    finally:
        db.close()


async def do_ticket_lookup(content: str, owner: Optional[str] = None) -> Dict:
    """READ-ONLY ticket lookup for the pipeline stage agents.

    Delegates to do_manage_tickets but only ever with action=list or
    action=view, so a stage agent can read earlier tickets (descriptions,
    comments, history, linked follow-ups) for context while the pipeline
    stays harness-authoritative — it physically cannot create, move,
    comment on, or edit anything (see src/ticket_pipeline.py).
    """
    import json as _json
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    tid = next((args[k] for k in ("id", "ticket_id", "ticket", "uuid") if args.get(k)), None)
    safe: Dict = {"action": "view", "id": tid} if tid else {"action": "list"}
    for k in ("status", "group", "archived"):
        if args.get(k):
            safe[k] = args[k]
    return await do_manage_tickets(_json.dumps(safe), owner=owner)
