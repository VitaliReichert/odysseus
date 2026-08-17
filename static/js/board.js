// board.js — Kanban board tool module.
//
// Behaves like the other tool "apps" (Tasks, Library, Memory …): opens as a
// floating, draggable `.modal` window that can be dragged around, docked to a
// side, minimized to the dock, and toggled fullscreen. All window chrome comes
// from the shared helpers (`makeWindowDraggable` from windowDrag.js + the
// modalManager dock/minimize system) so it matches every other app exactly.
//
// Board content: five fixed columns (New / Ready / Working / Reviewable / Done).
// Cards drag between columns (native HTML5 DnD) and reorder within a column.
// Clicking a card opens a detail dialog with inline editing, comments, and the
// full change history.
//
// All styling uses the theme design tokens so the board inherits every theme.

import * as Modals from './modalManager.js';
import { makeWindowDraggable } from './windowDrag.js';
import { mdToHtml } from './markdown.js';
import { registerMenuDismiss, bindMenuDismiss, dismissOrRemove } from './escMenuStack.js';
// Reuse the chat's pricing table rather than keeping a second one in sync.
import { getModelCost, isCostTrackedEndpoint } from './chatRenderer.js';

const API_BASE = window.location.origin;
const STATUSES = ['New', 'Ready', 'Working', 'Reviewable', 'Done'];
const MODAL_ID = 'board-modal';
const FS_CLASS = 'board-fullscreen';
// Placeholder title "+ New ticket" creates the ticket with. A title still
// equal to this counts as "not filled in" when the dialog closes.
const NEW_TICKET_TITLE = 'Untitled';

let _open = false;
let _tickets = [];
let _groups = [];        // ticket groups (projects) from the API
let _groupFilter = null; // null = all, '' = ungrouped, otherwise a group name
let _loading = false;
// Archive view: replaces the five columns inside the same board window.
let _archiveOpen = false;
let _archived = [];      // archived tickets, most recently archived first
let _dragId = null;
let _detailId = null;
let _composerStatus = null;
let _creatingTicket = false; // guards "+ New ticket" against double clicks
// Id of the ticket the CURRENT "+ New ticket" click created, while its dialog
// is open. Only this ticket may be cleaned up when the dialog closes untouched
// — an existing empty/"Untitled" ticket that is merely opened must never be
// deleted. Cleared whenever the dialog opens for an existing ticket and on
// every close path (see _handleCloseTicketModal).
let _pendingNewTicketId = null;
// The values "+ New ticket" created that ticket with (status/group/title), so
// "still at its creation default" is compared against what was really written.
let _pendingNewTicketDefaults = null;
let _stylesInjected = false;
let _aiPollTimer = null;
let _detailSig = null;      // signature of the currently-rendered detail (skip no-op re-renders)
// The ticket the open dialog currently shows. Detail listeners are bound once
// and survive the incremental updates, so they must read the ticket from here
// instead of closing over the data of the render that created them.
let _detailData = null;     // last rendered detail payload (`lastRenderedTicket`)
let _livePollTimer = null;  // board-wide live poll (runs while the panel is open)
let _boardSig = null;       // signature of the last-rendered board (skip no-op repaints)
// Installed-skill catalog for the ticket picker. Module-level because every
// attach re-renders the detail dialog: a per-render fetch would blank the
// dropdown for a beat each time a chip is added.
let _skillCatalog = null;   // [{ name, hint }] once loaded, else null

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function _esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function _uid() {
  return Math.random().toString(36).slice(2, 10);
}

function _timeAgo(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return '';
  const secs = Math.floor((Date.now() - d.getTime()) / 1000);
  if (secs < 60) return 'just now';
  const mins = Math.floor(secs / 60);
  if (mins < 60) return mins + 'm ago';
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return hrs + 'h ago';
  const days = Math.floor(hrs / 24);
  if (days < 30) return days + 'd ago';
  return d.toLocaleDateString();
}

function _toast(msg) {
  try {
    if (window.uiModule && window.uiModule.showError) { window.uiModule.showError(msg); return; }
  } catch (_) {}
  console.error('[board]', msg);
}

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

async function _fetchTickets() {
  _loading = true;
  try {
    const res = await fetch(`${API_BASE}/api/tickets`, { credentials: 'same-origin' });
    if (!res.ok) { _tickets = []; return; }
    const data = await res.json();
    _tickets = data.tickets || data || [];
    _groups = data.groups || [];
  } catch (e) {
    console.error('Failed to fetch tickets:', e);
    _tickets = [];
  } finally {
    _loading = false;
  }
}

async function _createTicket(payload) {
  const res = await fetch(`${API_BASE}/api/tickets`, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error('Failed to create ticket');
  return await res.json();
}

async function _updateTicket(id, patch) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}`, {
    method: 'PUT', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch),
  });
  if (!res.ok) throw new Error('Failed to update ticket');
  return await res.json();
}

async function _moveTicket(id, status, position) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}/move`, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status, position }),
  });
  if (!res.ok) throw new Error('Failed to move ticket');
  return await res.json();
}

async function _deleteTicket(id) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}`, { method: 'DELETE', credentials: 'same-origin' });
  if (!res.ok) throw new Error('HTTP ' + res.status);
}

async function _fetchArchived() {
  try {
    const res = await fetch(`${API_BASE}/api/tickets?archived=true`, { credentials: 'same-origin' });
    if (!res.ok) { _archived = []; return null; }
    const data = await res.json();
    _archived = data.tickets || [];
    return data;
  } catch (e) {
    console.error('Failed to fetch archived tickets:', e);
    _archived = [];
    return null;
  }
}

async function _archiveTicket(id) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}/archive`, {
    method: 'POST', credentials: 'same-origin',
  });
  if (!res.ok) throw new Error('Failed to archive ticket');
  return await res.json();
}

async function _unarchiveTicket(id) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}/unarchive`, {
    method: 'POST', credentials: 'same-origin',
  });
  if (!res.ok) throw new Error('Failed to restore ticket');
  return await res.json();
}

async function _archiveDone(group) {
  // group === undefined -> all groups; "" -> ungrouped only; name -> that group.
  const body = (group === undefined || group === null) ? {} : { group };
  const res = await fetch(`${API_BASE}/api/tickets/archive-done`, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error('Failed to archive the Done column');
  return await res.json();
}

async function _fetchDetail(id) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}`, { credentials: 'same-origin' });
  if (!res.ok) throw new Error('Failed to load ticket (HTTP ' + res.status + ')');
  return await res.json();
}

async function _addComment(id, body) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}/comments`, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ body }),
  });
  if (!res.ok) throw new Error('Failed to add comment');
  return await res.json();
}

async function _deleteComment(ticketId, commentId) {
  const res = await fetch(`${API_BASE}/api/tickets/${ticketId}/comments/${commentId}`, {
    method: 'DELETE', credentials: 'same-origin',
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
}

async function _uploadAttachment(ticketId, file) {
  const form = new FormData();
  form.append('file', file);
  const res = await fetch(`${API_BASE}/api/tickets/${ticketId}/attachments`, {
    method: 'POST', credentials: 'same-origin', body: form,
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.error || ('HTTP ' + res.status));
  return data;
}

async function _deleteAttachment(ticketId, attachmentId) {
  const res = await fetch(`${API_BASE}/api/tickets/${ticketId}/attachments/${attachmentId}`, {
    method: 'DELETE', credentials: 'same-origin',
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
}

async function _assignAI(id) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}/assign-ai`, {
    method: 'POST', credentials: 'same-origin',
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.error || ('HTTP ' + res.status));
  return data;
}

async function _stopAI(id) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}/stop-ai`, {
    method: 'POST', credentials: 'same-origin',
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.error || ('HTTP ' + res.status));
  return data;
}

// Workspace info for the group dialogs. Without an argument it describes the
// configured coder workspace; with one it validates that path as a group's own
// workspace root and lists ITS subfolders.
async function _fetchWorkspaceInfo(workspace) {
  const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : '';
  const res = await fetch(`${API_BASE}/api/tickets/groups/workspace${qs}`, { credentials: 'same-origin' });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return await res.json();
}

async function _deleteGroup(groupId) {
  const res = await fetch(`${API_BASE}/api/tickets/groups/${groupId}`, {
    method: 'DELETE', credentials: 'same-origin',
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.error || ('HTTP ' + res.status));
  return data;
}

async function _createGroup(payload) {
  const res = await fetch(`${API_BASE}/api/tickets/groups`, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.error || ('HTTP ' + res.status));
  return data;
}

async function _updateGroup(groupId, patch) {
  const res = await fetch(`${API_BASE}/api/tickets/groups/${groupId}`, {
    method: 'PUT', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch),
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.error || ('HTTP ' + res.status));
  return data;
}
// NOTE: _groupByName already exists further down (group filter section) —
// this file is an ES MODULE (app.js imports it), where a duplicate top-level
// declaration is a SyntaxError that kills the entire app at boot.

// ---------------------------------------------------------------------------
// Styles (injected once; token-driven so themes apply automatically)
// ---------------------------------------------------------------------------

function _injectStyles() {
  if (_stylesInjected || document.getElementById('board-styles')) { _stylesInjected = true; return; }
  const css = `
  /* The board window uses the shared .modal / .modal-content chrome. Size it
     wide like the other content-heavy apps; fullscreen escapes via inline styles. */
  .board-modal-content {
    width: min(1180px, 94vw); max-width: min(1180px, 94vw);
    height: min(80vh, 820px); max-height: 85vh;
    padding: 10px; display: flex; flex-direction: column; overflow: hidden;
  }
  #board-modal.${FS_CLASS} .modal-content { border-radius: 0; }
  /* Center the window in the chat area (right of rail+sidebar), matching the
     other tool windows, on desktop. */
  @media (min-width: 769px) {
    #board-modal {
      left: calc(var(--icon-rail-w, 48px) + var(--sidebar-w, 0px));
      width: calc(100% - (var(--icon-rail-w, 48px) + var(--sidebar-w, 0px)));
      box-sizing: border-box;
      transition: left 0.25s ease, width 0.25s ease;
    }
  }
  /* Primary-action toolbar row directly under the title. The spacing here is
     what pushes the columns down so they all start below the "+ New ticket".
     Toolbar + columns share one capped, centered content width so that when the
     window is fullscreen (content = 100vw) the whole board sits centered instead
     of stretching edge-to-edge, and "+ New ticket" stays aligned with the first
     column. The cap never bites in windowed mode (content is <=1180px). */
  .board-toolbar, .board-columns {
    width: 100%; max-width: min(1400px, 94vw);
    margin-left: auto; margin-right: auto; box-sizing: border-box;
  }
  .board-toolbar { display: flex; align-items: center; gap: 8px; padding: 12px 2px 6px; flex-shrink: 0; }
  .board-columns { flex: 1; display: flex; gap: 12px; padding: 4px 2px 2px; overflow-x: auto; overflow-y: hidden; align-items: stretch; min-height: 0; }
  .board-column { flex: 1 1 0; min-width: 210px; max-width: 340px; display: flex; flex-direction: column; min-height: 0;
                  background: color-mix(in srgb, var(--fg) 3%, transparent); border: 1px solid var(--border); border-radius: 10px; }
  .board-column.drop-target { border-color: var(--accent, var(--red)); background: color-mix(in srgb, var(--accent, var(--red)) 8%, transparent); }
  /* One fixed header height for all five columns — the Done header carries the
     "Archive all" button and must not grow taller than its neighbours. */
  .board-column-head { display: flex; align-items: center; gap: 8px; min-height: 38px; box-sizing: border-box; padding: 0 11px;
                       flex-shrink: 0; border-bottom: 1px solid var(--border);
                       background: color-mix(in srgb, var(--fg) 4%, transparent); border-radius: 10px 10px 0 0; }
  .board-column-name { font-size: 11px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; opacity: 0.9;
                       white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .board-column-count { font-size: 10px; font-variant-numeric: tabular-nums; min-width: 20px; text-align: center;
                        padding: 1px 7px; border-radius: 12px; background: color-mix(in srgb, var(--fg) 12%, transparent); opacity: 0.85; }
  /* Per-status colour marker; the status name carries the meaning, the dot only
     reinforces it (never colour alone). */
  .board-column-dot { width: 8px; height: 8px; border-radius: 50%; flex: none; background: color-mix(in srgb, var(--fg) 45%, transparent); }
  .board-column-dot[data-status="Ready"] { background: var(--accent, #8b5cf6); }
  .board-column-dot[data-status="Working"] { background: var(--warn, #f0ad4e); }
  .board-column-dot[data-status="Reviewable"] { background: var(--red); }
  .board-column-dot[data-status="Done"] { background: var(--green, #50fa7b); }
  /* Empty column: a dashed drop zone, not a generic empty-state line. Never
     intercepts pointer events — _dropIndex() measures .board-card only. */
  .board-column-empty { margin: auto 0; padding: 14px 8px; border: 1px dashed color-mix(in srgb, var(--fg) 18%, transparent);
                        border-radius: 8px; font-size: 11.5px; text-align: center; opacity: 0.5; pointer-events: none; }
  /* Loading skeleton — same geometry as a real card, so the first paint of the
     real board does not shift the layout. */
  .board-skel-card { height: 54px; border-radius: 8px; border: 1px solid var(--border);
                     background: color-mix(in srgb, var(--fg) 5%, transparent);
                     animation: board-skel-pulse 1.4s ease-in-out infinite; }
  @keyframes board-skel-pulse { 0%,100% { opacity: 0.45; } 50% { opacity: 0.85; } }
  @media (prefers-reduced-motion: reduce) { .board-skel-card { animation: none; } }
  .board-column-body { flex: 1; overflow-y: auto; padding: 9px; display: flex; flex-direction: column; gap: 8px; min-height: 40px; }
  .board-card { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; background: color-mix(in srgb, var(--fg) 2%, transparent);
                cursor: grab; box-sizing: border-box; transition: border-color .12s; }
  .board-card:hover { border-color: color-mix(in srgb, var(--fg) 30%, transparent); }
  .board-card.dragging { opacity: 0.45; cursor: grabbing; }
  .board-card-title { font-size: 13px; line-height: 1.35; word-break: break-word; }
  .board-card-desc { font-size: 11.5px; opacity: 0.6; margin-top: 4px; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
  .board-card-foot { display: flex; align-items: center; gap: 6px; margin-top: 8px; flex-wrap: wrap; }
  .board-chip { font-size: 10px; padding: 1px 7px; border-radius: 10px; border: 1px solid color-mix(in srgb, var(--fg) 16%, transparent);
                background: color-mix(in srgb, var(--fg) 6%, transparent); display: inline-flex; align-items: center; gap: 4px; }
  .board-chip.prio-high { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, transparent); background: color-mix(in srgb, var(--red) 12%, transparent); }
  .board-chip.prio-medium { color: var(--warn, #f0ad4e); border-color: color-mix(in srgb, var(--warn, #f0ad4e) 45%, transparent); background: color-mix(in srgb, var(--warn, #f0ad4e) 12%, transparent); }
  .board-chip.prio-low { opacity: 0.75; }
  .board-card-meta { font-size: 10px; opacity: 0.55; display: inline-flex; align-items: center; gap: 4px; }
  .board-card-src { margin-left: auto; font-size: 10px; opacity: 0.5; }
  .board-ai-pill { font-size: 10px; padding: 1px 7px; border-radius: 10px; display: inline-flex; align-items: center; gap: 4px;
                   color: var(--accent, #8b5cf6); border: 1px solid color-mix(in srgb, var(--accent, #8b5cf6) 45%, transparent);
                   background: color-mix(in srgb, var(--accent, #8b5cf6) 12%, transparent); }
  /* "In Queue: 2/5" — the ticket waits in the "Assign to AI" queue. */
  .queue-badge { display: inline-block; font-size: 10px; font-weight: 600; line-height: 1.5;
                 padding: 1px 7px; border-radius: 10px; white-space: nowrap;
                 color: var(--warn, #f0ad4e);
                 border: 1px solid color-mix(in srgb, var(--warn, #f0ad4e) 45%, transparent);
                 background: color-mix(in srgb, var(--warn, #f0ad4e) 14%, transparent); }
  .board-card.board-ai-running { border-color: color-mix(in srgb, var(--accent, #8b5cf6) 55%, transparent);
                   box-shadow: 0 0 0 1px color-mix(in srgb, var(--accent, #8b5cf6) 30%, transparent) inset; }
  .board-ai-pill .board-ai-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--accent, #8b5cf6); animation: board-ai-pulse 1.1s ease-in-out infinite; }
  @keyframes board-ai-pulse { 0%,100% { opacity: 0.35; } 50% { opacity: 1; } }
  .board-ai-box { display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 8px;
                  border: 1px solid color-mix(in srgb, var(--accent, #8b5cf6) 28%, transparent);
                  background: color-mix(in srgb, var(--accent, #8b5cf6) 6%, transparent); }
  .board-ai-box .board-card-meta { opacity: 0.75; }
  /* One-line verdict of the last finished run — top of the detail dialog. */
  .board-verdict { padding: 8px 10px; border-radius: 8px; display: flex; gap: 8px; align-items: center;
                   flex-wrap: wrap; font-size: 12px; border: 1px solid color-mix(in srgb, var(--fg) 16%, transparent);
                   background: color-mix(in srgb, var(--fg) 5%, transparent); }
  .board-verdict-label { font-weight: 600; }
  .board-verdict-text { flex: 1; min-width: 0; }
  .board-verdict-meta { font-size: 10px; opacity: 0.55; }
  .board-verdict--ok { color: var(--green, #50fa7b); border-color: color-mix(in srgb, var(--green, #50fa7b) 45%, transparent);
                       background: color-mix(in srgb, var(--green, #50fa7b) 10%, transparent); }
  .board-verdict--warn { color: var(--warn, #f0ad4e); border-color: color-mix(in srgb, var(--warn, #f0ad4e) 45%, transparent);
                         background: color-mix(in srgb, var(--warn, #f0ad4e) 10%, transparent); }
  .board-verdict--bad { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, transparent);
                        background: color-mix(in srgb, var(--red) 10%, transparent); }
  .board-verdict--neutral { color: var(--fg); border-color: color-mix(in srgb, var(--fg) 22%, transparent);
                            background: color-mix(in srgb, var(--fg) 6%, transparent); }
  /* Same verdict, compact, on the board card. */
  .board-chip.verdict-ok { color: var(--green, #50fa7b); border-color: color-mix(in srgb, var(--green, #50fa7b) 45%, transparent);
                           background: color-mix(in srgb, var(--green, #50fa7b) 12%, transparent); }
  .board-chip.verdict-warn { color: var(--warn, #f0ad4e); border-color: color-mix(in srgb, var(--warn, #f0ad4e) 45%, transparent);
                             background: color-mix(in srgb, var(--warn, #f0ad4e) 12%, transparent); }
  .board-chip.verdict-bad { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, transparent);
                            background: color-mix(in srgb, var(--red) 12%, transparent); }
  .board-chip.verdict-neutral { color: var(--fg); border-color: color-mix(in srgb, var(--fg) 22%, transparent);
                                background: color-mix(in srgb, var(--fg) 8%, transparent); }
  /* Live activity of the running stage — the ticket's window into the agent. */
  .board-ai-live { margin-top: 6px; padding: 8px 10px; border-radius: 8px; font-size: 11px;
                   border: 1px solid color-mix(in srgb, var(--accent, #8b5cf6) 22%, transparent);
                   background: color-mix(in srgb, var(--fg) 4%, transparent); }
  .board-ai-live-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
  .board-ai-live-note { font-size: 11px; opacity: 0.75; font-style: italic; }
  .board-ai-live-tool { font-family: var(--mono, ui-monospace, SFMono-Regular, Menlo, monospace); font-size: 10.5px;
                        white-space: pre-wrap; word-break: break-word; padding: 5px 7px; border-radius: 6px;
                        background: color-mix(in srgb, var(--fg) 7%, transparent); }
  .board-ai-live-tool .cmd { opacity: 0.9; }
  .board-ai-live-tool .slow { color: var(--warn, #f0ad4e); }
  .board-ai-live-out { margin-top: 5px; max-height: 140px; overflow: auto; opacity: 0.7;
                       font-family: var(--mono, ui-monospace, SFMono-Regular, Menlo, monospace); font-size: 10px;
                       white-space: pre-wrap; word-break: break-word; }
  .board-ai-live-text { margin-top: 6px; max-height: 220px; overflow: auto; white-space: pre-wrap;
                        word-break: break-word; line-height: 1.45; opacity: 0.9; }
  .board-ai-live-text.thinking { opacity: 0.55; font-style: italic; }
  .board-ai-live-label { font-size: 9.5px; text-transform: uppercase; letter-spacing: 0.06em; opacity: 0.45; margin-top: 7px; }
  .board-column-add { margin: 0 9px 9px; }
  .board-add-btn { width: 100%; text-align: left; font-family: inherit; font-size: 12px; padding: 7px 10px; border-radius: 7px;
                   border: 1px dashed color-mix(in srgb, var(--fg) 22%, transparent); background: transparent; color: var(--fg); opacity: 0.7; cursor: pointer; }
  .board-add-btn:hover { opacity: 1; border-color: color-mix(in srgb, var(--fg) 40%, transparent); }
  .board-composer textarea { width: 100%; box-sizing: border-box; resize: vertical; min-height: 52px; font-family: inherit; font-size: 13px;
                             padding: 8px; border-radius: 7px; border: 1px solid var(--border); background: var(--input-bg, var(--panel)); color: var(--fg); }
  .board-composer-actions { display: flex; gap: 6px; margin-top: 6px; }
  .board-empty { opacity: 0.4; font-size: 12px; text-align: center; padding: 14px 0; }
  .board-btn { font-family: inherit; font-size: 12px; padding: 5px 11px; border-radius: 6px; cursor: pointer;
               border: 1px solid var(--border); background: color-mix(in srgb, var(--fg) 6%, transparent); color: var(--fg);
               display: inline-flex; align-items: center; gap: 6px; }
  .board-btn:hover { border-color: color-mix(in srgb, var(--fg) 32%, transparent); }
  .board-btn.primary { color: var(--red); background: color-mix(in srgb, var(--red) 8%, transparent); border-color: color-mix(in srgb, var(--red) 30%, transparent); }
  .board-btn.primary:hover { background: color-mix(in srgb, var(--red) 14%, var(--panel)); border-color: var(--red); }
  /* Toolbar toggle in its "archive is open" state — same visual language as the
     other active tool buttons, so the current view is always readable. */
  .board-btn.active { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, transparent);
                      background: color-mix(in srgb, var(--red) 12%, transparent); }
  .board-btn:focus-visible { outline: 2px solid var(--red); outline-offset: 2px; }
  /* Archive view — shares the toolbar's capped, centered content width so it
     lines up with the columns it replaces. */
  .board-archive { flex: 1; min-height: 0; overflow-y: auto; padding: 4px 2px 2px;
                   width: 100%; max-width: min(1400px, 94vw); margin-left: auto; margin-right: auto; box-sizing: border-box; }
  .board-archive[hidden] { display: none; }
  .board-archive-head { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; padding: 2px 2px 10px; }
  .board-archive-heading { margin: 0; font-size: 13px; font-weight: 600; letter-spacing: 0.02em; }
  .board-archive-hint { font-size: 11px; opacity: 0.55; }
  .board-archive-list { display: flex; flex-direction: column; gap: 8px; }
  .board-archive-row { display: flex; align-items: center; gap: 8px; padding: 10px 12px; min-height: 44px;
                       border: 1px solid var(--border); border-radius: 8px; cursor: pointer; box-sizing: border-box;
                       background: color-mix(in srgb, var(--fg) 3%, transparent); transition: border-color .12s, background .12s; }
  .board-archive-row:hover { border-color: color-mix(in srgb, var(--fg) 32%, transparent);
                             background: color-mix(in srgb, var(--fg) 6%, transparent); }
  .board-archive-row:focus-visible { outline: 2px solid var(--red); outline-offset: 2px; }
  .board-archive-title { font-size: 13px; line-height: 1.35; word-break: break-word; flex: 1; min-width: 0; }
  .board-archive-col { font-size: 10px; padding: 1px 7px; border-radius: 12px; opacity: 0.8; white-space: nowrap;
                       background: color-mix(in srgb, var(--fg) 10%, transparent); }
  .board-archive-restore { flex-shrink: 0; }
  .board-column-head .board-archive-all { margin-left: auto; height: 24px; padding: 0 8px; font-size: 10.5px; line-height: 1; border-radius: 6px; }
  .board-icon-btn { background: var(--bg); color: var(--fg); border: 1px solid var(--fg); width: 24px; height: 24px; border-radius: 4px;
                    cursor: pointer; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; }
  .board-icon-btn:hover { background: var(--fg); color: var(--bg); }
  .board-head-tools { display: flex; align-items: center; gap: 7px; }
  /* detail dialog. Sized via class (not inline styles) so the fullscreen
     enter/exit cycle can add/remove its inline overrides cleanly. */
  .board-detail-content { width: min(620px, 94vw); max-height: 88vh; display: flex; flex-direction: column; }
  .board-detail-body { display: flex; flex-direction: column; gap: 12px; overflow-y: auto; max-height: 70vh; padding: 4px 2px; }
  #board-detail-modal.${FS_CLASS} .board-detail-body { max-height: none; flex: 1; }
  .board-field { display: flex; flex-direction: column; gap: 4px; }
  .board-field label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; opacity: 0.6; }
  .board-input, .board-textarea, .board-select { width: 100%; box-sizing: border-box; font-family: inherit; font-size: 13px; padding: 7px 9px;
                 border-radius: 6px; border: 1px solid var(--border); background: var(--input-bg, var(--panel)); color: var(--fg); }
  .board-textarea { resize: vertical; min-height: 84px; }
  /* Skill picker — a search field over a real dropdown, wearing the same
     chrome as the other in-app menus. Positioned absolutely rather than
     fixed: the 1.25x UI scale uses the CSS zoom property, which skews the
     viewport coordinates a fixed popup would need. */
  .bd-skill-combo { position: relative; flex: 1; min-width: 0; }
  .bd-skill-combo .board-input { padding-right: 28px; }
  .bd-skill-caret { position: absolute; right: 6px; top: 50%; transform: translateY(-50%);
                 display: flex; align-items: center; justify-content: center; width: 20px; height: 20px;
                 padding: 0; border: none; border-radius: 4px; background: none; color: var(--fg);
                 opacity: 0.45; cursor: pointer; }
  .bd-skill-caret:hover { opacity: 0.9; background: color-mix(in srgb, var(--fg) 10%, transparent); }
  .bd-skill-menu { position: absolute; top: calc(100% + 4px); left: 0; right: 0; z-index: 50;
                 max-height: 220px; overflow-y: auto; padding: 4px; background: var(--panel, var(--bg));
                 border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 6px 20px rgba(0,0,0,0.22); }
  .bd-skill-menu[hidden] { display: none; }
  /* Inline variant: the list is part of the layout instead of an overlay that
     hangs off the input. A dedicated manager window can then show a screenful
     of skills at once, and nothing gets clipped by the dialog's edge. */
  .bd-skill-combo.bd-skill-inline { display: flex; flex-direction: column; gap: 6px; flex: 1; min-height: 0; }
  .bd-skill-menu.bd-skill-menu-inline { position: static; max-height: none; flex: 1; min-height: 0;
                 box-shadow: none; background: color-mix(in srgb, var(--fg) 3%, transparent); }
  .bd-skill-opt { display: flex; flex-direction: column; gap: 1px; padding: 5px 8px; border-radius: 5px; cursor: pointer; }
  .bd-skill-opt:hover, .bd-skill-opt.active { background: color-mix(in srgb, var(--fg) 10%, transparent); }
  .bd-skill-opt-name { font-size: 12.5px; }
  .bd-skill-opt-hint { font-size: 10.5px; opacity: 0.55; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .bd-skill-menu-empty { padding: 7px 8px; font-size: 12px; opacity: 0.5; }
  .board-row { display: flex; gap: 10px; } .board-row > * { flex: 1; }
  .board-section-title { font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; opacity: 0.6; margin-top: 4px; border-top: 1px solid var(--border); padding-top: 10px; }
  .board-attachments { display: flex; flex-wrap: wrap; gap: 10px; }
  .board-attachment { position: relative; width: 120px; border: 1px solid var(--border); border-radius: 8px;
                 padding: 6px; background: color-mix(in srgb, var(--fg) 2%, transparent); }
  .board-attachment-img { display: block; width: 100%; height: 84px; object-fit: cover; border-radius: 5px;
                 border: 1px solid var(--border); background: color-mix(in srgb, var(--fg) 4%, transparent); }
  .board-attachment-meta { display: flex; flex-direction: column; gap: 1px; margin-top: 4px; }
  .board-attachment-name { font-size: 11px; opacity: 0.85; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .board-attachment-size { font-size: 10px; opacity: 0.5; }
  .board-attachment-del { position: absolute; top: 4px; right: 4px; border: none; border-radius: 5px;
                 padding: 1px 5px; cursor: pointer; font-size: 11px; line-height: 1.6;
                 background: color-mix(in srgb, var(--bg) 70%, transparent); opacity: 0.7; }
  .board-attachment-del:hover { opacity: 1; background: color-mix(in srgb, var(--red) 18%, var(--bg)); }
  .board-comment { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; background: color-mix(in srgb, var(--fg) 2%, transparent); }
  .board-comment-head { display: flex; align-items: center; gap: 6px; font-size: 11px; opacity: 0.7; margin-bottom: 3px; }
  .board-comment-author { font-weight: 600; opacity: 0.9; }
  /* Stage stats sit on their OWN row. In the head they had to fight the author,
     timestamp and delete button for width, and a squeezed flex row broke the
     values mid-number ("59/" above "100"). */
  .board-comment-stats { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; margin: 0 0 6px; }
  .board-stat { font-size: 10px; line-height: 1.6; white-space: nowrap; padding: 0 6px; border-radius: 9px;
                font-variant-numeric: tabular-nums; opacity: 0.75;
                border: 1px solid color-mix(in srgb, var(--fg) 12%, transparent);
                background: color-mix(in srgb, var(--fg) 4%, transparent); }
  /* The money figure is what the eye goes looking for — let it read as a value. */
  .board-stat--cost { opacity: 0.95; font-weight: 600;
                      color: var(--accent, #8b5cf6);
                      border-color: color-mix(in srgb, var(--accent, #8b5cf6) 35%, transparent);
                      background: color-mix(in srgb, var(--accent, #8b5cf6) 10%, transparent); }
  /* Round budget exhausted — the run was cut off, not finished. */
  .board-stat--capped { color: var(--red); opacity: 1;
                        border-color: color-mix(in srgb, var(--red) 40%, transparent);
                        background: color-mix(in srgb, var(--red) 10%, transparent); }
  .board-comment-tools { flex-basis: 100%; font-size: 10px; opacity: 0.45; line-height: 1.5;
                         word-break: break-word; }
  .board-comment-body { font-size: 13px; white-space: pre-wrap; word-break: break-word; }
  /* rendered markdown (comments + description) */
  .board-md { font-size: 13px; line-height: 1.5; word-break: break-word; white-space: normal; }
  .board-md > *:first-child { margin-top: 0; }
  .board-md > *:last-child { margin-bottom: 0; }
  .board-md p { margin: 0 0 8px; }
  .board-md ul, .board-md ol { margin: 4px 0 8px; padding-left: 20px; }
  .board-md li { margin: 2px 0; }
  .board-md h1, .board-md h2, .board-md h3, .board-md h4 { margin: 10px 0 6px; line-height: 1.25; font-weight: 650; }
  .board-md h1 { font-size: 16px; } .board-md h2 { font-size: 15px; } .board-md h3 { font-size: 14px; } .board-md h4 { font-size: 13px; }
  .board-md code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px;
                   background: color-mix(in srgb, var(--fg) 9%, transparent); padding: 1px 5px; border-radius: 4px; }
  .board-md pre { background: color-mix(in srgb, var(--fg) 7%, transparent); border: 1px solid var(--border);
                  border-radius: 8px; padding: 10px; overflow-x: auto; margin: 6px 0; position: relative; }
  .board-md pre code { background: none; padding: 0; font-size: 12px; }
  .board-md pre .run-code, .board-md pre .edit-code, .board-md pre .copy-code { display: none; } /* not wired in tickets */
  .board-md blockquote { margin: 6px 0; padding: 2px 10px; border-left: 3px solid var(--border); opacity: 0.85; }
  .board-md a { color: var(--accent, #8b5cf6); text-decoration: underline; }
  .board-md table { border-collapse: collapse; margin: 6px 0; display: block; overflow-x: auto; }
  .board-md th, .board-md td { border: 1px solid var(--border); padding: 4px 8px; font-size: 12px; }
  .board-md hr { border: none; border-top: 1px solid var(--border); margin: 10px 0; }
  #bd-desc-view { border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px;
                  background: color-mix(in srgb, var(--fg) 2%, transparent); }
  .board-md-edit { float: right; font-family: inherit; font-size: 11px; text-transform: none; letter-spacing: 0;
                   background: none; border: none; color: var(--fg); opacity: 0.55; cursor: pointer; padding: 0; }
  .board-md-edit:hover { opacity: 1; }
  .board-comment-del { margin-left: auto; cursor: pointer; opacity: 0.4; background: none; border: none; color: var(--fg); font-size: 13px; }
  .board-comment-del:hover { opacity: 1; color: var(--red); }
  /* Long agent comments start collapsed; "Show more" reveals the full text. */
  .board-comment-body.collapsible.collapsed { max-height: 220px; overflow: hidden; position: relative; }
  .board-comment-body.collapsible.collapsed::after { content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 44px;
                    background: linear-gradient(transparent, var(--panel)); pointer-events: none; }
  .board-comment-toggle { margin-top: 4px; font-family: inherit; font-size: 11px; background: none; border: none; padding: 0;
                    color: var(--accent, #8b5cf6); cursor: pointer; opacity: 0.85; }
  .board-comment-toggle:hover { opacity: 1; text-decoration: underline; }
  .board-links { display: flex; flex-direction: column; gap: 6px; }
  .board-link-row { display: flex; align-items: center; gap: 8px; padding: 6px 10px; border: 1px solid var(--border); border-radius: 8px;
                    background: color-mix(in srgb, var(--fg) 2%, transparent); cursor: pointer; transition: border-color .12s; }
  .board-link-row:hover { border-color: color-mix(in srgb, var(--fg) 30%, transparent); }
  .board-link-kind { font-size: 10px; opacity: 0.6; white-space: nowrap; }
  .board-link-title { font-size: 12.5px; flex: 1; word-break: break-word; }
  .board-history { display: flex; flex-direction: column; gap: 6px; }
  .board-hist-row { font-size: 11.5px; opacity: 0.75; display: flex; gap: 6px; }
  .board-hist-dot { color: var(--accent, var(--red)); }
  .board-hist-time { margin-left: auto; opacity: 0.6; white-space: nowrap; }
  /* "New group" dialog (replaces the old browser prompt()) */
  .board-group-content { width: min(440px, 94vw); display: flex; flex-direction: column; }
  .board-group-body { display: flex; flex-direction: column; gap: 12px; padding: 4px 2px; }
  .board-group-hint { font-size: 11px; opacity: 0.55; line-height: 1.45; word-break: break-all; }
  .board-group-error { font-size: 12px; color: var(--red); min-height: 15px; }
  .board-folder-suggest { display: flex; flex-wrap: wrap; gap: 5px; max-height: 92px; overflow-y: auto; }
  .board-folder-chip { font-size: 11px; padding: 2px 9px; border-radius: 10px; cursor: pointer; font-family: inherit;
                       border: 1px solid color-mix(in srgb, var(--fg) 16%, transparent);
                       background: color-mix(in srgb, var(--fg) 5%, transparent); color: var(--fg); }
  .board-folder-chip:hover { border-color: var(--accent, #8b5cf6); color: var(--accent, #8b5cf6); }
  .board-folder-chip.used { opacity: 0.45; }
  .board-folder-chip.selected { border-color: var(--accent, #8b5cf6); color: var(--accent, #8b5cf6);
                                background: color-mix(in srgb, var(--accent, #8b5cf6) 10%, transparent); }
  /* "Groups" toolbar menu — every group with its workspace, plus new/manage */
  .board-groups-menu { position: fixed; z-index: 10000; min-width: 260px; max-width: 380px;
                       max-height: 360px; overflow-y: auto; padding: 5px;
                       background: var(--bg-elev, var(--bg)); color: var(--fg);
                       border: 1px solid color-mix(in srgb, var(--fg) 18%, transparent);
                       border-radius: 8px; box-shadow: 0 10px 28px rgba(0,0,0,.32); }
  /* 44px min-height: these rows are the primary touch targets of the menu. */
  .board-groups-opt { display: flex; align-items: center; gap: 8px; padding: 8px;
                      border-radius: 6px; cursor: pointer; font-size: 12.5px; min-height: 40px; }
  .board-groups-opt:hover { background: color-mix(in srgb, var(--fg) 10%, transparent); }
  .board-groups-opt:focus-visible { outline: 2px solid var(--accent, #8b5cf6); outline-offset: -2px; }
  .board-groups-opt .board-chip-group { margin: 0; }
  .board-groups-count { margin-left: auto; font-size: 11px; opacity: 0.6; white-space: nowrap; }
  /* The workspace line under each group — the whole point of the menu, so it
     is always visible instead of hiding in a tooltip. */
  .board-groups-ws { padding: 0 8px 8px 8px; font-size: 10.5px; opacity: 0.62; line-height: 1.4;
                     font-family: ui-monospace, SFMono-Regular, Menlo, monospace; word-break: break-all; }
  .board-groups-sep { height: 1px; margin: 5px 2px; background: color-mix(in srgb, var(--fg) 14%, transparent); }
  .board-groups-empty { padding: 8px; font-size: 12px; opacity: 0.55; line-height: 1.45; }
  /* Group-skills window. Sized to actually show the catalog (the 440px "New
     group" box was too cramped to read a skill name plus its hint), and it
     drags/resizes like every other window, so these are defaults, not limits. */
  .board-gskills-content { width: min(620px, 94vw); height: min(560px, 84vh);
                           display: flex; flex-direction: column; }
  .board-gskills-body { flex: 1; min-height: 0; display: flex; flex-direction: column; gap: 12px; padding: 4px 2px; }
  .board-gskills-chips { display: flex; flex-wrap: wrap; gap: 6px; max-height: 92px; overflow-y: auto; }
  .board-gskills-field { flex: 1; min-height: 0; }
  .board-gskills-picker { flex: 1; min-height: 0; display: flex; }

  /* Group manager window: the full list of groups on the left, the selected
     group's workspace + skills on the right. Dense two-pane layout — this is
     an operator tool, not a marketing page, so 8-16px spacing throughout. */
  .board-gmgr-content { width: min(880px, 96vw); height: min(600px, 86vh);
                        display: flex; flex-direction: column; }
  .board-gmgr-body { flex: 1; min-height: 0; display: flex; gap: 12px; padding: 4px 2px; }
  .board-gmgr-list { width: 240px; flex: none; display: flex; flex-direction: column; gap: 8px; min-height: 0; }
  .board-gmgr-items { flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 4px;
                      border: 1px solid var(--border, #ffffff26); border-radius: 8px; padding: 6px; }
  .board-gmgr-item { display: flex; align-items: center; gap: 8px; padding: 8px; border-radius: 6px;
                     cursor: pointer; border: 1px solid transparent; min-height: 44px; }
  .board-gmgr-item:hover { background: color-mix(in srgb, var(--fg) 8%, transparent); }
  .board-gmgr-item:focus-visible { outline: 2px solid var(--accent, #8b5cf6); outline-offset: -2px; }
  .board-gmgr-item.selected { background: color-mix(in srgb, var(--accent, #8b5cf6) 16%, transparent);
                              border-color: color-mix(in srgb, var(--accent, #8b5cf6) 55%, transparent); }
  .board-gmgr-item .board-chip-group { margin: 0; }
  .board-gmgr-meta { margin-left: auto; font-size: 11px; opacity: 0.65; white-space: nowrap; }
  .board-gmgr-empty { padding: 10px; font-size: 12px; opacity: 0.55; line-height: 1.5; }
  .board-gmgr-detail { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 12px;
                       overflow-y: auto; padding-right: 2px; }
  .board-gmgr-detail .board-field { gap: 5px; }
  .board-gmgr-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .board-gmgr-ws-state { font-size: 11px; line-height: 1.45; word-break: break-all; }
  .board-gmgr-ws-state.ok { color: var(--green, #10b981); }
  .board-gmgr-ws-state.bad { color: var(--red, #ef4444); }
  .board-gmgr-path { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px;
                     opacity: 0.8; word-break: break-all; }
  .board-gmgr-placeholder { margin: auto; text-align: center; font-size: 13px; opacity: 0.5;
                            line-height: 1.6; padding: 24px; }
  .board-gmgr-danger { color: var(--red, #ef4444); border-color: color-mix(in srgb, var(--red, #ef4444) 45%, transparent); }
  `;
  const style = document.createElement('style');
  style.id = 'board-styles';
  style.textContent = css;
  document.head.appendChild(style);
  _stylesInjected = true;
}

// ---------------------------------------------------------------------------
// SVG snippets
// ---------------------------------------------------------------------------

const _KANBAN_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px"><rect x="3" y="3" width="5" height="18" rx="1"/><rect x="10" y="3" width="5" height="12" rx="1"/><rect x="17" y="3" width="5" height="8" rx="1"/></svg>';
const _REFRESH_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 4v6h-6"/><path d="M1 20v-6h6"/><path d="M3.51 9a9 9 0 0114.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0020.49 15"/></svg>';
const _FS_SVG = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3M8 21H5a2 2 0 0 1-2-2v-3m18 0v3a2 2 0 0 1-2 2h-3"/></svg>';

// ---------------------------------------------------------------------------
// Open / close / fullscreen (shared window chrome)
// ---------------------------------------------------------------------------

function _isVisible() {
  const m = document.getElementById(MODAL_ID);
  return !!m && !m.classList.contains('hidden') && m.style.display !== 'none';
}

export function openPanel() {
  const existing = document.getElementById(MODAL_ID);
  if (existing) {
    // restore from a minimized/hidden state, or just bring to front
    existing.classList.remove('hidden');
    existing.style.display = '';
    _bringToFront();
    return;
  }
  _injectStyles();
  _open = true;
  _detailId = null;
  _composerStatus = null;
  document.getElementById('tool-board-btn')?.classList.add('active');
  document.getElementById('rail-board')?.classList.add('active');

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = MODAL_ID;
  // Header holds only the title + window controls (the `_` minimize button is
  // auto-injected next to close by modalManager's _scanAndWire). The primary
  // "+ New ticket" action sits on its own toolbar row directly under the title,
  // so all five columns begin below it at the same height.
  modal.innerHTML = `
    <div class="modal-content board-modal-content">
      <div class="modal-header">
        <h4 style="margin:0;margin-right:auto;">${_KANBAN_SVG}Board</h4>
        <div class="board-head-tools">
          <button class="close-btn" id="board-close-btn" title="Close">✖</button>
        </div>
      </div>
      <div class="board-toolbar">
        <button class="board-btn primary" id="board-new-btn">+ New ticket</button>
        <select class="board-select" id="board-group-filter" title="Filter by group"
                style="width:auto;min-width:130px;font-size:12px;padding:5px 8px;"></select>
        <button class="board-btn" id="board-groups-btn"
                title="Groups — each group's workspace, folder and default skills">🗂 Groups</button>
        <button class="board-btn" id="board-archive-btn" aria-expanded="false"
                title="Archive — tickets moved out of the board">🗄 Archive</button>
      </div>
      <div class="board-columns" id="board-columns"></div>
      <div class="board-archive" id="board-archive" hidden></div>
    </div>`;
  document.body.appendChild(modal);

  const content = modal.querySelector('.modal-content');
  const header = modal.querySelector('.modal-header');

  // Shared window chrome: header-drag + L/R dock + top-edge fullscreen snap.
  // enableFullscreen:true opts this window into the drag-to-top-edge maximize.
  makeWindowDraggable(modal, {
    content,
    header,
    fsClass: FS_CLASS,
    enableFullscreen: true,
    skipSelector: 'button, input, select, textarea, .close-btn, .board-btn, .board-icon-btn',
    onEnterFullscreen: () => _enterFullscreen(content),
    onExitFullscreen: (cx, cy) => _exitFullscreen(content, cx, cy),
  });

  document.getElementById('board-close-btn').addEventListener('click', () => closePanel());
  document.getElementById('board-new-btn').addEventListener('click', () => _createAndOpenTicket('New'));
  document.getElementById('board-group-filter').addEventListener('change', (e) => {
    const v = e.target.value;
    _groupFilter = v === '__all__' ? null : v;
    // The archive honours the same group filter, so re-render whichever view
    // is on screen (the columns are hidden while the archive is open).
    if (_archiveOpen) _renderArchive();
    else _renderBoard();
  });
  const groupsBtn = document.getElementById('board-groups-btn');
  groupsBtn.addEventListener('click', () => _toggleGroupsMenu(groupsBtn));
  document.getElementById('board-archive-btn').addEventListener('click', () => { _toggleArchive(); });
  // Double-click the header (title bar) to toggle fullscreen — a familiar
  // desktop gesture and the discoverable counterpart to the top-edge drag.
  header.addEventListener('dblclick', (e) => {
    if (e.target.closest('button, input, select, textarea')) return;
    _toggleFullscreen(content);
  });
  document.addEventListener('keydown', _onKeydown);

  _ensureRegistered();
  _bringToFront();
  _renderLoading();
  _fetchTickets().then(() => { _renderBoard(); });
  _scheduleLivePoll();
}

export function closePanel(direction) {
  if (direction === 'down') {
    try { Modals.minimize(MODAL_ID); return; } catch (_) {}
  }
  _forceClose();
}

function _forceClose() {
  _open = false;
  _archiveOpen = false;   // a reopened board always starts on the columns
  if (_livePollTimer) { clearTimeout(_livePollTimer); _livePollTimer = null; }
  document.removeEventListener('keydown', _onKeydown);
  document.getElementById('tool-board-btn')?.classList.remove('active');
  document.getElementById('rail-board')?.classList.remove('active');
  _closeGroupsMenu();   // lives on <body>, so it would outlive the board window
  // Closing the whole board window dismisses the detail dialog too, so it goes
  // through the same routine (and never leaves a stale placeholder marker).
  _handleCloseTicketModal();
  _detailId = null;
  const m = document.getElementById(MODAL_ID);
  if (m) m.remove();
  try { if (Modals.unregister) Modals.unregister(MODAL_ID); } catch (_) {}
}

export function togglePanel() {
  if (_isVisible()) closePanel();
  else openPanel();   // opens fresh or restores a minimized window
}

export function isPanelOpen() { return _isVisible(); }

function _bringToFront() {
  try {
    if (Modals.bringToFront) { Modals.bringToFront(MODAL_ID); return; }
  } catch (_) {}
  const m = document.getElementById(MODAL_ID);
  if (m) m.style.zIndex = '251';
}

// ---- fullscreen (documentLibrary pattern) ----
// Fill styles are applied with `important` priority so they win even if the
// window was previously edge-docked (dock CSS uses !important) or drag-styled.
const _FILL = {
  position: 'fixed', left: '0', top: '0', right: '0', bottom: '0',
  width: '100vw', 'max-width': '100vw', height: '100vh', 'max-height': '100vh',
  'border-radius': '0', margin: '0', transform: 'none',
};

// Element-based variants so the detail dialog can reuse the exact same
// fullscreen behavior as the board window (the board wrappers below pass
// their own modal).
function _enterFullscreenEl(modal, content) {
  if (!content || (modal && modal.classList.contains(FS_CLASS))) return;
  if (modal) {
    // Leaving fullscreen from a docked state is undefined — drop any dock first.
    modal.classList.remove('modal-left-docked', 'modal-right-docked', 'email-snap-left');
    modal.classList.add(FS_CLASS);
  }
  for (const [k, v] of Object.entries(_FILL)) content.style.setProperty(k, v, 'important');
}

function _exitFullscreenEl(modal, content, cx, cy) {
  if (!content || (modal && !modal.classList.contains(FS_CLASS))) return;
  if (modal) modal.classList.remove(FS_CLASS);
  for (const k of Object.keys(_FILL)) content.style.removeProperty(k);
  const r0 = content.getBoundingClientRect();
  const w = r0.width || Math.min(1100, window.innerWidth * 0.92);
  const px = (cx == null ? window.innerWidth / 2 : cx);
  const py = (cy == null ? Math.min(80, window.innerHeight * 0.1) : cy);
  content.style.position = 'fixed';
  content.style.left = Math.max(8, px - w / 2) + 'px';
  content.style.top = Math.max(8, py - 20) + 'px';
}

function _enterFullscreen(content) {
  _enterFullscreenEl(document.getElementById(MODAL_ID), content);
}

function _exitFullscreen(content, cx, cy) {
  _exitFullscreenEl(document.getElementById(MODAL_ID), content, cx, cy);
}

function _toggleFullscreen(content) {
  const modal = document.getElementById(MODAL_ID);
  if (modal && modal.classList.contains(FS_CLASS)) _exitFullscreen(content, null, null);
  else _enterFullscreen(content);
}

function _onKeydown(e) {
  if (e.key !== 'Escape') return;
  if (_detailId) {
    const dm = document.getElementById('board-detail-modal');
    if (dm && dm.classList.contains(FS_CLASS)) {
      _exitFullscreenEl(dm, dm.querySelector('.modal-content'), null, null);
      return;
    }
    _handleCloseTicketModal();
    return;
  }
  if (document.getElementById('board-composer-active')) { _cancelComposer(); return; }
  const modal = document.getElementById(MODAL_ID);
  if (modal && modal.classList.contains(FS_CLASS)) { _exitFullscreen(modal.querySelector('.modal-content'), null, null); return; }
  closePanel();
}

function _ensureRegistered() {
  try {
    if (Modals.isRegistered && Modals.isRegistered(MODAL_ID)) return;
    if (Modals.register) {
      Modals.register(MODAL_ID, {
        railBtnId: 'rail-board',
        sidebarBtnId: 'tool-board-btn',
        restoreFn: () => { openPanel(); },
        closeFn: () => { _forceClose(); },
      });
    }
  } catch (_) {}
}

async function refresh() {
  await _fetchTickets();
  if (document.getElementById(MODAL_ID)) _renderBoard();
}

// ---------------------------------------------------------------------------
// Render board
// ---------------------------------------------------------------------------

function _renderLoading() {
  const cols = document.getElementById('board-columns');
  if (!cols) return;
  // A skeleton of the real layout, not a centered line of text: the five
  // columns render at their final size and position, so nothing jumps when the
  // cards arrive (no layout shift). It is explicitly NOT a morph target —
  // _renderBoard() drops it via the data-board-placeholder flag below before
  // the first real paint, so no placeholder text node can survive into a column.
  let html = '';
  for (const status of STATUSES) {
    let skel = '';
    for (let i = 0; i < 3; i++) skel += '<div class="board-skel-card"></div>';
    html += `
      <div class="board-column" data-status="${status}">
        <div class="board-column-head">
          <span class="board-column-dot" data-status="${status}"></span>
          <span class="board-column-name">${_esc(status)}</span>
          <span class="board-column-count">–</span>
        </div>
        <div class="board-column-body" data-status="${status}">${skel}</div>
      </div>`;
  }
  _renderInto(cols, html);
  cols.setAttribute('aria-busy', 'true');
  cols.dataset.boardPlaceholder = '1';
}

// The group filter select lives in the (static) toolbar; its options follow
// the group list, so refresh them on every board render.
function _renderGroupFilter() {
  const sel = document.getElementById('board-group-filter');
  if (!sel) return;
  const current = _groupFilter === null ? '__all__' : _groupFilter;
  let html = `<option value="__all__">All groups</option><option value="">No group</option>`;
  for (const g of _groups) {
    html += `<option value="${_esc(g.name)}">${_esc(g.name)}</option>`;
  }
  sel.innerHTML = html;
  sel.value = [...sel.options].some(o => o.value === current) ? current : '__all__';
  if (sel.value === '__all__' && _groupFilter !== null) _groupFilter = null; // filtered group vanished
}

function _groupByName(name) {
  const n = String(name || '').toLowerCase();
  return n ? _groups.find(g => String(g.name || '').toLowerCase() === n) : null;
}

function _matchesGroupFilter(t) {
  if (_groupFilter === null) return true;
  if (_groupFilter === '') return !t.group;
  return String(t.group || '').toLowerCase() === _groupFilter.toLowerCase();
}

// ---------------------------------------------------------------------------
// Incremental DOM helpers
//
// Every one of these writes to the DOM only when the value it is given
// actually differs from what is already there. Re-rendering a whole container
// with innerHTML destroys and recreates its subtree, which resets the scroll
// position of every scrollable box inside it — that is exactly the bug these
// exist to avoid. Callers diff the DATA first (against the last rendered
// ticket) and only then touch a node, so an unchanged refresh performs no DOM
// write at all.
// ---------------------------------------------------------------------------

// "Scrolled to the bottom" tolerance in px. A stream that is being followed
// rarely sits at an exact 0 remainder (sub-pixel layout, a half-rendered
// line), so anything within this distance counts as "at the end".
const _FOLLOW_BOTTOM_PX = 20;

function _isAtBottom(el) {
  if (!el) return false;
  return el.scrollHeight - el.scrollTop - el.clientHeight <= _FOLLOW_BOTTOM_PX;
}

// Run `fn` and put the container back where the user had it. Used for the
// parts that genuinely have to be rebuilt: without this the rebuild silently
// scrolls the user back to the top mid-read.
function _keepScroll(el, fn) {
  if (!el) { fn(); return; }
  const follow = _isAtBottom(el);
  const top = el.scrollTop;
  fn();
  el.scrollTop = follow ? el.scrollHeight : top;
}

// A growing text stream (agent output, tool tail). When the new text merely
// extends the old one, only the delta is appended, so no existing text node is
// touched and the browser has no reason to move the scrollbar. Follow-bottom:
// a pane the user had scrolled to the end stays at the end, a pane they had
// scrolled up in keeps its exact offset even as lines arrive.
function _setStreamText(el, next) {
  if (!el) return false;
  const s = next == null ? '' : String(next);
  const cur = el.textContent;
  if (cur === s) return false;
  const follow = _isAtBottom(el);
  const top = el.scrollTop;
  if (s.length > cur.length && s.startsWith(cur)) {
    el.appendChild(document.createTextNode(s.slice(cur.length)));   // append-only
  } else {
    el.textContent = s;
  }
  el.scrollTop = follow ? el.scrollHeight : top;
  return true;
}

// ---------------------------------------------------------------------------
// _morph — apply a freshly rendered template to the LIVE DOM in place.
//
// The rule that makes this safe: an attribute, a text node or a control value
// is written only when the TEMPLATE's value for it changed since the last
// render. Anything the running UI put there itself (a drag position, a toggled
// `display`, a disabled button, the user's half-typed comment) therefore
// survives, and an update that carries no new information performs no DOM
// write whatsoever.
//
// List children are matched by their stable `data-id`, so existing comments,
// log rows, attachments and board cards are reused as-is and new ones are
// inserted around them instead of the whole list being rebuilt.
// ---------------------------------------------------------------------------

const _tmplAttrs = new WeakMap();   // live el -> attributes as last rendered
const _tmplText = new WeakMap();    // live leaf -> text as last rendered
const _tmplValue = new WeakMap();   // live control -> value as last rendered
const _tmplHtml = new WeakMap();    // live keyed item -> its whole template html

// Subtrees the templates do not own: the skill picker is mounted imperatively
// and holds the user's query, and an open composer holds a half-typed title.
function _isProtectedSubtree(el) {
  if (el.id === 'bd-skill-picker') return true;
  if (_composerStatus && el.classList && el.classList.contains('board-column-add')
      && el.dataset && el.dataset.status === _composerStatus) return true;
  return false;
}

function _isControl(el) {
  const n = el.nodeName;
  return n === 'INPUT' || n === 'TEXTAREA' || n === 'SELECT';
}

// Record a freshly created subtree as "exactly what the template says", so the
// next morph diffs against the right baseline.
function _stamp(el) {
  const attrs = {};
  for (const a of el.attributes) attrs[a.name] = a.value;
  _tmplAttrs.set(el, attrs);
  if (_isControl(el)) _tmplValue.set(el, el.value);
  else if (!el.firstElementChild) _tmplText.set(el, el.textContent);
  for (const c of el.children) _stamp(c);
}

function _adoptNode(next) {
  const node = next.cloneNode(true);
  _stamp(node);
  return node;
}

function _morphAttrs(live, next) {
  const prev = _tmplAttrs.get(live) || {};
  const now = {};
  for (const a of next.attributes) {
    now[a.name] = a.value;
    // `value`/`selected` are handled through the control path: setting the
    // attribute on a control the user has touched does nothing in a browser
    // (the dirty-value flag wins) and would only desync our baseline.
    if (a.name === 'value' && _isControl(live)) continue;
    if (prev[a.name] !== a.value) live.setAttribute(a.name, a.value);
  }
  for (const name of Object.keys(prev)) {
    if (!(name in now) && live.hasAttribute(name)) live.removeAttribute(name);
  }
  _tmplAttrs.set(live, now);
}

// A control is overwritten only when the template's value changed AND the
// control still holds what we last rendered into it — a focused or edited
// field keeps the user's text and caret.
function _morphControl(live, next) {
  const nv = next.value;
  const prev = _tmplValue.get(live);
  _tmplValue.set(live, nv);
  if (prev === nv) return;
  if (typeof document !== 'undefined' && document.activeElement === live) return;
  if (prev !== undefined && live.value !== prev) return;   // unsaved user edit
  if (live.value !== nv) live.value = nv;
}

function _morph(live, next) {
  if (live.nodeName !== next.nodeName) {
    const node = _adoptNode(next);
    live.replaceWith(node);
    return node;
  }
  _morphAttrs(live, next);

  if (live.nodeName === 'SELECT') {
    _morphChildren(live, next);      // options are stateless markup
    _morphControl(live, next);
    return live;
  }
  if (_isControl(live)) { _morphControl(live, next); return live; }
  if (_isProtectedSubtree(live)) return live;

  if (!next.firstElementChild) {
    // Text leaf. Streams append their delta; everything else is one textContent
    // write, and only when the template text actually changed.
    const txt = next.textContent;
    if (live.dataset && live.dataset.liveScroll !== undefined) {
      _setStreamText(live, txt);
      _tmplText.set(live, txt);
      return live;
    }
    if (_tmplText.get(live) !== txt || live.firstElementChild) {
      live.textContent = txt;
      _tmplText.set(live, txt);
    }
    return live;
  }
  _morphChildren(live, next);
  return live;
}

function _morphChildren(live, next) {
  const nextKids = [...next.children];
  const keyed = nextKids.length > 0 && nextKids.every(k => k.dataset && k.dataset.id);

  if (!keyed) {
    const oldKids = [...live.children].filter(el => !(el.dataset && el.dataset.injected));
    for (let i = 0; i < nextKids.length; i++) {
      const ok = oldKids[i];
      if (!ok) live.appendChild(_adoptNode(nextKids[i]));
      else _morph(ok, nextKids[i]);
    }
    for (let i = nextKids.length; i < oldKids.length; i++) oldKids[i].remove();
    return;
  }

  // Keyed list: reuse every entry that is already on screen, insert only the
  // new ones. An unchanged entry is skipped whole, so nothing inside it (not
  // even a "Show more" button the UI injected) is disturbed.
  const byKey = new Map();
  for (const el of [...live.children]) {
    const k = el.dataset && el.dataset.id;
    if (k) byKey.set(k, el);
    else el.remove();                 // the "No comments yet" placeholder
  }
  const wanted = new Set(nextKids.map(k => k.dataset.id));
  for (const [k, el] of byKey) {
    if (!wanted.has(k)) { el.remove(); byKey.delete(k); }
  }

  let cursor = live.firstElementChild;
  for (const nk of nextKids) {
    const el = byKey.get(nk.dataset.id);
    if (!el) { live.insertBefore(_adoptNode(nk), cursor); continue; }
    if (el === cursor) cursor = cursor.nextElementSibling;
    else live.insertBefore(el, cursor);
    const html = nk.outerHTML;
    if (_tmplHtml.get(el) === html) continue;    // identical entry → hands off
    _morph(el, nk);
    _tmplHtml.set(el, html);
  }
}

// Parse a rendered template string into a detached element tree.
function _parseHtml(html) {
  const tpl = document.createElement('template');
  tpl.innerHTML = String(html || '').trim();
  const wrap = document.createElement('div');
  wrap.appendChild(tpl.content);
  return wrap;
}

// First paint: write the markup once and record it as the diff baseline, so
// the next update morphs against the right "as rendered" values.
function _renderInto(container, html) {
  container.innerHTML = html;
  for (const c of container.children) _stamp(c);
}

// Apply `html` to `container` in place. Falls back to a full write only on the
// very first paint, when there is nothing to diff against yet.
function _morphInto(container, html) {
  if (!container) return;
  if (!container.firstElementChild) { _renderInto(container, html); return; }
  _morphChildren(container, _parseHtml(html));
}

// One-shot event binding. The detail dialog and the board rebind after every
// incremental update, and every node that survived the update already carries
// its listeners — binding it a second time would fire each handler twice.
const _boundEvents = new WeakMap();

function _on(el, type, handler, tag) {
  if (!el) return false;
  const key = tag ? `${type}:${tag}` : type;
  let set = _boundEvents.get(el);
  if (!set) { set = new Set(); _boundEvents.set(el, set); }
  if (set.has(key)) return false;
  set.add(key);
  el.addEventListener(type, handler);
  return true;
}

function _renderBoard() {
  const cols = document.getElementById('board-columns');
  if (!cols) return;
  _renderGroupFilter();
  _boardSig = _boardSignature();
  const byStatus = {};
  STATUSES.forEach(s => { byStatus[s] = []; });
  for (const t of _tickets) {
    if (!_matchesGroupFilter(t)) continue;
    const s = STATUSES.includes(t.status) ? t.status : 'New';
    byStatus[s].push(t);
  }
  STATUSES.forEach(s => byStatus[s].sort((a, b) => (a.position || 0) - (b.position || 0)));

  let html = '';
  for (const status of STATUSES) {
    const list = byStatus[status];
    let cards = '';
    for (const t of list) cards += _cardHtml(t);
    if (!cards) cards = '<div class="board-column-empty">No tickets</div>';
    // Bulk archive lives on Done only — the one column that fills up with
    // finished work. Hidden while the column is empty so it never invites a
    // no-op confirm dialog.
    const archiveAll = (status === 'Done' && list.length)
      ? '<button class="board-btn board-archive-all" data-status="Done"'
        + ' title="Move all Done tickets into the archive">🗄 Archive all</button>'
      : '';
    html += `
      <div class="board-column" data-status="${status}">
        <div class="board-column-head">
          <span class="board-column-dot" data-status="${status}"></span>
          <span class="board-column-name">${_esc(status)}</span>
          <span class="board-column-count">${list.length}</span>
          ${archiveAll}
        </div>
        <div class="board-column-body" data-status="${status}">${cards}</div>
        <div class="board-column-add" data-status="${status}">
          <button class="board-add-btn" data-status="${status}">+ Add a ticket</button>
        </div>
      </div>`;
  }
  // Incremental: cards that did not change are reused as-is (matched by their
  // data-id), so a refresh never rebuilds the column a ticket was opened from.
  // Rebuilding it would destroy the clicked card mid-update and make the open
  // dialog look like it closed and reopened; it would also throw away each
  // column's scroll offset, which is restored here for the same reason.
  const tops = new Map();
  cols.querySelectorAll('.board-column-body').forEach(b => tops.set(b.dataset.status, b.scrollTop));
  // Drop the loading skeleton before the first real paint. _morphInto() only
  // takes its first-paint path when the container is empty, and morphing
  // against the placeholder would leave its nodes behind inside column 1.
  if (cols.dataset.boardPlaceholder) {
    delete cols.dataset.boardPlaceholder;
    cols.removeAttribute('aria-busy');
    cols.replaceChildren();     // forces _morphInto down its _renderInto first-paint path
  }
  _morphInto(cols, html);
  cols.querySelectorAll('.board-column-body').forEach(b => {
    const top = tops.get(b.dataset.status);
    if (top !== undefined && b.scrollTop !== top) b.scrollTop = top;
  });
  _bindBoardEvents();
  if (_composerStatus) _openComposer(_composerStatus, true);
}

// Render (untrusted) markdown to sanitized HTML via the shared chat renderer.
function _md(text) {
  const s = (text == null ? '' : String(text)).trim();
  if (!s) return '';
  try { return mdToHtml(s); } catch (e) { return _esc(s); }
}

// Flatten markdown to a clean one-line-ish preview for the small board cards.
function _plainPreview(s) {
  return String(s || '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/!\[[^\]]*\]\([^)]*\)/g, ' ')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/^\s{0,3}>\s?/gm, '')
    .replace(/^\s*[-*+]\s+/gm, '• ')
    .replace(/^\s*\d+\.\s+/gm, '')
    .replace(/(\*\*|__)(.*?)\1/g, '$2')
    .replace(/(\*|_)(.*?)\1/g, '$2')
    .replace(/~~(.*?)~~/g, '$2')
    .replace(/\s+/g, ' ')
    .trim();
}

// Everything the live panel renders, in one comparable string. Uses the text
// LENGTHS rather than the text so a fast-streaming agent doesn't rebuild a
// multi-kB signature on every poll.
function _liveSignature(ps) {
  const l = ps && ps.live;
  if (!l || typeof l !== 'object') return '';
  return [l.round || 0, l.tool || '', l.command || '', l.tool_elapsed_s || 0, l.note || '',
          l.tool_calls || 0, (l.tail || '').length, (l.text || '').length,
          (l.thinking || '').length, Math.round(Number(l.elapsed_s) || 0)].join('|');
}

// Compact signature of what the detail view shows. Used to skip no-op
// re-renders during the AI poll so the open ticket doesn't flicker.
function _detailSignature(t) {
  const ps = (t && t.pipeline_state && typeof t.pipeline_state === 'object') ? t.pipeline_state : null;
  const comments = (t && t.comments) || [];
  const last = comments.length ? comments[comments.length - 1] : null;
  const attachments = (t && t.attachments) || [];
  return JSON.stringify({
    st: t.status, pr: t.priority || '', as: t.assignee || '', gr: t.group || '',
    ti: t.title || '', de: t.description || '',
    n: comments.length, lc: last ? (last.id || last.created_at || '') : '',
    at: attachments.length, atl: attachments.length ? attachments[attachments.length - 1].id : '',
    ps: ps ? [ps.status || '', ps.stage || ''] : null,
    // Verdict banner. Its result/timestamp are the only thing that changes when
    // a run ends while the dialog is open — without it the banner would only
    // appear after closing and reopening the ticket.
    oc: ps && ps.outcome ? [ps.outcome.result || '', ps.outcome.at || ''] : null,
    // The live panel changes every couple of seconds while a stage runs, and
    // none of it shows up in the fields above — without this the detail view
    // short-circuits its repaint and the "live" progress never moves.
    lv: _liveSignature(ps),
    // Both halves of the skill chip row: the ticket's own skills and the
    // defaults it inherits from its group. Without these, attaching a skill
    // left the signature untouched and _reloadDetail() short-circuited — the
    // chip only appeared after closing and reopening the dialog.
    sk: [t.skills || [], (_groupByName(t.group) || {}).skills || []],
    lk: [t.parent ? t.parent.id : '',
         (t.children || []).map(c => c.id + (c.status || '')).join(',')],
    // Queue badge — its position moves while the dialog stays open.
    qu: [!!t.queued, t.queue_position || 0, t.queue_length || 0],
    // Archive state — swaps the "🗄 Archive" / "↩ Restore from archive" button.
    ar: !!t.archived,
  });
}

function _pipelineState(t) {
  const ps = t && t.pipeline_state;
  if (!ps || typeof ps !== 'object') return null;
  return ps;
}

function _isAiRunning(t) {
  const ps = _pipelineState(t);
  // 'queued' counts as running: the stage task starts moments later and the
  // detail poll / stop button must already work in that window.
  return !!(ps && (ps.status === 'running' || ps.status === 'queued'));
}

// Label + colour class for pipeline_state.outcome — the one-line verdict the
// pipeline writes whenever a run ends. Pure; null when there is no outcome.
function _outcomeMeta(outcome) {
  if (!outcome || typeof outcome !== 'object') return null;
  const result = String(outcome.result || '');
  switch (result) {
    case 'pass':       return { label: '✅ Passed', cls: 'ok' };
    case 'changes':    return { label: '🔁 Changes needed', cls: 'warn' };
    case 'fail':       return { label: '❌ Failed', cls: 'bad' };
    case 'respec':     return { label: '📝 Spec unusable', cls: 'warn' };
    case 'incomplete': return { label: '⚠️ Incomplete', cls: 'warn' };
    case 'unreviewed': return { label: '➡️ Done (not reviewed)', cls: 'neutral' };
    case 'stopped':    return { label: '⏹ Stopped', cls: 'neutral' };
    case 'error':      return { label: '⚠️ Error', cls: 'bad' };
    default:           return { label: '✦ ' + result, cls: 'neutral' };
  }
}

// The verdict banner for the detail dialog. Empty while the pipeline runs (the
// live block says what is happening) or when no run has finished yet.
// data-id="verdict" is mandatory: the dialog morph matches direct children of
// .board-detail-body by key.
function _verdictBannerHtml(t) {
  if (_isAiRunning(t)) return '';
  const ps = _pipelineState(t);
  const oc = ps && ps.outcome;
  const meta = _outcomeMeta(oc);
  if (!meta) return '';
  return `<div class="board-verdict board-verdict--${_esc(meta.cls)}" id="bd-verdict" data-id="verdict">`
    + `<span class="board-verdict-label">${_esc(meta.label)}</span>`
    + `<span class="board-verdict-text">${_esc(oc.summary || '')}</span>`
    + `<span class="board-verdict-meta">by ${_esc(oc.by || 'System')} · ${_esc(_timeAgo(oc.at))}</span>`
    + `</div>`;
}

// Colored group (project) chip. The hex + "26"/"59" alpha suffixes give a
// subtle tinted background/border in the group's color on any theme.
function _groupChipHtml(name) {
  if (!name) return '';
  const g = _groupByName(name);
  const c = (g && g.color) || '#8b5cf6';
  return `<span class="board-chip board-chip-group" style="color:${_esc(c)};border-color:${_esc(c)}59;background:${_esc(c)}26">${_esc(name)}</span>`;
}

// "In Queue: 2/5" badge — shown while the ticket waits in the "Assign to AI"
// queue. Built from the freshly delivered queue_position/queue_length of every
// response (never cached client-side), so it follows the board/detail polls and
// vanishes by itself the moment the ticket leaves the queue.
function _queueBadgeHtml(t) {
  if (!t || !t.queued) return '';
  const pos = t.queue_position;
  const len = t.queue_length;
  return `<span class="queue-badge" title="Position ${_esc(pos)} von ${_esc(len)} in der AI-Warteschlange">`
    + `In Queue: ${_esc(pos)}/${_esc(len)}</span>`;
}

function _cardHtml(t) {
  const grp = _groupChipHtml(t.group);
  const prio = t.priority ? `<span class="board-chip prio-${_esc(t.priority)}">${_esc(t.priority)}</span>` : '';
  const assignee = t.assignee ? `<span class="board-card-meta">@${_esc(t.assignee)}</span>` : '';
  const comments = (t.comment_count && t.comment_count > 0)
    ? `<span class="board-card-meta" title="comments">💬 ${t.comment_count}</span>` : '';
  const desc = t.description ? `<div class="board-card-desc">${_esc(_plainPreview(t.description))}</div>` : '';
  const src = t.source === 'agent' ? '<span class="board-card-src" title="created by AI">✦ AI</span>' : '';
  const ps = _pipelineState(t);
  const running = _isAiRunning(t);
  // Step counter on the card so a stage that is advancing is distinguishable
  // from one that is wedged, without opening the ticket.
  const live = running && ps.live && typeof ps.live === 'object' ? ps.live : null;
  const step = live && live.round ? ` ${live.round}${live.max_rounds ? '/' + live.max_rounds : ''}` : '';
  const aiPill = running
    ? `<span class="board-ai-pill" title="AI pipeline running${live && live.tool ? ' — ' + String(live.tool) : ''}"><span class="board-ai-dot"></span>✦ ${_esc(ps.stage || 'AI')}${_esc(step)}</span>`
    : '';
  // Verdict of the last finished run — label only so the card stays compact;
  // the full one-line summary is the tooltip. Never while a run is going on.
  const oc = !running && ps ? ps.outcome : null;
  const ocMeta = _outcomeMeta(oc);
  const verdictChip = ocMeta
    ? `<span class="board-chip verdict-${_esc(ocMeta.cls)}" title="${_esc(oc.summary || '')}">${_esc(ocMeta.label)}</span>`
    : '';
  return `
    <div class="board-card${running ? ' board-ai-running' : ''}" draggable="true" data-id="${_esc(t.id)}">
      <div class="board-card-title">${_esc(t.title || 'Untitled')}</div>
      ${desc}
      <div class="board-card-foot">${grp}${prio}${assignee}${comments}${_queueBadgeHtml(t)}${aiPill}${verdictChip}${src}</div>
    </div>`;
}

// Runs after every board render. Cards and columns survive the incremental
// update with their listeners intact, so each binding goes through _on() and
// only the newly created nodes actually get wired.
function _bindBoardEvents() {
  const cols = document.getElementById('board-columns');
  if (!cols) return;

  cols.querySelectorAll('.board-card').forEach(card => {
    _on(card, 'click', () => { _openDetail(card.dataset.id); });
    _on(card, 'dragstart', (e) => {
      _dragId = card.dataset.id;
      e.dataTransfer.effectAllowed = 'move';
      try { e.dataTransfer.setData('text/plain', card.dataset.id); } catch (_) {}
      card.classList.add('dragging');
    });
    _on(card, 'dragend', () => { card.classList.remove('dragging'); _dragId = null; _clearDropTargets(); });
  });

  cols.querySelectorAll('.board-column').forEach(col => {
    const body = col.querySelector('.board-column-body');
    _on(col, 'dragover', (e) => {
      if (!_dragId) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      col.classList.add('drop-target');
    });
    _on(col, 'dragleave', (e) => {
      if (!col.contains(e.relatedTarget)) col.classList.remove('drop-target');
    });
    _on(col, 'drop', (e) => {
      e.preventDefault();
      col.classList.remove('drop-target');
      if (!_dragId) return;
      const status = col.dataset.status;
      const index = _dropIndex(col.querySelector('.board-column-body') || body, e.clientY);
      _handleDrop(_dragId, status, index);
    });
  });

  cols.querySelectorAll('.board-add-btn').forEach(btn => {
    _on(btn, 'click', () => _openComposer(btn.dataset.status));
  });

  cols.querySelectorAll('.board-archive-all').forEach(btn => {
    _on(btn, 'click', async (e) => {
      e.stopPropagation();
      if (!confirm('Move all tickets from Done into the archive?')) return;
      try {
        await _archiveDone(_groupFilter === null ? undefined : _groupFilter);
      } catch (err) {
        _toast('Failed to archive the Done column');
        return;
      }
      await _fetchTickets();
      if (!document.getElementById(MODAL_ID)) return;
      _renderBoard();
      if (_archiveOpen) { await _fetchArchived(); _renderArchive(); }
    });
  });
}

// ---------------------------------------------------------------------------
// Archive view (same window, replaces the five columns)
// ---------------------------------------------------------------------------

async function _toggleArchive(force) {
  const btn = document.getElementById('board-archive-btn');
  const cols = document.getElementById('board-columns');
  const box = document.getElementById('board-archive');
  if (!btn || !cols || !box) return;
  const next = (force === undefined) ? !_archiveOpen : !!force;
  _archiveOpen = next;
  btn.setAttribute('aria-expanded', next ? 'true' : 'false');
  btn.classList.toggle('active', next);
  if (next) {
    cols.style.display = 'none';
    box.hidden = false;
    _renderInto(box, '<div class="board-empty">Loading…</div>');
    await _fetchArchived();
    if (!_archiveOpen) return;   // toggled back off while the request was in flight
    _renderArchive();
  } else {
    box.hidden = true;
    _renderInto(box, '');
    cols.style.display = '';
    _renderBoard();
  }
}

function _renderArchive() {
  const box = document.getElementById('board-archive');
  if (!box) return;
  const list = (_archived || []).filter(_matchesGroupFilter);
  let rows = '';
  for (const t of list) {
    rows += `
      <div class="board-archive-row" data-id="${_esc(t.id)}" tabindex="0" role="button">
        <span class="board-archive-title">${_esc(t.title || '(untitled)')}</span>
        ${_groupChipHtml(t.group)}
        <span class="board-archive-col">${_esc(t.status || '')}</span>
        <button class="board-btn board-archive-restore" data-id="${_esc(t.id)}"
                title="Move this ticket back into its column">↩ Restore</button>
      </div>`;
  }
  if (!rows) rows = '<div class="board-empty">The archive is empty</div>';
  _renderInto(box, `
    <div class="board-archive-head">
      <h5 class="board-archive-heading">Archive (${list.length})</h5>
      <span class="board-archive-hint">Archived tickets keep all their data — restore puts them back into their column.</span>
    </div>
    <div class="board-archive-list">${rows}</div>`);
  _bindArchiveEvents();
}

async function _restoreFromArchive(id) {
  try {
    await _unarchiveTicket(id);
  } catch (e) {
    _toast('Failed to restore');
    return;
  }
  await _fetchArchived();
  await _fetchTickets();
  if (!document.getElementById(MODAL_ID)) return;
  _renderArchive();
  _renderBoard();
}

function _bindArchiveEvents() {
  const box = document.getElementById('board-archive');
  if (!box) return;
  box.querySelectorAll('.board-archive-row').forEach(row => {
    _on(row, 'click', (e) => {
      if (e.target.closest('.board-archive-restore')) return;
      _openDetail(row.dataset.id);
    });
    _on(row, 'keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      if (e.target.closest('.board-archive-restore')) return;
      e.preventDefault();
      _openDetail(row.dataset.id);
    });
  });
  box.querySelectorAll('.board-archive-restore').forEach(btn => {
    _on(btn, 'click', async (e) => {
      e.stopPropagation();
      await _restoreFromArchive(btn.dataset.id);
    });
  });
}

function _clearDropTargets() {
  document.querySelectorAll('.board-column.drop-target').forEach(c => c.classList.remove('drop-target'));
}

function _dropIndex(body, y) {
  const cards = [...body.querySelectorAll('.board-card:not(.dragging)')];
  let index = cards.length;
  for (let i = 0; i < cards.length; i++) {
    const rect = cards[i].getBoundingClientRect();
    if (y < rect.top + rect.height / 2) { index = i; break; }
  }
  return index;
}

async function _handleDrop(id, status, index) {
  const ticket = _tickets.find(t => t.id === id);
  if (!ticket) return;
  ticket.status = status;
  ticket.position = index - 0.5;
  _renderBoard();
  try {
    await _moveTicket(id, status, index);
    await _fetchTickets();
    if (document.getElementById(MODAL_ID)) _renderBoard();
  } catch (e) {
    _toast('Failed to move ticket');
    await refresh();
  }
}

// ---------------------------------------------------------------------------
// Inline composer (create a ticket in a column)
// ---------------------------------------------------------------------------

function _openComposer(status, keepState) {
  _composerStatus = status;
  const col = document.querySelector(`.board-column[data-status="${status}"] .board-column-add`);
  if (!col) return;
  // Re-render with the composer already open (keepState): the incremental
  // update left it untouched, so rebuilding it here would throw away the title
  // the user is in the middle of typing.
  if (keepState && col.querySelector('#board-composer-active')) return;
  col.innerHTML = `
    <div class="board-composer" id="board-composer-active">
      <textarea placeholder="Ticket title…" id="board-composer-input"></textarea>
      <div class="board-composer-actions">
        <button class="board-btn primary" id="board-composer-add">Add ticket</button>
        <button class="board-btn" id="board-composer-cancel">Cancel</button>
      </div>
    </div>`;
  const input = document.getElementById('board-composer-input');
  input.focus();
  const submit = () => {
    const title = input.value.trim();
    if (!title) { _cancelComposer(); return; }
    _submitNewTicket(status, title);
  };
  document.getElementById('board-composer-add').addEventListener('click', submit);
  document.getElementById('board-composer-cancel').addEventListener('click', () => _cancelComposer());
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); }
    else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); _cancelComposer(); }
  });
  const body = document.querySelector(`.board-column[data-status="${status}"] .board-column-body`);
  if (body && !keepState) body.scrollTop = body.scrollHeight;
}

function _cancelComposer() {
  _composerStatus = null;
  const col = document.querySelector('#board-composer-active');
  if (col) {
    const wrap = col.closest('.board-column-add');
    const status = wrap?.dataset.status;
    // _renderInto, so the restored button is registered as the render baseline
    // the next incremental board update diffs against.
    if (wrap) _renderInto(wrap, `<button class="board-add-btn" data-status="${status}">+ Add a ticket</button>`);
    const btn = wrap?.querySelector('.board-add-btn');
    if (btn) _on(btn, 'click', () => _openComposer(btn.dataset.status));
  }
}

async function _submitNewTicket(status, title) {
  _composerStatus = null;
  // With an active group filter, a new ticket lands in that group — otherwise
  // it would be invisible on the filtered board the moment it is created.
  const group = _groupFilter || null;
  const temp = { id: 'tmp_' + _uid(), title, status, group, position: 9999, source: 'user', comment_count: 0 };
  _tickets.push(temp);
  _renderBoard();
  try {
    const created = await _createTicket(group ? { title, status, group } : { title, status });
    Object.assign(temp, created);
    _renderBoard();
  } catch (e) {
    _tickets = _tickets.filter(t => t.id !== temp.id);
    _renderBoard();
    _toast('Failed to create ticket');
  }
}

// "+ New ticket" on the toolbar: create the ticket straight away and open the
// SAME full detail dialog an existing card opens, instead of the small inline
// composer. The placeholder title is edited in the dialog like any other field.
async function _createAndOpenTicket(status) {
  if (!status || !STATUSES.includes(status)) status = 'New';
  if (_creatingTicket) return;
  _creatingTicket = true;
  const btn = document.getElementById('board-new-btn');
  if (btn) btn.disabled = true;
  try {
    // With an active group filter the ticket lands in that group — otherwise it
    // would be invisible on the filtered board the moment it is created.
    const group = _groupFilter || null;
    const created = await _createTicket(group
      ? { title: NEW_TICKET_TITLE, status, group }
      : { title: NEW_TICKET_TITLE, status });
    // Only push once the POST actually succeeded — a failure must not leave a
    // phantom card behind.
    _tickets.push(created);
    _renderBoard();
    await _openDetail(created.id);
    // Remember it AFTER _openDetail: opening the dialog for a ticket clears the
    // pending marker (that path is the "clicked an existing card" case).
    _pendingNewTicketId = created.id;
    _pendingNewTicketDefaults = {
      title: NEW_TICKET_TITLE,
      status: created.status || status,
      group: created.group || group || '',
    };
    // Select the placeholder so typing replaces it immediately.
    const modal = document.getElementById('board-detail-modal');
    const titleEl = modal ? modal.querySelector('#bd-title') : null;
    if (titleEl) {
      titleEl.focus();
      if (typeof titleEl.select === 'function') titleEl.select();
    }
  } catch (e) {
    _toast('Failed to create ticket');
  } finally {
    _creatingTicket = false;
    if (btn) btn.disabled = false;
  }
}

// ---------------------------------------------------------------------------
// Detail dialog (edit + comments + history)
// ---------------------------------------------------------------------------

async function _openDetail(id) {
  // Opening the dialog for a ticket clears the placeholder marker: by default
  // this is the "clicked an existing card" path, and an existing ticket must
  // never be cleaned up. _createAndOpenTicket() re-arms the marker right after
  // this call returns, for the one ticket it just created.
  _pendingNewTicketId = null;
  _pendingNewTicketDefaults = null;
  _detailId = id;
  let data;
  try {
    data = await _fetchDetail(id);
  } catch (err) {
    // Show *why* the load failed inside the detail view itself instead of
    // leaving a blank area. The board window stays open.
    const msg = err && err.message ? err.message : 'Failed to load ticket';
    _toast(msg);
    _closeDetail();
    const errModal = document.createElement('div');
    errModal.className = 'modal';
    errModal.id = 'board-detail-modal';
    errModal.innerHTML = `
    <div class="modal-content board-detail-content">
      <div class="modal-header">
        <h4>Ticket</h4>
        <span style="flex:1"></span>
        <button class="close-btn" id="board-detail-close">✖</button>
      </div>
      <div class="board-detail-body">
        <div class="board-empty" style="text-align:left">${_esc(msg)}</div>
      </div>
    </div>`;
    document.body.appendChild(errModal);
    let downOnErrBackdrop = false;
    errModal.addEventListener('mousedown', (e) => { downOnErrBackdrop = (e.target === errModal); });
    errModal.addEventListener('click', (e) => { if (e.target === errModal && downOnErrBackdrop) _handleCloseTicketModal(); });
    const errClose = errModal.querySelector('#board-detail-close');
    if (errClose) errClose.addEventListener('click', () => _handleCloseTicketModal());
    return;
  }
  if (_detailId !== id) return;
  _closeDetail();
  _detailId = id;

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = 'board-detail-modal';
  // First paint writes the markup once and records it as the baseline every
  // later update diffs against. From here on the dialog is only ever morphed.
  _renderInto(modal, _detailHtml(data));
  document.body.appendChild(modal);
  _detailSig = _detailSignature(data);

  // Backdrop click closes — but only when the press STARTED on the backdrop.
  // A header drag that ends over the backdrop fires a click whose target is
  // the modal (common ancestor of down+up) and must not close the dialog.
  let downOnBackdrop = false;
  modal.addEventListener('mousedown', (e) => { downOnBackdrop = (e.target === modal); });
  modal.addEventListener('click', (e) => { if (e.target === modal && downOnBackdrop) _handleCloseTicketModal(); });
  _bindDetailEvents(modal, data);
  // Open on the newest output, same as a live re-render leaves it.
  modal.querySelectorAll('[data-live-scroll]').forEach(el => { el.scrollTop = el.scrollHeight; });
}

function _closeDetail() {
  const m = document.getElementById('board-detail-modal');
  if (m) m.remove();
  _detailId = null;
  _detailSig = null;
  _detailData = null;
  if (_aiPollTimer) { clearTimeout(_aiPollTimer); _aiPollTimer = null; }
}

// ---------------------------------------------------------------------------
// Empty-placeholder cleanup
// ---------------------------------------------------------------------------

/**
 * True only when `ticket` is still exactly the placeholder "+ New ticket"
 * created — i.e. the user never put anything into it. Pure: no DOM, no I/O.
 *
 * `defaults` (optional) carries the values the create handler actually wrote
 * (title/status/group), so "still in the column it was created in" is checked
 * against the real creation column rather than a hardcoded one.
 */
function isEmptyPlaceholderTicket(ticket, defaults) {
  if (!ticket) return false;
  const d = defaults || {};
  const str = (v) => (v == null ? '' : String(v).trim());
  const emptyList = (v) => !Array.isArray(v) || v.length === 0;

  // Title: missing, blank, or still the creation placeholder.
  const title = str(ticket.title);
  const defTitle = str(d.title || NEW_TICKET_TITLE);
  if (title !== '' && title.toLowerCase() !== defTitle.toLowerCase()) return false;

  // Description / body.
  if (str(ticket.description) !== '') return false;
  if (str(ticket.body) !== '') return false;

  // No comments (the detail payload carries the list; the board list payload
  // only carries the count — accept either).
  if (!emptyList(ticket.comments)) return false;
  if (Number(ticket.comment_count || 0) > 0) return false;

  // Every other user-editable field still at its creation default.
  if (str(ticket.assignee) !== '') return false;
  if (str(ticket.priority) !== '') return false;
  if (!emptyList(ticket.labels)) return false;
  if (!emptyList(ticket.skills)) return false;
  if (!emptyList(ticket.attachments)) return false;
  if (str(ticket.due_date) !== '') return false;

  // Group: unchanged from whatever the create handler put it in.
  if (str(ticket.group).toLowerCase() !== str(d.group).toLowerCase()) return false;

  // Still in the column it was created in.
  const defStatus = str(d.status || 'New');
  if (str(ticket.status) !== defStatus) return false;

  // Never touch a ticket the AI pipeline has taken over.
  if (ticket.pipeline_state) return false;

  return true;
}

/**
 * The open ticket's LATEST state: the last loaded payload overlaid with the
 * live values of the dialog's inputs, so edits the user typed but never
 * flushed with Save still count as "filled in".
 */
function _currentDetailTicket() {
  const base = _detailData ? { ..._detailData } : null;
  if (!base) return null;
  const modal = document.getElementById('board-detail-modal');
  if (!modal) return base;
  const val = (sel) => {
    const el = modal.querySelector(sel);
    return el ? el.value : undefined;
  };
  const titleV = val('#bd-title');
  if (titleV !== undefined) base.title = titleV;
  const descV = val('#bd-description');
  if (descV !== undefined) base.description = descV;
  const assigneeV = val('#bd-assignee');
  if (assigneeV !== undefined) base.assignee = assigneeV;
  const prioV = val('#bd-priority');
  if (prioV !== undefined) base.priority = prioV;
  const statusV = val('#bd-status');
  if (statusV !== undefined) base.status = statusV;
  const groupV = val('#bd-group');
  // "__new__" is the "+ New group…" sentinel, not a real group.
  if (groupV !== undefined && groupV !== '__new__') base.group = groupV;
  // An unsent draft in the comment box counts as content too.
  const commentDraft = val('#bd-comment-input');
  if (commentDraft !== undefined && String(commentDraft).trim() !== '') {
    base.comments = [...(base.comments || []), { id: '__draft__', body: commentDraft }];
  }
  return base;
}

/**
 * The single close routine for the ticket detail dialog. Every dismissal path
 * (X button, Escape, backdrop click) goes through here.
 *
 * If the open ticket is the one this "+ New ticket" click created and it is
 * still an untouched placeholder, it is deleted through the same
 * delete-ticket path the normal Delete button uses, so board, backend and
 * client state stay consistent. Any failure is logged and swallowed: the
 * dialog always closes and no error dialog is shown.
 */
async function _handleCloseTicketModal() {
  const pendingId = _pendingNewTicketId;
  const ticket = pendingId && _detailId === pendingId ? _currentDetailTicket() : null;
  const defaults = _pendingNewTicketDefaults;
  // Cleared up front: the dialog closes in all cases, and nothing may leave a
  // stale marker behind that could delete an unrelated ticket later.
  _pendingNewTicketId = null;
  _pendingNewTicketDefaults = null;
  _closeDetail();
  if (!ticket) return;
  if (!isEmptyPlaceholderTicket(ticket, defaults)) {
    // Kept: the user DID fill something in. Flush those still-unsaved field
    // values so the card carries them — scoped to the just-created ticket, so
    // the normal Save path for every existing ticket is untouched.
    try {
      await _updateTicket(pendingId, {
        title: String(ticket.title || '').trim() || NEW_TICKET_TITLE,
        description: ticket.description || '',
        priority: ticket.priority || null,
        assignee: String(ticket.assignee || '').trim() || null,
        group: ticket.group || '',
      });
      await _fetchTickets();
      if (document.getElementById(MODAL_ID)) _renderBoard();
    } catch (err) {
      console.error('Failed to persist new ticket on close:', err);
    }
    return;
  }
  try {
    await _deleteTicket(pendingId);
    // Same board refresh the normal delete action performs.
    _tickets = _tickets.filter(t => t.id !== pendingId);
    if (document.getElementById(MODAL_ID)) _renderBoard();
  } catch (err) {
    // Network/API failure: the ticket stays on the board, the dialog is
    // already closed, and the user sees no error dialog.
    console.error('Failed to clean up empty placeholder ticket:', err);
  }
}

// ---------------------------------------------------------------------------
// "New group" dialog
// ---------------------------------------------------------------------------

// Mirrors slugify_folder() in routes/ticket_routes.py so the prefilled folder
// matches what the backend would derive from the name anyway.
function _slugifyFolder(name) {
  return String(name || '').trim().toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[-._]+|[-._]+$/g, '');
}

function _openNewGroupDialog(cbs) {
  document.getElementById('board-group-modal')?.remove();
  const overlay = document.createElement('div');
  overlay.className = 'modal';
  overlay.id = 'board-group-modal';
  overlay.innerHTML = `
    <div class="modal-content board-group-content">
      <div class="modal-header">
        <h4 style="margin:0;margin-right:auto;">New group</h4>
        <button class="close-btn" id="bg-close">✖</button>
      </div>
      <div class="board-group-body">
        <div class="board-field">
          <label>Name</label>
          <input class="board-input" id="bg-name" placeholder="e.g. Website relaunch" maxlength="100" autocomplete="off">
        </div>
        <div class="board-field">
          <label>Workspace <span style="opacity:.5;font-weight:normal">— optional, this project's own checkout</span></label>
          <input class="board-input" id="bg-workspace" placeholder="e.g. /srv/projects/acme — empty = the shared code workspace" spellcheck="false" autocomplete="off">
          <div class="board-gmgr-ws-state" id="bg-ws-state"></div>
        </div>
        <div class="board-field">
          <label>Workspace folder</label>
          <input class="board-input" id="bg-folder" placeholder="derived from the name" spellcheck="false" autocomplete="off">
          <div class="board-group-hint" id="bg-ws-hint">Leave empty to use the whole workspace.</div>
        </div>
        <div class="board-field" id="bg-suggest-wrap" style="display:none">
          <label>Existing workspace folders</label>
          <div class="board-folder-suggest" id="bg-suggest"></div>
        </div>
        <div class="board-group-error" id="bg-error"></div>
        <div style="display:flex;gap:8px;justify-content:flex-end;">
          <button class="board-btn" id="bg-cancel">Cancel</button>
          <button class="board-btn primary" id="bg-create">Create group</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(overlay);

  const nameInput = overlay.querySelector('#bg-name');
  const wsInput = overlay.querySelector('#bg-workspace');
  const wsState = overlay.querySelector('#bg-ws-state');
  const folderInput = overlay.querySelector('#bg-folder');
  const errorEl = overlay.querySelector('#bg-error');
  const createBtn = overlay.querySelector('#bg-create');
  let folderTouched = false;   // stop auto-slugging once the user edits the folder
  let closed = false;

  const close = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener('keydown', onKey, true);
    overlay.remove();
  };
  const cancel = () => { close(); if (cbs.onCancel) cbs.onCancel(); };
  const onKey = (e) => {
    if (!document.getElementById('board-group-modal')) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); cancel(); }
  };
  document.addEventListener('keydown', onKey, true);

  const markSelectedChip = () => {
    const v = folderInput.value.trim();
    overlay.querySelectorAll('.board-folder-chip').forEach(c =>
      c.classList.toggle('selected', c.dataset.folder === v));
  };

  nameInput.addEventListener('input', () => {
    if (!folderTouched) { folderInput.value = _slugifyFolder(nameInput.value); markSelectedChip(); }
  });
  folderInput.addEventListener('input', () => { folderTouched = true; markSelectedChip(); });

  const create = async () => {
    const name = nameInput.value.trim();
    if (!name) { errorEl.textContent = 'A group name is required.'; nameInput.focus(); return; }
    createBtn.disabled = true;
    createBtn.textContent = 'Creating…';
    errorEl.textContent = '';
    try {
      const g = await _createGroup({
        name,
        workspace: wsInput.value.trim(),
        folder: folderInput.value.trim(),
      });
      close();
      if (cbs.onCreated) cbs.onCreated(g);
    } catch (e) {
      errorEl.textContent = e.message || 'Failed to create the group.';
      createBtn.disabled = false;
      createBtn.textContent = 'Create group';
    }
  };

  overlay.querySelector('#bg-close').addEventListener('click', cancel);
  overlay.querySelector('#bg-cancel').addEventListener('click', cancel);
  createBtn.addEventListener('click', create);
  [nameInput, wsInput, folderInput].forEach(inp =>
    inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); create(); } }));

  // Backdrop click cancels — same press-started-on-backdrop guard as the
  // detail dialog so a drag ending over the backdrop doesn't close it.
  let downOnBackdrop = false;
  overlay.addEventListener('mousedown', (e) => { downOnBackdrop = (e.target === overlay); });
  overlay.addEventListener('click', (e) => { if (e.target === overlay && downOnBackdrop) cancel(); });

  nameInput.focus();

  // Workspace folder suggestions: what actually exists in the workspace the
  // group will use — its own root once one is typed, otherwise the coder
  // workspace (Settings value, or what docker-compose mounted via
  // ODYSSEUS_TICKET_WORKSPACE). Purely additive — the dialog works without it.
  const loadWorkspace = () => _fetchWorkspaceInfo(wsInput.value.trim()).then((info) => {
    if (closed) return;
    const own = !!wsInput.value.trim();
    // Validate on blur/typing pause rather than only on submit, and say what
    // is wrong right next to the field it belongs to.
    if (!own) {
      wsState.className = 'board-gmgr-ws-state';
      wsState.textContent = info.workspace
        ? `Empty → the shared code workspace ${info.workspace}.`
        : 'Empty → the shared code workspace (none configured yet).';
    } else if (info.valid) {
      wsState.className = 'board-gmgr-ws-state ok';
      wsState.textContent = `✓ ${info.workspace} — this group's tickets are always worked on here.`;
    } else {
      wsState.className = 'board-gmgr-ws-state bad';
      wsState.textContent = '✕ Not a usable directory. It must already exist and not be a sensitive path.';
    }
    const hintEl = overlay.querySelector('#bg-ws-hint');
    if (hintEl) {
      const root = info.workspace;
      const src = (!own && info.source === 'env') ? ' (mounted via ENV)' : '';
      hintEl.textContent = root
        ? `Subfolder of ${root}${src}. Leave empty to use the whole workspace.`
        : 'Leave empty to use the whole workspace.';
    }
    const folders = info.folders || [];
    const wrap = overlay.querySelector('#bg-suggest-wrap');
    const box = overlay.querySelector('#bg-suggest');
    if (!folders.length) { wrap.style.display = 'none'; box.innerHTML = ''; return; }
    const usedBy = {};
    for (const g of _groups) { if (g.folder) usedBy[g.folder] = g.name; }
    box.innerHTML = folders.map(f => {
      const used = usedBy[f];
      const title = used ? `Already used by group “${used}”` : `Use folder “${f}”`;
      return `<button type="button" class="board-folder-chip${used ? ' used' : ''}" data-folder="${_esc(f)}" title="${_esc(title)}">${_esc(f)}</button>`;
    }).join('');
    box.querySelectorAll('.board-folder-chip').forEach(chip => {
      chip.addEventListener('click', () => {
        folderInput.value = chip.dataset.folder;
        folderTouched = true;
        markSelectedChip();
        // A folder often IS the project name — prefill an empty name from it.
        if (!nameInput.value.trim()) {
          const base = chip.dataset.folder.split('/').pop();
          nameInput.value = base.charAt(0).toUpperCase() + base.slice(1);
        }
      });
    });
    wrap.style.display = '';
    markSelectedChip();
  }).catch(() => { /* suggestions are optional */ });

  loadWorkspace();
  let wsTimer = null;
  wsInput.addEventListener('input', () => {
    clearTimeout(wsTimer);
    wsTimer = setTimeout(loadWorkspace, 400);
  });
  wsInput.addEventListener('blur', () => { clearTimeout(wsTimer); loadWorkspace(); });
}

// ---------------------------------------------------------------------------
// Groups menu → per-group default skills
// ---------------------------------------------------------------------------

function _groupById(id) {
  return _groups.find(g => g.id === id) || null;
}

const GROUPS_MENU_ID = 'board-groups-menu';

// dismissOrRemove, not remove(): the menu's teardown also releases its entry
// on the shared Escape stack, which a raw node removal would strand.
function _closeGroupsMenu() {
  dismissOrRemove(document.getElementById(GROUPS_MENU_ID));
}

// One-line summary of where a group's agents actually run: its own workspace
// root if it has one, otherwise the shared coder workspace, narrowed by the
// group's folder. Used in the menu, the manager list, and the detail pane.
function _groupWorkspaceLabel(g) {
  if (!g) return '';
  const root = (g.workspace || '').trim();
  const folder = (g.folder || '').trim();
  if (root && folder) return `${root}/${folder}`;
  if (root) return root;
  if (folder) return `<workspace>/${folder}`;
  return '<workspace>';
}

// Toolbar "Groups" button: every group with the workspace its tickets are
// pinned to, plus the two actions that used to be hidden inside a ticket's
// Group field. Picking a group opens the group manager on it. A plain <select>
// can't do this — filtering and managing are different actions, so the filter
// select stays as it is.
function _toggleGroupsMenu(anchor) {
  if (document.getElementById(GROUPS_MENU_ID)) { _closeGroupsMenu(); return; }
  const menu = document.createElement('div');
  menu.className = 'board-groups-menu';
  menu.id = GROUPS_MENU_ID;
  const rows = _groups.length
    ? _groups.map(g => {
        const n = (g.skills || []).length;
        const ws = _groupWorkspaceLabel(g);
        return `<div class="board-groups-opt" data-group-id="${_esc(g.id)}" role="button" tabindex="0"`
          + ` title="Manage “${_esc(g.name)}” — workspace: ${_esc(ws)}">`
          + _groupChipHtml(g.name)
          + `<span class="board-groups-count">${n ? `🧠 ${n}` : 'no skills'}</span></div>`
          + `<div class="board-groups-ws" title="${_esc(ws)}">📁 ${_esc(ws)}</div>`;
      }).join('')
    : '<div class="board-groups-empty">No groups yet — a group pins all its tickets to one workspace.</div>';
  menu.innerHTML = rows
    + '<div class="board-groups-sep"></div>'
    + '<div class="board-groups-opt" data-action="new" role="button" tabindex="0"'
    + ' title="Create a group and choose its workspace">➕ New group…</div>'
    + '<div class="board-groups-opt" data-action="manage" role="button" tabindex="0"'
    + ' title="Workspace, folder and skills of every group">⚙️ Manage groups…</div>';
  document.body.appendChild(menu);

  // position:fixed under the button, nudged back inside the viewport.
  const r = anchor.getBoundingClientRect();
  menu.style.top = `${Math.round(r.bottom + 4)}px`;
  menu.style.left = `${Math.round(Math.min(r.left, window.innerWidth - menu.offsetWidth - 8))}px`;

  // Outside-click AND Escape in one call. The anchor counts as "inside" so a
  // second click on the button toggles through the branch above instead of
  // closing and immediately reopening.
  const close = bindMenuDismiss(menu, () => menu.remove(),
    (ev) => !menu.contains(ev.target) && !anchor.contains(ev.target));

  menu.querySelectorAll('.board-groups-opt').forEach(opt => {
    const activate = () => {
      const action = opt.dataset.action;
      const g = _groupById(opt.dataset.groupId);
      close();
      if (action === 'new') {
        _openNewGroupDialog({ onCreated: async () => { await _refreshSkillViews(); _renderGroupFilter(); } });
      } else if (action === 'manage') {
        _openGroupManager(null);
      } else if (g) {
        _openGroupManager(g.id);
      }
    };
    opt.addEventListener('click', activate);
    // The rows are real controls, so keyboard users get the same actions.
    opt.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(); }
    });
  });
}

// The group's default skills, in one place. Same picker as the ticket dialog;
// every write lands immediately and repaints the board plus any open ticket,
// whose inherited "(group)" chips come from exactly this list.
function _openGroupSkillsDialog(groupId) {
  document.getElementById('board-gskills-modal')?.remove();
  const overlay = document.createElement('div');
  overlay.className = 'modal';
  overlay.id = 'board-gskills-modal';
  const g0 = _groupById(groupId);
  if (!g0) { _toast('Group not found'); return; }
  overlay.innerHTML = `
    <div class="modal-content board-gskills-content">
      <div class="modal-header">
        <h4 style="margin:0;margin-right:auto;">Skills — ${_groupChipHtml(g0.name)}</h4>
        <button class="close-btn" id="gs-close">✖</button>
      </div>
      <div class="board-gskills-body">
        <div class="board-field">
          <label>Attached <span style="opacity:.5;font-weight:normal">— every ticket in this group inherits these</span></label>
          <div id="gs-chips" class="board-gskills-chips"></div>
        </div>
        <div class="board-field board-gskills-field">
          <label>Add from installed skills</label>
          <div id="gs-skill-picker" class="board-gskills-picker"></div>
        </div>
        <div style="display:flex;gap:12px;align-items:center;">
          <span class="board-group-hint" style="flex:1;word-break:normal;">
            The AI coder gets these SKILL.md files on top of whatever a single ticket attaches itself.
          </span>
          <button class="board-btn primary" id="gs-done">Done</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(overlay);

  // Window chrome: drag by the header, resize from any edge, dock — the same
  // shared helper every other tool window uses, so this behaves like them.
  const content = overlay.querySelector('.modal-content');
  const header = overlay.querySelector('.modal-header');
  makeWindowDraggable(overlay, {
    content,
    header,
    minWidth: 380,
    minHeight: 320,
    skipSelector: 'button, input, select, textarea, .close-btn, .board-btn, .board-chip',
  });

  const chipBox = overlay.querySelector('#gs-chips');
  // Always re-read from _groups: _refreshSkillViews() replaces the array
  // wholesale, so a captured group object goes stale after the first write.
  const current = () => (_groupById(groupId) || {}).skills || [];
  const renderChips = () => {
    const skills = current();
    chipBox.innerHTML = skills.length
      ? skills.map(s =>
          `<span class="board-chip" title="Default skill for every ticket in this group">🧠 ${_esc(s)}`
          + ` <button class="gs-skill-remove" data-skill="${_esc(s)}" title="Remove from the group's defaults"`
          + ` style="background:none;border:none;cursor:pointer;opacity:.6;padding:0 2px;">✕</button></span>`).join('')
      : '<span style="opacity:.4">None — tickets in this group start with no extra skills</span>';
    chipBox.querySelectorAll('.gs-skill-remove').forEach(btn => {
      btn.addEventListener('click', async () => {
        const name = btn.dataset.skill;
        // No confirm: removing defaults is the whole point of this dialog,
        // unlike the ticket dialog where the same ✕ is easy to hit by accident.
        if (await _saveGroupSkills(_groupById(groupId), current().filter(s => s !== name))) update();
      });
    });
  };
  // Chips and list are two views of the same set: a removed skill returns to
  // the list, an added one leaves it. Repaint both after every write.
  const update = () => { renderChips(); picker?.refresh(); };

  let picker = null;
  renderChips();
  picker = _mountSkillPicker(overlay.querySelector('#gs-skill-picker'), {
    idPrefix: 'gs',
    assigned: current,
    // A window whose only job is picking skills shows the list outright — no
    // dropdown to open, nothing clipped by the dialog edge.
    inline: true,
    placeholder: 'Filter installed skills (Brain → Skills)…',
    onPick: async (name) => {
      if (await _saveGroupSkills(_groupById(groupId), [...current(), name])) update();
    },
  });
  picker.focus();   // the window exists to filter and pick — start in the box

  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener('keydown', onKey, true);
    overlay.remove();
  };
  const onKey = (e) => {
    if (e.key !== 'Escape' || !document.getElementById('board-gskills-modal')) return;
    // A skill DROPDOWN owns Escape while it is open (the ui.js arbiter pops it
    // off the menu stack). This listener is capture-phase, so it would
    // otherwise beat the arbiter and close the whole dialog with it. The
    // inline list is never "open" in that sense — it must not block Escape.
    if (overlay.querySelector('.bd-skill-menu:not(.bd-skill-menu-inline):not([hidden])')) return;
    e.preventDefault();
    e.stopPropagation();
    close();
  };
  document.addEventListener('keydown', onKey, true);
  overlay.querySelector('#gs-close').addEventListener('click', close);
  overlay.querySelector('#gs-done').addEventListener('click', close);
  // Backdrop click closes — same press-started-on-backdrop guard as elsewhere.
  let downOnBackdrop = false;
  overlay.addEventListener('mousedown', (e) => { downOnBackdrop = (e.target === overlay); });
  overlay.addEventListener('click', (e) => { if (e.target === overlay && downOnBackdrop) close(); });
}

// ---------------------------------------------------------------------------
// Group manager window
// ---------------------------------------------------------------------------

// The group menu the board was missing: every group in one list, and for the
// selected one its WORKSPACE (own root and/or subfolder), color, description
// and default skills — all editable in place. The workspace matters most: the
// pipeline pins every ticket of a group to exactly this directory.
function _openGroupManager(selectId) {
  document.getElementById('board-gmgr-modal')?.remove();
  const overlay = document.createElement('div');
  overlay.className = 'modal';
  overlay.id = 'board-gmgr-modal';
  overlay.innerHTML = `
    <div class="modal-content board-gmgr-content">
      <div class="modal-header">
        <h4 style="margin:0;margin-right:auto;">Groups</h4>
        <button class="close-btn" id="gm-close" title="Close">✖</button>
      </div>
      <div class="board-gmgr-body">
        <div class="board-gmgr-list">
          <div class="board-gmgr-items" id="gm-items" role="listbox" aria-label="Ticket groups"></div>
          <button class="board-btn primary" id="gm-new">➕ New group</button>
        </div>
        <div class="board-gmgr-detail" id="gm-detail"></div>
      </div>
    </div>`;
  document.body.appendChild(overlay);

  // Same window chrome as every other tool window: header-drag, resize, dock.
  makeWindowDraggable(overlay, {
    content: overlay.querySelector('.modal-content'),
    header: overlay.querySelector('.modal-header'),
    minWidth: 460,
    minHeight: 340,
    skipSelector: 'button, input, select, textarea, .close-btn, .board-btn, .board-chip',
  });

  let currentId = selectId || (_groups[0] && _groups[0].id) || null;
  let wsTimer = null;

  const itemsBox = overlay.querySelector('#gm-items');
  const detailBox = overlay.querySelector('#gm-detail');

  const renderList = () => {
    if (!_groups.length) {
      itemsBox.innerHTML = '<div class="board-gmgr-empty">No groups yet. A group bundles a project\'s '
        + 'tickets and pins them all to one workspace.</div>';
      return;
    }
    itemsBox.innerHTML = _groups.map(g => {
      const n = g.ticket_count;
      const skills = (g.skills || []).length;
      const meta = [
        (n === undefined || n === null) ? '' : `${n} 🎫`,
        skills ? `${skills} 🧠` : '',
      ].filter(Boolean).join(' · ');
      return `<div class="board-gmgr-item${g.id === currentId ? ' selected' : ''}" data-group-id="${_esc(g.id)}"`
        + ` role="option" tabindex="0" aria-selected="${g.id === currentId}"`
        + ` title="${_esc(g.name)} — ${_esc(_groupWorkspaceLabel(g))}">`
        + _groupChipHtml(g.name)
        + `<span class="board-gmgr-meta">${_esc(meta)}</span></div>`;
    }).join('');
    itemsBox.querySelectorAll('.board-gmgr-item').forEach(el => {
      const pick = () => { currentId = el.dataset.groupId; renderList(); renderDetail(); };
      el.addEventListener('click', pick);
      el.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); }
      });
    });
  };

  // Reflects the typed workspace back: is it usable, and what does the
  // pipeline end up with? Validated as you type (debounced) instead of only
  // on save, so a typo is visible where it happens.
  const refreshWsState = (g) => {
    const wsInput = overlay.querySelector('#gm-workspace');
    const stateEl = overlay.querySelector('#gm-ws-state');
    if (!wsInput || !stateEl) return;
    const value = wsInput.value.trim();
    stateEl.className = 'board-gmgr-ws-state';
    stateEl.textContent = 'Checking…';
    _fetchWorkspaceInfo(value).then((info) => {
      if (!overlay.isConnected || overlay.querySelector('#gm-workspace') !== wsInput) return;
      const folder = (overlay.querySelector('#gm-folder')?.value || '').trim();
      if (!value) {
        stateEl.className = 'board-gmgr-ws-state';
        stateEl.textContent = info.workspace
          ? `Empty → the shared code workspace ${info.workspace}${folder ? '/' + folder : ''}.`
          : 'Empty → the shared code workspace (none configured yet).';
      } else if (info.valid) {
        stateEl.className = 'board-gmgr-ws-state ok';
        stateEl.textContent = `✓ Agents for “${g.name}” always run in ${info.workspace}${folder ? '/' + folder : ''}.`;
      } else {
        stateEl.className = 'board-gmgr-ws-state bad';
        stateEl.textContent = '✕ Not a usable directory — it must already exist and not be a sensitive path.';
      }
      const sug = overlay.querySelector('#gm-folder-suggest');
      const folders = info.folders || [];
      if (sug) {
        sug.innerHTML = folders.map(f =>
          `<button type="button" class="board-folder-chip${f === folder ? ' selected' : ''}"`
          + ` data-folder="${_esc(f)}" title="Use folder “${_esc(f)}”">${_esc(f)}</button>`).join('');
        sug.parentElement.style.display = folders.length ? '' : 'none';
        sug.querySelectorAll('.board-folder-chip').forEach(chip => {
          chip.addEventListener('click', () => {
            const fi = overlay.querySelector('#gm-folder');
            if (fi) { fi.value = chip.dataset.folder; refreshWsState(g); }
          });
        });
      }
    }).catch(() => {
      stateEl.className = 'board-gmgr-ws-state';
      stateEl.textContent = '';
    });
  };

  const renderDetail = () => {
    const g = _groupById(currentId);
    if (!g) {
      detailBox.innerHTML = '<div class="board-gmgr-placeholder">Select a group on the left,<br>'
        + 'or create one to give a project its own workspace.</div>';
      return;
    }
    detailBox.innerHTML = `
      <div class="board-field">
        <label for="gm-name">Name</label>
        <input class="board-input" id="gm-name" maxlength="100" autocomplete="off" value="${_esc(g.name)}">
      </div>
      <div class="board-field">
        <label for="gm-workspace">Workspace <span style="opacity:.5;font-weight:normal">— this project's own checkout</span></label>
        <input class="board-input" id="gm-workspace" spellcheck="false" autocomplete="off"
               placeholder="empty = the shared code workspace" value="${_esc(g.workspace || '')}">
        <div class="board-gmgr-ws-state" id="gm-ws-state"></div>
      </div>
      <div class="board-field">
        <label for="gm-folder">Folder inside that workspace</label>
        <input class="board-input" id="gm-folder" spellcheck="false" autocomplete="off"
               placeholder="empty = the workspace root itself" value="${_esc(g.folder || '')}">
        <div class="board-group-hint">Relative, e.g. <code>my-app</code> or <code>clients/acme</code>.</div>
      </div>
      <div class="board-field" style="display:none">
        <label>Existing folders there</label>
        <div class="board-folder-suggest" id="gm-folder-suggest"></div>
      </div>
      <div class="board-field">
        <label for="gm-color">Color</label>
        <div class="board-gmgr-row">
          <input type="color" id="gm-color" value="${_esc(g.color || '#8b5cf6')}"
                 style="width:44px;height:32px;padding:2px;background:none;border:none;cursor:pointer;"
                 title="Chip color on the board">
          ${_groupChipHtml(g.name)}
        </div>
      </div>
      <div class="board-field">
        <label for="gm-desc">Description</label>
        <textarea class="board-input" id="gm-desc" rows="2"
                  placeholder="What this project is (optional)">${_esc(g.description || '')}</textarea>
      </div>
      <div class="board-group-error" id="gm-error"></div>
      <div class="board-gmgr-row" style="justify-content:flex-end;">
        <button class="board-btn board-gmgr-danger" id="gm-delete"
                title="Delete the group — its tickets survive and become ungrouped">🗑 Delete</button>
        <button class="board-btn" id="gm-skills">🧠 Skills (${(g.skills || []).length})</button>
        <button class="board-btn primary" id="gm-save">Save</button>
      </div>
      <div class="board-group-hint">
        Every ticket in this group is worked on in this workspace. The only exception is a ticket
        whose title names one explicitly, e.g. <code>[workspace: /srv/other]</code>.
      </div>`;

    const errEl = detailBox.querySelector('#gm-error');
    const wsInput = detailBox.querySelector('#gm-workspace');
    const folderInput = detailBox.querySelector('#gm-folder');
    const saveBtn = detailBox.querySelector('#gm-save');

    refreshWsState(g);
    const scheduleWs = () => { clearTimeout(wsTimer); wsTimer = setTimeout(() => refreshWsState(g), 400); };
    wsInput.addEventListener('input', scheduleWs);
    wsInput.addEventListener('blur', () => { clearTimeout(wsTimer); refreshWsState(g); });
    folderInput.addEventListener('blur', () => refreshWsState(g));

    detailBox.querySelectorAll('input, textarea').forEach(inp => {
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && inp.tagName !== 'TEXTAREA') { e.preventDefault(); saveBtn.click(); }
      });
    });

    saveBtn.addEventListener('click', async () => {
      errEl.textContent = '';
      const name = detailBox.querySelector('#gm-name').value.trim();
      if (!name) { errEl.textContent = 'A group name is required.'; return; }
      // Loading → success/error, never a click with no response.
      saveBtn.disabled = true;
      const label = saveBtn.textContent;
      saveBtn.textContent = 'Saving…';
      try {
        await _updateGroup(g.id, {
          name,
          workspace: wsInput.value.trim(),
          folder: folderInput.value.trim(),
          color: detailBox.querySelector('#gm-color').value,
          description: detailBox.querySelector('#gm-desc').value.trim(),
        });
        await _refreshSkillViews();
        _renderGroupFilter();
        renderList();
        renderDetail();
        _toast(`Group “${name}” saved`);
      } catch (e) {
        errEl.textContent = e.message || 'Failed to save the group';
      } finally {
        saveBtn.disabled = false;
        saveBtn.textContent = label;
      }
    });

    detailBox.querySelector('#gm-skills').addEventListener('click', () => _openGroupSkillsDialog(g.id));

    detailBox.querySelector('#gm-delete').addEventListener('click', async () => {
      if (!confirm(`Delete the group “${g.name}”?\n\nIts tickets are kept — they just become ungrouped.`)) return;
      try {
        await _deleteGroup(g.id);
        currentId = null;
        await _refreshSkillViews();
        _renderGroupFilter();
        currentId = (_groups[0] && _groups[0].id) || null;
        renderList();
        renderDetail();
        _toast('Group deleted');
      } catch (e) {
        errEl.textContent = e.message || 'Failed to delete the group';
      }
    });
  };

  overlay.querySelector('#gm-new').addEventListener('click', () => {
    _openNewGroupDialog({
      onCreated: async (g) => {
        await _refreshSkillViews();
        _renderGroupFilter();
        if (g && g.id) currentId = g.id;
        renderList();
        renderDetail();
      },
    });
  });

  renderList();
  renderDetail();

  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    clearTimeout(wsTimer);
    document.removeEventListener('keydown', onKey, true);
    overlay.remove();
  };
  const onKey = (e) => {
    if (e.key !== 'Escape' || !document.getElementById('board-gmgr-modal')) return;
    // The "New group" dialog and the skills window stack on top of this one —
    // they own Escape while open, so this must not swallow it.
    if (document.getElementById('board-group-modal') || document.getElementById('board-gskills-modal')) return;
    e.preventDefault();
    e.stopPropagation();
    close();
  };
  document.addEventListener('keydown', onKey, true);
  overlay.querySelector('#gm-close').addEventListener('click', close);
  let downOnBackdrop = false;
  overlay.addEventListener('mousedown', (e) => { downOnBackdrop = (e.target === overlay); });
  overlay.addEventListener('click', (e) => { if (e.target === overlay && downOnBackdrop) close(); });
}

function _fmtTok(n) {
  n = Number(n) || 0;
  // A cached agent run reaches millions of billed input tokens, and "3247k"
  // is a number you have to stop and parse. Roll over to M.
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(n >= 10_000_000 ? 0 : 1) + 'M';
  return n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k' : String(n);
}

// Ticket-total AI token usage (accumulated in pipeline_state.tokens by the
// pipeline across all stage runs, including retries and re-assignments).
// Prompt-cache pricing multipliers (Anthropic): a cache READ bills at a tenth
// of the input rate, a cache WRITE at 1.25x. Folding both into an "effective
// input token" count lets the chat's own MODEL_PRICING table price a run
// without teaching it about caching.
const _CACHE_READ_RATE = 0.1;
const _CACHE_WRITE_RATE = 1.25;

function _effectiveInputTokens(t) {
  return (Number(t.in) || 0)
    + (Number(t.cache_read) || 0) * _CACHE_READ_RATE
    + (Number(t.cache_write) || 0) * _CACHE_WRITE_RATE;
}

// Dollar estimate for a token bucket, or null when nothing is billable.
// Per-model because a ticket's stages can run on different models/endpoints —
// and a local or subscription endpoint costs nothing per token, so it must not
// be billed at cloud rates.
function _aiCost(tok) {
  const perModel = tok && tok.per_model;
  if (!perModel) return null;
  let total = 0;
  let priced = false;
  for (const [model, t] of Object.entries(perModel)) {
    if (!isCostTrackedEndpoint(t.endpoint)) continue;
    const c = getModelCost(model, _effectiveInputTokens(t), Number(t.out) || 0);
    if (c == null) continue;
    total += c;
    priced = true;
  }
  return priced ? total : null;
}

function _fmtCost(usd) {
  if (usd == null) return '';
  if (usd > 0 && usd < 0.01) return '<$0.01';
  return '$' + usd.toFixed(usd < 1 ? 3 : 2);
}

function _aiTokensHtml(ps) {
  const tok = ps && ps.tokens;
  if (!tok || (!tok.in && !tok.out && !tok.cache_read)) return '';
  // `in` alone reads as ~50 tokens for a whole cached agent run — the billed
  // input is fresh + cache traffic, so show the sum and break it out on hover.
  const cached = (Number(tok.cache_read) || 0) + (Number(tok.cache_write) || 0);
  const totalIn = (Number(tok.in) || 0) + cached;
  const title = `Total AI tokens for this ticket — input ${_fmtTok(totalIn)}`
    + (cached ? ` (${_fmtTok(tok.in)} fresh + ${_fmtTok(cached)} from the prompt cache)` : '')
    + ` / output ${_fmtTok(tok.out)}`;
  const cost = _aiCost(tok);
  const costHtml = cost == null ? ''
    : ` · <span title="Estimated at this model's list price; cache reads bill at 0.1x and writes at 1.25x">~${_fmtCost(cost)}</span>`;
  // Effort next to spend: rounds and tool calls are what you actually want when
  // asking "why did this ticket cost that much / why did it stop there".
  const rounds = Number(tok.rounds) || 0;
  const calls = Number(tok.tool_calls) || 0;
  const effort = rounds
    ? ` · <span title="Agent rounds and tool calls across every stage run on this ticket">↻ ${rounds} ⚒ ${calls}</span>`
    : '';
  return `<span class="board-card-meta" data-id="tokens" title="${_esc(title)}">Σ ${_fmtTok(totalIn)} in / ${_fmtTok(tok.out)} out${costHtml}${effort}</span>`;
}

// Duration for the live panel: seconds while it's short, m:ss once it matters.
function _fmtDur(s) {
  const n = Math.max(0, Math.round(Number(s) || 0));
  if (n < 60) return n + 's';
  const m = Math.floor(n / 60);
  return m < 60 ? `${m}m ${String(n % 60).padStart(2, '0')}s`
                : `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

// Live view of the stage that is running right now — round, current command
// with its elapsed time and output tail, and the agent's own text as it
// streams. Without this a stage is invisible until it ends, so a wedged run
// and a working one look identical for as long as they last.
// Every element here carries a `data-id`, and that is load-bearing rather than
// decorative: this block is re-rendered every couple of seconds and it CHANGES
// SHAPE as it goes — the tool row appears while a command runs and is gone the
// moment it finishes, "Thinking" gives way to "Agent", the step counter shows
// up with the first round. Matching such a list positionally makes every
// element after the change point line up with the wrong node, and the output
// pane — the one thing in the dialog someone is actually reading — gets
// rebuilt, which sends its scrollbar back to the top. Keyed, each part is
// found again by name, and the panes are simply left alone.
function _aiLiveHtml(ps) {
  const live = ps && ps.live;
  if (!live || typeof live !== 'object') return '';
  const parts = [];

  const round = Number(live.round) || 0;
  const maxRounds = Number(live.max_rounds) || 0;
  const head = [];
  if (round) head.push(`<span class="board-card-meta" data-id="step">Step ${round}${maxRounds ? ' / ' + maxRounds : ''}</span>`);
  if (live.elapsed_s) head.push(`<span class="board-card-meta" data-id="elapsed" title="Time this stage has been running">⏱ ${_fmtDur(live.elapsed_s)}</span>`);
  if (live.tool_calls) head.push(`<span class="board-card-meta" data-id="calls" title="Tool calls in this stage run">⚒ ${_esc(String(live.tool_calls))}</span>`);
  if (live.model) head.push(`<span class="board-card-meta" data-id="model">${_esc(live.model)}</span>`);
  if (head.length) parts.push(`<div class="board-ai-live-head" data-id="head">${head.join('')}</div>`);

  if (live.note) parts.push(`<div class="board-ai-live-note" data-id="note">${_esc(live.note)}</div>`);

  if (live.tool) {
    // A command still running after a couple of minutes is the thing worth
    // seeing — that is exactly the state that used to be invisible.
    const secs = Number(live.tool_elapsed_s) || 0;
    parts.push(
      `<div class="board-ai-live-tool" data-id="tool">` +
        `<span class="${secs >= 120 ? 'slow' : 'cmd'}" data-id="tool-name">▸ ${_esc(live.tool)}` +
        (secs ? ` · ${_fmtDur(secs)}` : '') + `</span>\n` +
        `<span class="cmd" data-id="tool-cmd">${_esc(String(live.command || '').slice(0, 600))}</span>` +
        (live.tail ? `<div class="board-ai-live-out" data-id="out" data-live-scroll="out">${_esc(live.tail)}</div>` : '') +
      `</div>`);
  } else if (live.tail) {
    // Tail of the tool that just finished, while the next round spins up. Same
    // `data-id="tool"` wrapper and `data-id="out"` pane as the branch above, so
    // the finishing command takes its two labels away and leaves the output
    // pane — with the reader's scroll position — standing.
    parts.push('<div class="board-ai-live-tool" data-id="tool">'
      + `<div class="board-ai-live-out" data-id="out" data-live-scroll="out">${_esc(live.tail)}</div></div>`);
  }

  if (live.text) {
    parts.push('<div class="board-ai-live-label" data-id="say-label">Agent</div>');
    parts.push(`<div class="board-ai-live-text" data-id="say" data-live-scroll="text">${_esc(live.text)}</div>`);
  } else if (live.thinking) {
    // Only while there is no visible text yet: once the agent starts writing,
    // its answer is the more useful thing to show.
    parts.push('<div class="board-ai-live-label" data-id="say-label">Thinking</div>');
    parts.push(`<div class="board-ai-live-text thinking" data-id="say" data-live-scroll="thinking">${_esc(live.thinking)}</div>`);
  }

  if (!parts.length) return '';
  return `<div class="board-ai-live" id="bd-ai-live" data-id="ai-live">${parts.join('')}</div>`;
}

function _aiSectionHtml(t) {
  const ps = _pipelineState(t);
  const running = _isAiRunning(t);
  const tokHtml = _aiTokensHtml(ps);
  if (running) {
    const stage = ps.stage ? _esc(ps.stage) : 'AI';
    return `
      <div class="board-ai-box" id="bd-ai-box" data-id="ai">
        <span class="board-ai-pill" data-id="pill"><span class="board-ai-dot"></span>✦ AI working…</span>
        <span class="board-card-meta" id="bd-ai-status" data-id="status">Stage: ${stage}</span>
        ${tokHtml}
        <span style="flex:1" data-id="spacer"></span>
        <button class="board-btn" id="bd-stop-ai" data-id="stop" title="Stop the AI pipeline for this ticket">⏹ Stop</button>
      </div>
      ${_aiLiveHtml(ps)}`;
  }
  // Not running any more → the one-line verdict of the last run goes first, so
  // "did it work?" is answered before any of the long stage comments.
  const verdict = _verdictBannerHtml(t);
  // Show the assign button for any New ticket that is not currently running —
  // including one whose earlier run was stopped or errored (re-assign).
  if (t.status === 'New') {
    return `${verdict}
      <div class="board-ai-box" id="bd-ai-box" data-id="ai">
        <button class="board-btn" id="bd-assign-ai" data-id="assign" title="Assign the AI pipeline to this ticket">✦ Assign to AI</button>
        <span class="board-card-meta" id="bd-ai-status" data-id="status">${ps && ps.status === 'stopped' ? '⏹ previous run stopped' : ''}</span>
        ${tokHtml}
      </div>`;
  }
  // Enrolled but not currently running → surface the parked/errored/finished state.
  if (ps && ps.status && ps.status !== 'done') {
    const label = ps.status === 'error' ? '⚠️ AI stopped'
      : ps.status === 'stopped' ? '⏹ AI stopped by user'
      : `✦ AI: ${_esc(ps.status)}`;
    const detail = ps.stage ? ` (${_esc(ps.stage)})` : '';
    return `${verdict}
      <div class="board-ai-box" id="bd-ai-box" data-id="ai">
        <span class="board-card-meta" id="bd-ai-status" data-id="status">${label}${detail}</span>
        ${tokHtml}
      </div>`;
  }
  // Finished (done) pipelines keep their cost visible.
  if (tokHtml) {
    return `${verdict}<div class="board-ai-box" id="bd-ai-box" data-id="ai">${tokHtml}</div>`;
  }
  // No token badge at all — the verdict alone is still worth showing.
  return verdict;
}

function _skillChipsHtml(t) {
  const own = t.skills || [];
  const ownLower = new Set(own.map(s => String(s).toLowerCase()));
  const group = _groupByName(t.group);
  // Group defaults apply to every ticket in the group; hide ones the ticket
  // already carries itself so each skill renders exactly once.
  const inherited = (group && group.skills || []).filter(s => !ownLower.has(String(s).toLowerCase()));
  const chips = own.map(s =>
    `<span class="board-chip" title="Attached skill — its SKILL.md is injected into the AI coder's context">🧠 ${_esc(s)}` +
    ` <button class="bd-skill-remove" data-skill="${_esc(s)}" title="Remove skill from this ticket"` +
    ` style="background:none;border:none;cursor:pointer;opacity:.6;padding:0 2px;">✕</button></span>`
  ).concat(inherited.map(s =>
    `<span class="board-chip" style="opacity:.75;border-style:dashed;" title="Group default — applies to every ticket in '${_esc(t.group || '')}'">🧠 ${_esc(s)} <em style="opacity:.6;font-style:normal;font-size:.85em">(group)</em>` +
    ` <button class="bd-gskill-remove" data-skill="${_esc(s)}" title="Remove from the group's defaults (affects all its tickets)"` +
    ` style="background:none;border:none;cursor:pointer;opacity:.6;padding:0 2px;">✕</button></span>`
  ));
  if (!chips.length) return '<span style="opacity:.4">None — the pipeline runs without extra skills</span>';
  return chips.join('');
}

const _CARET_SVG = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor"'
  + ' stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';

// Searchable dropdown over the installed skills (Brain → Skills), mounted into
// `host`. Shared by the ticket dialog and the group-skills popup — they attach
// the very same way and differ only in the row they persist to.
//
//   opts.idPrefix — namespaces the element ids ('bd' → #bd-skill-input)
//   opts.assigned — () => names already attached; they drop out of the list
//   opts.onPick   — (canonicalName) => void, once per committed pick
//   opts.inline   — render the list in the layout (always open) instead of as
//                   a dropdown; for a window whose whole job is picking skills
//
// Deliberately not a datalist element: Firefox suppresses those under
// autocomplete="off", and their `change` event only fires on blur, so a
// clicked suggestion appeared to do nothing until the field was left.
function _mountSkillPicker(host, opts) {
  const idp = opts.idPrefix || 'sk';
  const inline = opts.inline === true;
  host.innerHTML = `
    <div class="bd-skill-combo${inline ? ' bd-skill-inline' : ''}">
      <input class="board-input" id="${idp}-skill-input" role="combobox" aria-expanded="${inline}"
             aria-controls="${idp}-skill-menu" aria-autocomplete="list" autocomplete="off"
             placeholder="${_esc(opts.placeholder || 'Search installed skills (Brain → Skills)…')}">
      ${inline ? '' : `<button type="button" class="bd-skill-caret" id="${idp}-skill-caret" tabindex="-1"
              aria-label="Show all installed skills">${_CARET_SVG}</button>`}
      <div class="bd-skill-menu${inline ? ' bd-skill-menu-inline' : ''}" id="${idp}-skill-menu"
           role="listbox"${inline ? '' : ' hidden'}></div>
    </div>`;
  const skillInput = host.querySelector(`#${idp}-skill-input`);
  const skillMenu = host.querySelector(`#${idp}-skill-menu`);
  const skillCaret = host.querySelector(`#${idp}-skill-caret`);

  const known = new Map();  // lower-case name -> canonical name
  let catalog = [];         // [{ name, hint }] — every installed skill, sorted
  let activeIdx = -1;
  const useCatalog = (list) => {
    catalog = list;
    known.clear();
    list.forEach(sk => known.set(sk.name.toLowerCase(), sk.name));
  };
  // Seed from the cache so a re-rendered dialog (every chip add does one) has
  // its list right away, then revalidate in the background — skills installed
  // via Brain → Skills mid-session still show up.
  if (_skillCatalog) useCatalog(_skillCatalog);
  fetch(`${API_BASE}/api/skills`, { credentials: 'same-origin' })
    .then(r => (r.ok ? r.json() : { skills: [] }))
    .then(d => {
      const byName = new Map();
      (d.skills || []).forEach(sk => {
        const name = String(sk?.name || '').trim();
        if (!name || byName.has(name.toLowerCase())) return;
        byName.set(name.toLowerCase(), {
          name,
          hint: [sk.category, String(sk.description || '').slice(0, 80)].filter(Boolean).join(' — '),
        });
      });
      _skillCatalog = [...byName.values()].sort((a, b) => a.name.localeCompare(b.name));
      useCatalog(_skillCatalog);
      if (!skillMenu.hidden) renderMenu();
    })
    .catch(() => {});

  // Everything installed, minus what is already attached, narrowed by whatever
  // is typed. Recomputed per render so the list stays honest as chips come and go.
  const visibleSkills = () => {
    const assigned = new Set((opts.assigned() || []).map(s => String(s).toLowerCase()));
    const q = skillInput.value.trim().toLowerCase();
    return catalog.filter(sk =>
      !assigned.has(sk.name.toLowerCase())
      && (!q || sk.name.toLowerCase().includes(q) || sk.hint.toLowerCase().includes(q)));
  };
  const renderMenu = () => {
    const items = visibleSkills();
    if (activeIdx >= items.length) activeIdx = items.length - 1;
    if (items.length) {
      skillMenu.innerHTML = items.map((sk, i) =>
        `<div class="bd-skill-opt${i === activeIdx ? ' active' : ''}" role="option"`
        + ` aria-selected="${i === activeIdx}" data-name="${_esc(sk.name)}">`
        + `<span class="bd-skill-opt-name">${_esc(sk.name)}</span>`
        + (sk.hint ? `<span class="bd-skill-opt-hint">${_esc(sk.hint)}</span>` : '')
        + `</div>`).join('');
    } else {
      skillMenu.innerHTML = `<div class="bd-skill-menu-empty">${
        catalog.length ? 'No matching skill' : 'No skills installed — add them in Brain → Skills'
      }</div>`;
    }
  };
  let unregEsc = () => {};
  // Inline lists are always open, so open/close collapse to a repaint and a
  // no-op: no Escape registration to steal the dialog's own Escape, and no
  // blur-close that would hide the list the moment the search box is left.
  const openMenu = () => {
    if (inline) { renderMenu(); return; }
    if (!skillMenu.hidden) return;
    skillMenu.hidden = false;
    skillInput.setAttribute('aria-expanded', 'true');
    renderMenu();
    // The dialog body is its own scroll box — make sure the menu has room.
    skillInput.closest('.board-field')?.scrollIntoView({ block: 'nearest' });
    // Escape closes this dropdown, not the surrounding dialog: the global
    // arbiter in ui.js pops the menu stack before it considers modals. The
    // guard keeps a torn-down dialog from acting on a detached node.
    unregEsc = registerMenuDismiss(() => { if (skillMenu.isConnected) closeMenu(); });
  };
  const closeMenu = () => {
    if (inline) return;
    unregEsc();
    unregEsc = () => {};
    skillMenu.hidden = true;
    activeIdx = -1;
    skillInput.setAttribute('aria-expanded', 'false');
  };
  const attachSkill = (name) => {
    const canonical = known.get(String(name || '').trim().toLowerCase());
    skillInput.value = '';
    closeMenu();
    if (!canonical) { _toast('No installed skill with that name'); return; }
    if ((opts.assigned() || []).some(s => String(s).toLowerCase() === canonical.toLowerCase())) return;
    opts.onPick(canonical);
  };

  skillInput.addEventListener('focus', openMenu);
  skillInput.addEventListener('input', () => { activeIdx = -1; openMenu(); renderMenu(); });
  skillCaret?.addEventListener('mousedown', (e) => {   // absent in inline mode
    e.preventDefault();  // don't steal focus from the input
    if (skillMenu.hidden) { skillInput.focus(); openMenu(); } else { closeMenu(); }
  });
  // mousedown, not click: the pick has to land before the input's blur tears
  // the menu down. Swallowing the default also keeps focus during a scrollbar
  // drag inside the menu.
  skillMenu.addEventListener('mousedown', (e) => {
    e.preventDefault();
    const opt = e.target.closest('.bd-skill-opt');
    if (opt) attachSkill(opt.dataset.name);
  });
  skillInput.addEventListener('blur', closeMenu);
  skillInput.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (skillMenu.hidden) { openMenu(); return; }
      const items = visibleSkills();
      if (!items.length) return;
      activeIdx = e.key === 'ArrowDown'
        ? (activeIdx + 1) % items.length
        : (activeIdx <= 0 ? items.length - 1 : activeIdx - 1);
      renderMenu();
      skillMenu.querySelector('.bd-skill-opt.active')?.scrollIntoView({ block: 'nearest' });
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const items = visibleSkills();
      if (activeIdx >= 0 && items[activeIdx]) attachSkill(items[activeIdx].name);
      else if (items.length === 1) attachSkill(items[0].name);
      else if (skillInput.value.trim()) attachSkill(skillInput.value.trim());
    }
    // Escape is not handled here — the arbiter in ui.js pops the menu stack
    // in the capture phase, so this handler never sees it.
  });
  if (inline) renderMenu();   // nothing opens it later — it starts visible
  // refresh() lets an inline owner repaint once its save lands: assigned()
  // only reports the new skill after the write round-trips.
  return { input: skillInput, focus: () => skillInput.focus(), refresh: renderMenu };
}

// Skills persist immediately (like comments) — no Save click. Both writers
// repaint the board and any open ticket dialog, so a chip lands the moment it
// is picked instead of waiting for a close/reopen.
async function _refreshSkillViews() {
  await _fetchTickets();
  if (document.getElementById(MODAL_ID)) _renderBoard();
  if (_detailId) await _reloadDetail(_detailId);
}

async function _saveTicketSkills(ticketId, skills) {
  try { await _updateTicket(ticketId, { skills }); }
  catch (_) { _toast('Failed to update skills'); return false; }
  await _refreshSkillViews();
  return true;
}

async function _saveGroupSkills(group, skills) {
  if (!group) { _toast('Group not found'); return false; }
  try { await _updateGroup(group.id, { skills }); }
  catch (_) { _toast('Failed to update the group defaults'); return false; }
  await _refreshSkillViews();
  return true;
}


function _detailHtml(t) {
  const prioOpts = ['', 'low', 'medium', 'high'].map(p =>
    `<option value="${p}"${(t.priority || '') === p ? ' selected' : ''}>${p ? p : '—'}</option>`).join('');
  const statusOpts = STATUSES.map(s =>
    `<option value="${s}"${t.status === s ? ' selected' : ''}>${s}</option>`).join('');
  const knownGroups = _groups.map(g => g.name);
  if (t.group && !knownGroups.some(n => n.toLowerCase() === t.group.toLowerCase())) knownGroups.push(t.group);
  const groupOpts = ['<option value="">—</option>']
    .concat(knownGroups.map(n =>
      `<option value="${_esc(n)}"${(t.group || '').toLowerCase() === n.toLowerCase() ? ' selected' : ''}>${_esc(n)}</option>`))
    .concat(['<option value="__new__">+ New group…</option>']).join('');
  const comments = (t.comments || []).map(_commentHtml).join('') || '<div class="board-empty" style="text-align:left">No comments yet</div>';
  const history = (t.history || []).map(_historyHtml).join('') || '<div class="board-empty" style="text-align:left">No history</div>';
  const attachments = (t.attachments || []).map(_attachmentHtml).join('') || '<div class="board-empty" style="text-align:left">No attachments yet</div>';
  return `
    <div class="modal-content board-detail-content">
      <div class="modal-header">
        <h4>Ticket</h4>
        ${_queueBadgeHtml(t)}
        <span style="flex:1"></span>
        <button class="close-btn" id="board-detail-close">✖</button>
      </div>
      <!-- Every direct child of .board-detail-body carries a data-id. The
           incremental update matches keyed children by name instead of by
           position, and position is exactly what breaks here: the AI box and
           the "Linked tickets" pair appear and disappear while the dialog is
           open, and without keys everything below them shifts by one and gets
           rewritten into the wrong node. -->
      <div class="board-detail-body">
        <div class="board-field" data-id="title">
          <label>Title</label>
          <input class="board-input" id="bd-title" value="${_esc(t.title || '')}">
        </div>
        <div class="board-row" data-id="meta">
          <div class="board-field"><label>Column</label>
            <select class="board-select" id="bd-status">${statusOpts}</select></div>
          <div class="board-field"><label>Priority</label>
            <select class="board-select" id="bd-priority">${prioOpts}</select></div>
          <div class="board-field"><label>Assignee</label>
            <input class="board-input" id="bd-assignee" value="${_esc(t.assignee || '')}" placeholder="—"></div>
          <div class="board-field"><label>Group</label>
            <select class="board-select" id="bd-group" title="Project group — the AI pipeline always works in this group's workspace">${groupOpts}</select></div>
        </div>
        <div class="board-field" data-id="skills">
          <label>Skills <span style="opacity:.5;font-weight:normal">— the AI coder follows these procedures</span></label>
          <div id="bd-skill-chips" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px;">${_skillChipsHtml(t)}</div>
          <div style="display:flex;gap:6px;">
            <!-- _mountSkillPicker() fills this in _bindDetailEvents (ids: #bd-skill-*) -->
            <div id="bd-skill-picker" style="flex:1;min-width:0;"></div>
            ${t.group ? `<select class="board-select" id="bd-skill-scope" title="Attach to just this ticket, or as a default for every ticket in the group" style="max-width:11em">
              <option value="ticket">this ticket</option>
              <option value="group">group default</option>
            </select>` : ''}
          </div>
        </div>
        <div class="board-field" data-id="description">
          <label>Description
            <button class="board-md-edit" id="bd-desc-edit" title="Edit description">✏️ Edit</button>
          </label>
          <div class="board-md" id="bd-desc-view">${t.description ? _md(t.description) : '<span style="opacity:.4">No description</span>'}</div>
          <textarea class="board-textarea" id="bd-description" placeholder="Add a description…" style="display:none">${_esc(t.description || '')}</textarea>
        </div>
        <div style="display:flex;gap:8px;align-items:center;" data-id="actions">
          <button class="board-btn primary" id="bd-save">Save changes</button>
          ${t.archived
            ? '<button class="board-btn" id="bd-archive-toggle" data-action="restore" title="Move this ticket back into its column">↩ Restore from archive</button>'
            : '<button class="board-btn" id="bd-archive-toggle" data-action="archive" title="Move this ticket into the archive (nothing is deleted)">🗄 Archive</button>'}
          <button class="board-btn" id="bd-delete" style="color:var(--red);border-color:color-mix(in srgb,var(--red) 30%,transparent);">Delete ticket</button>
          <span style="flex:1"></span>
          <span class="board-card-meta">created ${_esc(_timeAgo(t.created_at))}</span>
        </div>

        ${_aiSectionHtml(t)}
        ${_linkedHtml(t)}

        <div class="board-section-title" data-id="attachments-title">Attachments</div>
        <div class="board-attachments" id="bd-attachments" data-id="attachments">${attachments}</div>
        <div class="board-field" data-id="attach-add">
          <input type="file" id="bd-attachment-input" accept="image/png,image/jpeg,image/gif,image/webp" style="display:none">
          <div><button class="board-btn" id="bd-attachment-add">📎 Attach image</button></div>
        </div>

        <div class="board-section-title" data-id="comments-title">Comments</div>
        <div id="bd-comments" data-id="comments">${comments}</div>
        <div class="board-field" data-id="comment-add">
          <textarea class="board-textarea" id="bd-comment-input" placeholder="Write a comment…" style="min-height:56px"></textarea>
          <div><button class="board-btn primary" id="bd-comment-add" style="margin-top:6px;">Comment</button></div>
        </div>

        <div class="board-section-title" data-id="history-title">History</div>
        <div class="board-history" id="bd-history" data-id="history">${history}</div>
      </div>
    </div>`;
}

// Linked tickets: the origin this ticket came from + follow-ups derived from it.
function _linkedHtml(t) {
  const parent = t.parent;
  const children = t.children || [];
  if (!parent && !children.length) return '';
  let rows = '';
  if (parent) rows += _linkRowHtml(parent, '↑ origin');
  for (const c of children) rows += _linkRowHtml(c, '↳ follow-up');
  // Two keyed children, not one wrapper: they are direct children of the
  // dialog body, and the reviewer can spawn a follow-up ticket mid-run — the
  // pair has to be able to appear without displacing anything below it.
  return `<div class="board-section-title" data-id="links-title">Linked tickets</div>`
    + `<div class="board-links" id="bd-links" data-id="links">${rows}</div>`;
}

function _linkRowHtml(l, kind) {
  return `
    <div class="board-link-row" data-id="${_esc(l.id)}" title="Open ticket">
      <span class="board-link-kind">${_esc(kind)}</span>
      <span class="board-link-title">${_esc(l.title || 'Untitled')}</span>
      <span class="board-chip">${_esc(l.status || '')}</span>
    </div>`;
}

// One stage run's stats, as a row of chips under the comment header.
function _commentStatsHtml(m) {
  if (!m || !(m.tokens_in || m.tokens_out || m.cache_read)) return '';
  const chips = [];
  // Same accounting as the ticket total: cached input is billed input.
  const cached = (Number(m.cache_read) || 0) + (Number(m.cache_write) || 0);
  const totalIn = (Number(m.tokens_in) || 0) + cached;
  const tokTitle = `${m.model || 'AI'} — input ${_fmtTok(totalIn)}`
    + (cached ? ` (${_fmtTok(m.tokens_in)} fresh + ${_fmtTok(cached)} from the prompt cache)` : '')
    + ` / output ${_fmtTok(m.tokens_out)}`;
  chips.push(`<span class="board-stat" title="${_esc(tokTitle)}">⛁ ${_fmtTok(totalIn)} in · ${_fmtTok(m.tokens_out)} out</span>`);

  const cost = m.model && isCostTrackedEndpoint(m.endpoint)
    ? getModelCost(m.model, _effectiveInputTokens({
        in: m.tokens_in, cache_read: m.cache_read, cache_write: m.cache_write,
      }), Number(m.tokens_out) || 0)
    : null;
  if (cost != null) {
    chips.push(`<span class="board-stat board-stat--cost" title="Estimated at ${_esc(m.model || '')} list price; cache reads bill at 0.1x, writes at 1.25x">~${_fmtCost(cost)}</span>`);
  }
  // "59/100" says the run was cut off; "3/100" says it stopped early on its
  // own. Same number, opposite diagnosis — so always show the cap next to it.
  if (m.rounds) {
    const capped = m.max_rounds && m.rounds >= m.max_rounds;
    chips.push(`<span class="board-stat${capped ? ' board-stat--capped' : ''}"`
      + ` title="${capped ? 'Ran out of rounds — cut off mid-task' : 'Agent rounds used'}`
      + `${m.max_rounds ? ' (stage cap ' + m.max_rounds + ')' : ''}">`
      + `↻ ${m.rounds}${m.max_rounds ? '/' + m.max_rounds : ''}</span>`);
  }
  if (m.tool_calls) {
    chips.push(`<span class="board-stat" title="Tool calls this stage made">⚒ ${_fmtTok(m.tool_calls)}</span>`);
  }
  // ODYSSEUS_TICKET_DEBUG_STATS only — which tools actually ate the rounds.
  if (m.tools && Object.keys(m.tools).length) {
    const list = Object.entries(m.tools).map(([n, n2]) => `${_esc(n)}×${n2}`).join('  ·  ');
    chips.push(`<span class="board-comment-tools" title="Tool calls by name (ODYSSEUS_TICKET_DEBUG_STATS)">⚙ ${list}</span>`);
  }
  return `<div class="board-comment-stats">${chips.join('')}</div>`;
}

function _commentHtml(c) {
  return `
    <div class="board-comment" data-id="${_esc(c.id)}">
      <div class="board-comment-head">
        <span class="board-comment-author">${_esc(c.author || 'unknown')}</span>
        <span>· ${_esc(_timeAgo(c.created_at))}</span>
        <button class="board-comment-del" data-id="${_esc(c.id)}" title="Delete">🗑</button>
      </div>
      ${_commentStatsHtml(c.meta)}
      <div class="board-comment-body board-md">${_md(c.body)}</div>
    </div>`;
}

function _humanSize(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function _attachmentHtml(a) {
  return `
    <div class="board-attachment" data-id="${_esc(a.id)}">
      <a href="${_esc(a.url)}" target="_blank" rel="noopener" title="Open full size">
        <img class="board-attachment-img" src="${_esc(a.url)}" alt="${_esc(a.file_name || 'attachment')}" loading="lazy">
      </a>
      <div class="board-attachment-meta">
        <span class="board-attachment-name" title="${_esc(a.file_name || '')}">${_esc(a.file_name || '')}</span>
        <span class="board-attachment-size">${_esc(_humanSize(a.size_bytes))}</span>
      </div>
      <button class="board-attachment-del" data-id="${_esc(a.id)}" title="Delete attachment">🗑</button>
    </div>`;
}

function _historyHtml(e) {
  let label;
  switch (e.event_type) {
    case 'created': label = `created in <b>${_esc(e.to_value || '')}</b>`; break;
    case 'moved': label = `moved <b>${_esc(e.from_value || '')}</b> → <b>${_esc(e.to_value || '')}</b>`; break;
    case 'edited': label = `edited <b>${_esc(e.field || '')}</b>${e.to_value ? ` to “${_esc(e.to_value)}”` : ''}`; break;
    case 'commented': label = 'added a comment'; break;
    case 'linked': label = `linked ${_esc(e.field || 'ticket')} <b>${_esc((e.to_value || '').slice(0, 8))}</b>`; break;
    case 'attached': label = `attached <b>${_esc(e.to_value || 'an image')}</b>`; break;
    case 'attachment_deleted': label = `removed attachment <b>${_esc(e.to_value || '')}</b>`; break;
    case 'archived': label = 'moved the ticket to the archive'; break;
    case 'unarchived': label = 'restored the ticket from the archive'; break;
    default: label = _esc(e.event_type);
  }
  const who = e.actor ? _esc(e.actor) : 'someone';
  // Keyed like comments and attachments: the pipeline writes history rows all
  // through a run, and an unkeyed list is matched positionally — one new event
  // at the top would rewrite every row below it on every poll.
  return `<div class="board-hist-row" data-id="${_esc(e.id || e.created_at || '')}"><span class="board-hist-dot">●</span><span><b>${who}</b> ${label}</span><span class="board-hist-time">${_esc(_timeAgo(e.created_at))}</span></div>`;
}

// Wires the dialog. Runs after the first paint AND after every incremental
// update, so every binding goes through _on(): a node that survived the update
// still carries its listener and must not get a second one (that would delete a
// comment twice, post a comment twice, …). Handlers read the ticket from
// `_detailData`, which the render below keeps current — a listener bound once
// must not close over the first render's stale data.
function _bindDetailEvents(modal, data) {
  const id = data.id;
  _detailData = data;
  _on(modal.querySelector('#board-detail-close'), 'click', () => _handleCloseTicketModal());

  // Window chrome: the dialog drags, edge-docks and top-snaps to fullscreen
  // exactly like the board window, via the same shared helper. Bound once —
  // the incremental update keeps header + content, along with any position the
  // user dragged them to.
  const dContent = modal.querySelector('.modal-content');
  const dHeader = modal.querySelector('.modal-header');
  if (dContent && dHeader && !_boundEvents.has(dHeader)) {
    makeWindowDraggable(modal, {
      content: dContent,
      header: dHeader,
      fsClass: FS_CLASS,
      enableFullscreen: true,
      skipSelector: 'button, input, select, textarea, .close-btn, .board-btn, .board-icon-btn',
      onEnterFullscreen: () => _enterFullscreenEl(modal, dContent),
      onExitFullscreen: (cx, cy) => _exitFullscreenEl(modal, dContent, cx, cy),
    });
    _on(dHeader, 'dblclick', (e) => {
      if (e.target.closest('button, input, select, textarea')) return;
      if (modal.classList.contains(FS_CLASS)) _exitFullscreenEl(modal, dContent, null, null);
      else _enterFullscreenEl(modal, dContent);
    });
  }

  const descEditBtn = modal.querySelector('#bd-desc-edit');
  if (descEditBtn) {
    _on(descEditBtn, 'click', () => {
      const view = modal.querySelector('#bd-desc-view');
      const ta = modal.querySelector('#bd-description');
      if (!ta) return;
      const editing = ta.style.display !== 'none';
      if (editing) {
        ta.style.display = 'none';
        if (view) view.style.display = '';
        descEditBtn.textContent = '✏️ Edit';
      } else {
        if (view) view.style.display = 'none';
        ta.style.display = '';
        ta.focus();
        descEditBtn.textContent = '👁 Preview';
      }
    });
  }

  _on(modal.querySelector('#bd-status'), 'change', async (e) => {
    try {
      await _moveTicket(id, e.target.value, null);
      await _fetchTickets();
      if (document.getElementById(MODAL_ID)) _renderBoard();
      _reloadDetail(id);
    } catch (_) { _toast('Failed to change column'); }
  });

  // "+ New group…" in the group select opens a styled dialog (the old browser
  // prompt() is blocked in some contexts, and its temp <option> did not
  // survive the live-poll re-render). The dialog creates the group via
  // POST /groups right away, so it exists server-side and persists.
  const groupSel = modal.querySelector('#bd-group');
  if (groupSel) {
    _on(groupSel, 'change', () => {
      if (groupSel.value !== '__new__') return;
      const prev = (_detailData && _detailData.group) || '';
      _openNewGroupDialog({
        onCancel: () => { groupSel.value = prev; },
        onCreated: (g) => {
          if (!_groups.some(x => String(x.name || '').toLowerCase() === g.name.toLowerCase())) {
            _groups.push(g);
            _groups.sort((a, b) => String(a.name || '').localeCompare(String(b.name || '')));
          }
          let opt = [...groupSel.options].find(o => o.value.toLowerCase() === g.name.toLowerCase());
          if (!opt) {
            opt = document.createElement('option');
            opt.value = g.name; opt.textContent = g.name;
            groupSel.insertBefore(opt, groupSel.querySelector('option[value="__new__"]'));
          }
          groupSel.value = opt.value;
          _renderGroupFilter();
        },
      });
    });
  }

  _on(modal.querySelector('#bd-save'), 'click', async () => {
    const gv = groupSel ? groupSel.value : '';
    const patch = {
      title: modal.querySelector('#bd-title').value.trim() || 'Untitled',
      description: modal.querySelector('#bd-description').value,
      priority: modal.querySelector('#bd-priority').value || null,
      assignee: modal.querySelector('#bd-assignee').value.trim() || null,
      group: gv === '__new__' ? ((_detailData && _detailData.group) || '') : gv,
    };
    try {
      await _updateTicket(id, patch);
      await _fetchTickets();
      if (document.getElementById(MODAL_ID)) _renderBoard();
      _reloadDetail(id);
    } catch (_) { _toast('Failed to save'); }
  });

  // Archive / restore share ONE stable button id: _reloadDetail morphs the
  // dialog in place and reuses the same DOM node (it only rewrites the
  // attributes), so two ids on the same node would keep the first binding
  // forever. The current action is read off `data-action` at click time.
  _on(modal.querySelector('#bd-archive-toggle'), 'click', async (e) => {
    const btn = e.currentTarget;
    const restoring = btn.dataset.action === 'restore';
    try {
      if (restoring) await _unarchiveTicket(id);
      else await _archiveTicket(id);
    } catch (_) { _toast(restoring ? 'Failed to restore' : 'Failed to archive'); return; }
    await _fetchTickets();
    if (_archiveOpen) { await _fetchArchived(); _renderArchive(); }
    if (document.getElementById(MODAL_ID)) _renderBoard();
    _reloadDetail(id);
  });

  // Skills: the shared picker (_mountSkillPicker) plus the chip row. Chips
  // persist immediately — no Save click needed. When the ticket is grouped,
  // the scope select writes the skill to the GROUP's defaults instead, which
  // applies to every ticket in it.
  const skillHost = modal.querySelector('#bd-skill-picker');
  if (skillHost) {
    const scopeSel = modal.querySelector('#bd-skill-scope');
    // Read through _detailData, not the captured `data`: the picker is mounted
    // once and stays mounted across updates, so a closure over the first
    // render's skill list would go stale.
    const ticketSkills = () => (_detailData && _detailData.skills) || [];
    const ticketGroup = () => _groupByName(_detailData && _detailData.group);
    // Both chip kinds count as "already attached": re-adding an inherited
    // skill to the ticket would only render the same name twice.
    const effectiveSkills = () => {
      const g = ticketGroup();
      return [...ticketSkills(), ...((g && g.skills) || [])];
    };
    if (!_boundEvents.has(skillHost)) {
      _boundEvents.set(skillHost, new Set(['mounted']));
      _mountSkillPicker(skillHost, {
        idPrefix: 'bd',
        assigned: effectiveSkills,
        onPick: (name) => {
          if (scopeSel && scopeSel.value === 'group') {
            const g = ticketGroup();
            _saveGroupSkills(g, [...((g && g.skills) || []), name]);
          } else {
            _saveTicketSkills(id, [...ticketSkills(), name]);
          }
        },
      });
    }
    modal.querySelectorAll('.bd-skill-remove').forEach(btn => {
      _on(btn, 'click', () => {
        const name = btn.dataset.skill;
        _saveTicketSkills(id, ticketSkills().filter(s => s !== name));
      });
    });
    modal.querySelectorAll('.bd-gskill-remove').forEach(btn => {
      _on(btn, 'click', () => {
        const name = btn.dataset.skill;
        const g = ticketGroup();
        if (!g) return;
        if (!confirm(`Remove "${name}" from the defaults of group "${g.name}"?\nThis affects every ticket in the group.`)) return;
        _saveGroupSkills(g, (g.skills || []).filter(s => s !== name));
      });
    });
  }

  _on(modal.querySelector('#bd-delete'), 'click', async () => {
    if (!confirm('Delete this ticket? This cannot be undone.')) return;
    try {
      await _deleteTicket(id);
      _tickets = _tickets.filter(t => t.id !== id);
      // Already gone — the close routine must not try to delete it again.
      if (_pendingNewTicketId === id) { _pendingNewTicketId = null; _pendingNewTicketDefaults = null; }
      _closeDetail();
      if (document.getElementById(MODAL_ID)) _renderBoard();
    } catch (_) { _toast('Failed to delete'); }
  });

  const commentInput = modal.querySelector('#bd-comment-input');
  const submitComment = async () => {
    const body = commentInput.value.trim();
    if (!body) return;
    try {
      await _addComment(id, body);
      commentInput.value = '';
      await _fetchTickets();
      if (document.getElementById(MODAL_ID)) _renderBoard();
      _reloadDetail(id);
    } catch (_) { _toast('Failed to comment'); }
  };
  _on(modal.querySelector('#bd-comment-add'), 'click', submitComment);
  _on(commentInput, 'keydown', (e) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submitComment(); }
  });

  modal.querySelectorAll('.board-comment-del').forEach(btn => {
    _on(btn, 'click', async () => {
      try {
        await _deleteComment(id, btn.dataset.id);
        _reloadDetail(id);
      } catch (_) { _toast('Failed to delete comment'); }
    });
  });

  const attachmentInput = modal.querySelector('#bd-attachment-input');
  const attachmentAddBtn = modal.querySelector('#bd-attachment-add');
  if (attachmentAddBtn && attachmentInput) {
    _on(attachmentAddBtn, 'click', () => attachmentInput.click());
    _on(attachmentInput, 'change', async () => {
      const file = attachmentInput.files && attachmentInput.files[0];
      attachmentInput.value = '';
      if (!file) return;
      try {
        await _uploadAttachment(id, file);
        await _fetchTickets();
        if (document.getElementById(MODAL_ID)) _renderBoard();
        _reloadDetail(id);
      } catch (e) {
        _toast((e && e.message) ? e.message : 'Failed to upload attachment');
      }
    });
  }

  modal.querySelectorAll('.board-attachment-del').forEach(btn => {
    _on(btn, 'click', async () => {
      if (!confirm('Delete this attachment? This cannot be undone.')) return;
      try {
        await _deleteAttachment(id, btn.dataset.id);
        _reloadDetail(id);
      } catch (_) { _toast('Failed to delete attachment'); }
    });
  });

  // The pipeline stores the agents' FULL output as comments now (no more
  // 6-line snippets), so long comments render collapsed with a toggle.
  // Wired on every (re-)render; scrollHeight is measurable because the modal
  // is already in the DOM when _bindDetailEvents runs. The toggle is marked
  // `data-injected` so the incremental update — whose template knows nothing
  // about it — leaves it (and the user's expanded/collapsed choice) alone.
  modal.querySelectorAll('.board-comment-body').forEach((body) => {
    if (body.nextElementSibling
        && body.nextElementSibling.classList.contains('board-comment-toggle')) return;
    if (body.scrollHeight <= 300) return;
    body.classList.add('collapsible', 'collapsed');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'board-comment-toggle';
    btn.dataset.injected = '1';
    btn.textContent = 'Show more ▾';
    btn.addEventListener('click', () => {
      const collapsed = body.classList.toggle('collapsed');
      btn.textContent = collapsed ? 'Show more ▾' : 'Show less ▴';
    });
    body.after(btn);
  });

  const assignBtn = modal.querySelector('#bd-assign-ai');
  if (assignBtn) {
    _on(assignBtn, 'click', async () => {
      assignBtn.disabled = true;
      const status = modal.querySelector('#bd-ai-status');
      if (status) status.textContent = 'Starting…';
      try {
        await _assignAI(id);
        await _fetchTickets();
        if (document.getElementById(MODAL_ID)) _renderBoard();
        await _reloadDetail(id);
        _scheduleAiPoll(id);
        // Light the sidebar dot / bump the queue count right away instead of
        // waiting out the next activity poll.
        _activityTick();
      } catch (e) {
        assignBtn.disabled = false;
        if (status) status.textContent = 'Error: ' + (e && e.message ? e.message : 'unknown');
        _toast('AI assignment failed');
      }
    });
  }

  const stopBtn = modal.querySelector('#bd-stop-ai');
  if (stopBtn) {
    _on(stopBtn, 'click', async () => {
      stopBtn.disabled = true;
      stopBtn.textContent = 'Stopping…';
      try {
        await _stopAI(id);
        await _fetchTickets();
        if (document.getElementById(MODAL_ID)) _renderBoard();
        _reloadDetail(id);
        // The AI slot may have just been freed — re-check the sidebar dot.
        _activityTick();
      } catch (e) {
        stopBtn.disabled = false;
        stopBtn.textContent = '⏹ Stop';
        _toast('Failed to stop the AI: ' + (e && e.message ? e.message : 'unknown'));
      }
    });
  }

  // Linked tickets → jump to the linked ticket's detail view.
  modal.querySelectorAll('.board-link-row').forEach(row => {
    _on(row, 'click', () => { _openDetail(row.dataset.id); });
  });

  // Keep the detail view live while the pipeline runs — or while the ticket
  // waits in the AI queue, so its "In Queue: n/m" badge keeps moving.
  if (_isAiRunning(data) || data.queued) _scheduleAiPoll(id);
}

// Light polling so streamed comments and column changes appear live while the
// AI pipeline works. Stops automatically once the pipeline is no longer running.
// Matched to the pipeline's live-progress flush interval (LIVE_FLUSH_INTERVAL_S
// in src/ticket_pipeline.py) — polling slower than the writer just adds lag to
// a view whose whole point is being current.
const AI_POLL_MS = 2000;

function _scheduleAiPoll(id) {
  if (_aiPollTimer) { clearTimeout(_aiPollTimer); _aiPollTimer = null; }
  _aiPollTimer = setTimeout(async () => {
    _aiPollTimer = null;
    if (_detailId !== id) return;
    await _fetchTickets();
    const changed = await _reloadDetail(id);
    // Only repaint the board when something actually changed, so neither the
    // board nor the open ticket flickers on every tick.
    if (changed && document.getElementById(MODAL_ID)) _renderBoard();
    const t = _tickets.find(x => x.id === id);
    if (_detailId === id && t && (_isAiRunning(t) || t.queued)) _scheduleAiPoll(id);
  }, AI_POLL_MS);
}

// ---------------------------------------------------------------------------
// Board-wide live poll — keeps the columns current while the panel is open,
// no matter where a change comes from (drag&drop in another tab, the chat's
// manage_tickets tool, or the AI pipeline). Same lightweight pattern as the
// AI detail poll above: chained setTimeout + change-signature so an unchanged
// board is never repainted (no flicker, no lost hover).
// ---------------------------------------------------------------------------
const LIVE_POLL_MS = 5000;

// Compact signature of everything a board card displays.
function _boardSignature() {
  return JSON.stringify([
    _groupFilter,
    _groups.map(g => [g.name, g.color || '']),
    _tickets.map(t => {
      const ps = _pipelineState(t);
      // Only the round — not the whole live block. The card shows the step
      // counter, which changes every few seconds at most; keying the board on
      // the 2s live flush would repaint every column continuously.
      const round = ps && ps.live && typeof ps.live === 'object' ? (ps.live.round || 0) : 0;
      return [t.id, t.status, t.position || 0, t.title || '', t.priority || '',
              t.assignee || '', t.group || '', String(t.description || '').slice(0, 200),
              ps ? [ps.status || '', ps.stage || '', round] : null,
              // Verdict chip: a run finishing changes nothing else on the card.
              ps && ps.outcome ? [ps.outcome.result || '', ps.outcome.at || ''] : null,
              // Queue badge: repaint when the ticket advances in the AI queue,
              // otherwise "In Queue: 3/5" would freeze at its first value.
              [!!t.queued, t.queue_position || 0, t.queue_length || 0]];
    }),
    // Archive view state — so the live poll doesn't fight the open archive.
    _archiveOpen,
    _archived.length,
  ]);
}

function _scheduleLivePoll() {
  if (_livePollTimer) { clearTimeout(_livePollTimer); _livePollTimer = null; }
  if (!_open) return;
  _livePollTimer = setTimeout(_livePollTick, LIVE_POLL_MS);
}

async function _livePollTick() {
  if (_livePollTimer) { clearTimeout(_livePollTimer); _livePollTimer = null; }
  if (!_open || !document.getElementById(MODAL_ID)) return;
  // Fetch only when someone could actually see the result, and never repaint
  // mid-interaction: a drag or an open composer would be wiped by innerHTML.
  // (An open detail dialog is fine — it lives outside #board-columns, and its
  // own AI poll handles its content.)
  if (!document.hidden && _isVisible() && !_dragId && !_composerStatus) {
    await _fetchTickets();
    // While the archive view is open #board-columns is hidden — repainting it
    // would only fight the archive (and re-show the columns via _renderBoard).
    if (!_archiveOpen && _boardSignature() !== _boardSig) _renderBoard();
  }
  _scheduleLivePoll();
}

// Catch up immediately when the user returns to the tab instead of waiting
// out the remainder of the poll interval.
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && _open) _livePollTick();
});

// ---------------------------------------------------------------------------
// Sidebar "board is working" indicator
//
// Same feedback Deep Research gives while it runs: a small pulsing green dot on
// the right edge of the sidebar entry, with a short status text left of it.
// Deliberately reuses the research classes (.research-sb-running /
// .research-sb-status / .research-sb-dot) so it is literally the same dot —
// same size, colour, position and pulse — instead of a look-alike copy.
// Where research prints its round ("R1") the board prints how many tickets are
// waiting in the "Assign to AI" queue.
//
// Panel-independent (like research's _syncResearchRail): it polls the tiny
// /api/tickets/ai-activity endpoint, so the dot shows up while the board window
// is closed too.
// ---------------------------------------------------------------------------
const ACTIVITY_POLL_MS = 5000;
const ACTIVITY_MAX_ERRORS = 5;   // give up after this many consecutive failures
let _activityTimer = null;
let _activitySig = null;
let _activityErrors = 0;

async function _fetchAiActivity() {
  const res = await fetch(`${API_BASE}/api/tickets/ai-activity`, { credentials: 'same-origin' });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return await res.json();
}

function _renderAiActivity(info) {
  const btn = document.getElementById('tool-board-btn');
  if (!btn) return;
  const running = !!(info && info.running);
  const queued = Math.max(0, Number(info && info.queue_length) || 0);
  let wrap = btn.querySelector('.board-sb-running');
  // Nothing running → no dot at all (same rule research uses).
  if (!running) {
    if (wrap) wrap.remove();
    return;
  }
  if (!wrap) {
    wrap = document.createElement('span');
    // .research-sb-running gives the exact layout/dot of the deep-research
    // indicator; .board-sb-running is only our handle for finding it again.
    wrap.className = 'research-sb-running board-sb-running';
    wrap.innerHTML = '<span class="research-sb-status"></span><span class="research-sb-dot"></span>';
    btn.appendChild(wrap);
  }
  // Just the number of waiting tickets, in the spot research uses for "R1".
  // Empty while nothing waits — a bare "0" next to a pulsing dot reads as if
  // the indicator were broken.
  wrap.querySelector('.research-sb-status').textContent = queued > 0 ? String(queued) : '';
  wrap.title = queued > 0
    ? `Ticket board is working — ${queued} ticket${queued === 1 ? '' : 's'} waiting in the AI queue`
    : 'Ticket board is working — no tickets waiting in the AI queue';
}

async function _activityTick() {
  if (_activityTimer) { clearTimeout(_activityTimer); _activityTimer = null; }
  // No Board entry (hidden by a privilege gate, or a page without the sidebar)
  // → nothing to decorate, so don't poll at all.
  if (!document.getElementById('tool-board-btn')) return;
  if (!document.hidden) {
    try {
      const info = await _fetchAiActivity();
      _activityErrors = 0;
      const sig = JSON.stringify([!!info.running, Number(info.queue_length) || 0]);
      if (sig !== _activitySig) { _activitySig = sig; _renderAiActivity(info); }
    } catch (_) {
      // Offline / 401 / endpoint missing — keep the last state, and stop
      // hammering a server that clearly isn't answering.
      if (++_activityErrors >= ACTIVITY_MAX_ERRORS) return;
    }
  }
  _activityTimer = setTimeout(_activityTick, ACTIVITY_POLL_MS);
}

/** Re-check the indicator right away (e.g. straight after "Assign to AI"). */
export function refreshAiActivity() { _activityTick(); }

// Exposed for tests: the incremental update path the poll drives, and the
// pure emptiness check behind the placeholder cleanup.
export { _reloadDetail, isEmptyPlaceholderTicket };

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) _activityTick();
});

if (typeof window !== 'undefined' && typeof document !== 'undefined') {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { _activityTick(); });
  } else {
    _activityTick();
  }
}

// Capture in-progress editing + scroll so a re-render doesn't wipe them.
//
// The incremental update already leaves untouched nodes (and therefore focus,
// selection and scroll) alone. This is the belt-and-braces pass for the cases
// where a section genuinely has to be rebuilt: read the scroll offsets before
// the update, put them back after.
function _captureDetailState(modal) {
  const active = document.activeElement;
  const cInput = modal.querySelector('#bd-comment-input');
  const dInput = modal.querySelector('#bd-description');
  const sInput = modal.querySelector('#bd-skill-input');
  const body = modal.querySelector('.board-detail-body');
  const content = modal.querySelector('.modal-content');
  return {
    comment: cInput ? cInput.value : '',
    commentFocused: !!(cInput && active === cInput),
    // Attaching a skill re-renders the dialog while the picker still has
    // focus — hand it back so chips can be added one after another.
    skillQuery: sInput ? sInput.value : '',
    skillFocused: !!(sInput && active === sInput),
    desc: dInput ? dInput.value : null,
    descEditing: !!(dInput && dInput.style.display !== 'none'),
    descFocused: !!(dInput && active === dInput),
    scrollTop: body ? body.scrollTop : 0,
    // Same follow-bottom rule for the dialog itself: parked at the end (where
    // new comments land) it keeps up on its own; anywhere above that the
    // reader's exact offset is what gets restored.
    bodyAtBottom: _isAtBottom(body),
    // Live panes follow the stream, but only while the user is already at the
    // bottom — scrolling up to read something must not be undone 2s later.
    liveAtBottom: Object.fromEntries(
      [...modal.querySelectorAll('[data-live-scroll]')].map(el => [
        el.dataset.liveScroll,
        el.scrollHeight - el.scrollTop - el.clientHeight <= _FOLLOW_BOTTOM_PX,
      ])),
    // Dragged/resized window position lives as inline styles on the content
    // element, which innerHTML replaces — carry it across the re-render.
    win: content ? {
      position: content.style.position, left: content.style.left, top: content.style.top,
      transform: content.style.transform, margin: content.style.margin,
      width: content.style.width, height: content.style.height,
    } : null,
  };
}

// `opts.incremental` = the dialog was morphed, not rebuilt. Then focus, caret,
// unsaved input, edit mode and the window position are all still in the DOM
// untouched, and re-applying them would be actively harmful (a focus() call
// would yank the caret to the end of the text the user is editing). Only the
// scroll offsets are re-asserted, in case a section had to be rebuilt.
function _restoreDetailState(modal, st, opts) {
  if (!st) return;
  const incremental = !!(opts && opts.incremental);
  if (incremental) { _restoreDetailScroll(modal, st); return; }
  const content = modal.querySelector('.modal-content');
  if (content) {
    if (modal.classList.contains(FS_CLASS)) {
      // FS class survives on the persistent modal el; re-apply the fill styles.
      for (const [k, v] of Object.entries(_FILL)) content.style.setProperty(k, v, 'important');
    } else if (st.win && st.win.position === 'fixed') {
      for (const [k, v] of Object.entries(st.win)) { if (v) content.style[k] = v; }
    }
  }
  const cInput = modal.querySelector('#bd-comment-input');
  if (cInput && st.comment) cInput.value = st.comment;
  const dInput = modal.querySelector('#bd-description');
  const dView = modal.querySelector('#bd-desc-view');
  const dEditBtn = modal.querySelector('#bd-desc-edit');
  if (dInput && st.descEditing) {                 // keep the user's unsaved edit + edit mode
    if (st.desc != null) dInput.value = st.desc;
    dInput.style.display = '';
    if (dView) dView.style.display = 'none';
    if (dEditBtn) dEditBtn.textContent = '👁 Preview';
  }
  const sInput = modal.querySelector('#bd-skill-input');
  if (sInput && st.skillQuery) sInput.value = st.skillQuery;
  if (cInput && st.commentFocused) {
    cInput.focus();
    try { cInput.setSelectionRange(cInput.value.length, cInput.value.length); } catch (_) {}
  } else if (dInput && st.descFocused && st.descEditing) {
    dInput.focus();
  } else if (sInput && st.skillFocused) {
    sInput.focus();   // the focus handler reopens the dropdown, minus the new chip
  }
  _restoreDetailScroll(modal, st);
}

// Put the scrollbars back exactly where the user had them. One rule for every
// scroll container in the dialog — the body and each live output pane: at the
// end before the update -> follow the new content to the end; anywhere above
// that -> keep the exact offset, because that is someone reading.
//
// The body needs the same either/or as the panes. Restoring its captured
// scrollTop unconditionally also undid the follow that _keepScroll had just
// performed, so a reader parked at the newest comment watched the dialog
// quietly fall behind the conversation.
function _restoreDetailScroll(modal, st) {
  const body = modal.querySelector('.board-detail-body');
  if (body) body.scrollTop = st.bodyAtBottom ? body.scrollHeight : st.scrollTop;
  // A pane that is new (no prior entry) starts pinned to its newest output.
  modal.querySelectorAll('[data-live-scroll]').forEach(el => {
    const was = st.liveAtBottom ? st.liveAtBottom[el.dataset.liveScroll] : undefined;
    if (was === undefined || was) el.scrollTop = el.scrollHeight;
  });
}

// Returns true if it actually re-rendered (data changed since last render).
//
// The update is applied INCREMENTALLY: the dialog is never replaced, so the
// scroll container of the open ticket survives and the user keeps their place.
// Two gates protect the reader:
//   1. an unchanged signature returns early — no DOM write at all;
//   2. a changed signature is morphed in, touching only the nodes whose
//      rendered value actually differs, and the body's scrollTop is restored
//      around it for the rare case a section has to be rebuilt.
async function _reloadDetail(id) {
  if (_detailId !== id) return false;
  let data;
  try { data = await _fetchDetail(id); } catch (_) { return false; }
  if (_detailId !== id) return false;
  const modal = document.getElementById('board-detail-modal');
  if (!modal) return false;
  const sig = _detailSignature(data);
  if (sig === _detailSig) return false;   // nothing visible changed → don't flicker
  _detailSig = sig;
  const st = _captureDetailState(modal);
  const body = modal.querySelector('.board-detail-body');
  _keepScroll(body, () => {
    _morphInto(modal, _detailHtml(data));
  });
  _bindDetailEvents(modal, data);          // binds only what the morph created
  _restoreDetailState(modal, st, { incremental: true });
  return true;
}

// ---------------------------------------------------------------------------
// Deep links — open a specific ticket from anywhere (chat links, URL hash)
// ---------------------------------------------------------------------------

// Resolve a full id or unique prefix (with or without dashes) to a ticket.
function _resolveTicket(idOrPrefix) {
  const p = String(idOrPrefix || '').trim().toLowerCase();
  if (!p) return null;
  const bare = p.replace(/-/g, '');
  const matches = _tickets.filter(t => {
    const id = String(t.id || '').toLowerCase();
    return id.startsWith(p) || id.replace(/-/g, '').startsWith(bare);
  });
  if (matches.length === 1) return matches[0];
  return matches.find(t => String(t.id).toLowerCase() === p) || null;
}

// Open the board (if needed) and the given ticket's detail dialog. Accepts a
// full ticket id or any unique prefix (agents link tickets as #ticket-<8 chars>).
export async function openTicket(idOrPrefix) {
  openPanel();
  await _fetchTickets();
  if (document.getElementById(MODAL_ID)) _renderBoard();
  const t = _resolveTicket(idOrPrefix);
  if (!t) { _toast('Ticket not found: ' + idOrPrefix); return; }
  await _openDetail(t.id);
}

// Page-load / hashchange deep links: /#ticket-<id> and /#open=board&ticket=<id>
// (the module is imported eagerly by app.js, so this runs on startup). The
// hash is consumed so a reload doesn't reopen the ticket forever.
function _maybeOpenFromHash() {
  const h = window.location.hash || '';
  const m = h.match(/^#ticket-([\w-]+)$/) || h.match(/^#open=board&ticket=([^&]+)$/);
  if (!m) return;
  const id = decodeURIComponent(m[1]);
  try { history.replaceState(null, '', window.location.pathname + window.location.search); } catch (_) {}
  openTicket(id);
}
window.addEventListener('hashchange', _maybeOpenFromHash);
_maybeOpenFromHash();

// ---------------------------------------------------------------------------
// Exports
// ---------------------------------------------------------------------------

const boardModule = {
  openPanel, closePanel, togglePanel, isPanelOpen, refresh, openTicket, refreshAiActivity,
  openBoard: openPanel, closeBoard: closePanel, isBoardOpen: isPanelOpen,
};
export default boardModule;
export { openPanel as openBoard, closePanel as closeBoard, isPanelOpen as isBoardOpen };
if (typeof window !== 'undefined') { window.boardModule = boardModule; }
