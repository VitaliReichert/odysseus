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

const API_BASE = window.location.origin;
const STATUSES = ['New', 'Ready', 'Working', 'Reviewable', 'Done'];
const MODAL_ID = 'board-modal';
const FS_CLASS = 'board-fullscreen';

let _open = false;
let _tickets = [];
let _loading = false;
let _dragId = null;
let _detailId = null;
let _composerStatus = null;
let _stylesInjected = false;
let _aiPollTimer = null;
let _detailSig = null;      // signature of the currently-rendered detail (skip no-op re-renders)
let _livePollTimer = null;  // board-wide live poll (runs while the panel is open)
let _boardSig = null;       // signature of the last-rendered board (skip no-op repaints)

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

async function _fetchDetail(id) {
  const res = await fetch(`${API_BASE}/api/tickets/${id}`, { credentials: 'same-origin' });
  if (!res.ok) throw new Error('Failed to load ticket');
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
  .board-column-head { display: flex; align-items: center; gap: 8px; padding: 9px 11px; border-bottom: 1px solid var(--border); }
  .board-column-name { font-size: 11px; font-weight: 600; letter-spacing: 0.03em; text-transform: uppercase; opacity: 0.85; }
  .board-column-count { font-size: 10px; padding: 1px 7px; border-radius: 12px; background: color-mix(in srgb, var(--fg) 10%, transparent); opacity: 0.8; }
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
  .board-card.board-ai-running { border-color: color-mix(in srgb, var(--accent, #8b5cf6) 55%, transparent);
                   box-shadow: 0 0 0 1px color-mix(in srgb, var(--accent, #8b5cf6) 30%, transparent) inset; }
  .board-ai-pill .board-ai-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--accent, #8b5cf6); animation: board-ai-pulse 1.1s ease-in-out infinite; }
  @keyframes board-ai-pulse { 0%,100% { opacity: 0.35; } 50% { opacity: 1; } }
  .board-ai-box { display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 8px;
                  border: 1px solid color-mix(in srgb, var(--accent, #8b5cf6) 28%, transparent);
                  background: color-mix(in srgb, var(--accent, #8b5cf6) 6%, transparent); }
  .board-ai-box .board-card-meta { opacity: 0.75; }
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
  .board-icon-btn { background: var(--bg); color: var(--fg); border: 1px solid var(--fg); width: 24px; height: 24px; border-radius: 4px;
                    cursor: pointer; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; }
  .board-icon-btn:hover { background: var(--fg); color: var(--bg); }
  .board-head-tools { display: flex; align-items: center; gap: 7px; }
  /* detail dialog */
  .board-detail-body { display: flex; flex-direction: column; gap: 12px; overflow-y: auto; max-height: 70vh; padding: 4px 2px; }
  .board-field { display: flex; flex-direction: column; gap: 4px; }
  .board-field label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; opacity: 0.6; }
  .board-input, .board-textarea, .board-select { width: 100%; box-sizing: border-box; font-family: inherit; font-size: 13px; padding: 7px 9px;
                 border-radius: 6px; border: 1px solid var(--border); background: var(--input-bg, var(--panel)); color: var(--fg); }
  .board-textarea { resize: vertical; min-height: 84px; }
  .board-row { display: flex; gap: 10px; } .board-row > * { flex: 1; }
  .board-section-title { font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; opacity: 0.6; margin-top: 4px; border-top: 1px solid var(--border); padding-top: 10px; }
  .board-comment { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; background: color-mix(in srgb, var(--fg) 2%, transparent); }
  .board-comment-head { display: flex; align-items: center; gap: 6px; font-size: 11px; opacity: 0.7; margin-bottom: 3px; }
  .board-comment-author { font-weight: 600; opacity: 0.9; }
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
      </div>
      <div class="board-columns" id="board-columns"></div>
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
  document.getElementById('board-new-btn').addEventListener('click', () => _openComposer('New'));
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
  _detailId = null;
  if (_livePollTimer) { clearTimeout(_livePollTimer); _livePollTimer = null; }
  document.removeEventListener('keydown', _onKeydown);
  document.getElementById('tool-board-btn')?.classList.remove('active');
  document.getElementById('rail-board')?.classList.remove('active');
  _closeDetail();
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

function _enterFullscreen(content) {
  const modal = document.getElementById(MODAL_ID);
  if (!content || (modal && modal.classList.contains(FS_CLASS))) return;
  if (modal) {
    // Leaving fullscreen from a docked state is undefined — drop any dock first.
    modal.classList.remove('modal-left-docked', 'modal-right-docked', 'email-snap-left');
    modal.classList.add(FS_CLASS);
  }
  for (const [k, v] of Object.entries(_FILL)) content.style.setProperty(k, v, 'important');
}

function _exitFullscreen(content, cx, cy) {
  const modal = document.getElementById(MODAL_ID);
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

function _toggleFullscreen(content) {
  const modal = document.getElementById(MODAL_ID);
  if (modal && modal.classList.contains(FS_CLASS)) _exitFullscreen(content, null, null);
  else _enterFullscreen(content);
}

function _onKeydown(e) {
  if (e.key !== 'Escape') return;
  if (_detailId) { _closeDetail(); return; }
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
  if (cols) cols.innerHTML = '<div class="board-empty" style="margin:auto">Loading…</div>';
}

function _renderBoard() {
  const cols = document.getElementById('board-columns');
  if (!cols) return;
  _boardSig = _boardSignature();
  const byStatus = {};
  STATUSES.forEach(s => { byStatus[s] = []; });
  for (const t of _tickets) {
    const s = STATUSES.includes(t.status) ? t.status : 'New';
    byStatus[s].push(t);
  }
  STATUSES.forEach(s => byStatus[s].sort((a, b) => (a.position || 0) - (b.position || 0)));

  let html = '';
  for (const status of STATUSES) {
    const list = byStatus[status];
    let cards = '';
    for (const t of list) cards += _cardHtml(t);
    if (!cards) cards = '<div class="board-empty">No tickets</div>';
    html += `
      <div class="board-column" data-status="${status}">
        <div class="board-column-head">
          <span class="board-column-name">${_esc(status)}</span>
          <span class="board-column-count">${list.length}</span>
        </div>
        <div class="board-column-body" data-status="${status}">${cards}</div>
        <div class="board-column-add" data-status="${status}">
          <button class="board-add-btn" data-status="${status}">+ Add a ticket</button>
        </div>
      </div>`;
  }
  cols.innerHTML = html;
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

// Compact signature of what the detail view shows. Used to skip no-op
// re-renders during the AI poll so the open ticket doesn't flicker.
function _detailSignature(t) {
  const ps = (t && t.pipeline_state && typeof t.pipeline_state === 'object') ? t.pipeline_state : null;
  const comments = (t && t.comments) || [];
  const last = comments.length ? comments[comments.length - 1] : null;
  return JSON.stringify({
    st: t.status, pr: t.priority || '', as: t.assignee || '',
    ti: t.title || '', de: t.description || '',
    n: comments.length, lc: last ? (last.id || last.created_at || '') : '',
    ps: ps ? [ps.status || '', ps.stage || ''] : null,
    lk: [t.parent ? t.parent.id : '',
         (t.children || []).map(c => c.id + (c.status || '')).join(',')],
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

function _cardHtml(t) {
  const prio = t.priority ? `<span class="board-chip prio-${_esc(t.priority)}">${_esc(t.priority)}</span>` : '';
  const assignee = t.assignee ? `<span class="board-card-meta">@${_esc(t.assignee)}</span>` : '';
  const comments = (t.comment_count && t.comment_count > 0)
    ? `<span class="board-card-meta" title="comments">💬 ${t.comment_count}</span>` : '';
  const desc = t.description ? `<div class="board-card-desc">${_esc(_plainPreview(t.description))}</div>` : '';
  const src = t.source === 'agent' ? '<span class="board-card-src" title="created by AI">✦ AI</span>' : '';
  const ps = _pipelineState(t);
  const running = _isAiRunning(t);
  const aiPill = running
    ? `<span class="board-ai-pill" title="AI pipeline running"><span class="board-ai-dot"></span>✦ ${_esc(ps.stage || 'AI')}</span>`
    : '';
  return `
    <div class="board-card${running ? ' board-ai-running' : ''}" draggable="true" data-id="${_esc(t.id)}">
      <div class="board-card-title">${_esc(t.title || 'Untitled')}</div>
      ${desc}
      <div class="board-card-foot">${prio}${assignee}${comments}${aiPill}${src}</div>
    </div>`;
}

function _bindBoardEvents() {
  const cols = document.getElementById('board-columns');
  if (!cols) return;

  cols.querySelectorAll('.board-card').forEach(card => {
    card.addEventListener('click', () => { _openDetail(card.dataset.id); });
    card.addEventListener('dragstart', (e) => {
      _dragId = card.dataset.id;
      e.dataTransfer.effectAllowed = 'move';
      try { e.dataTransfer.setData('text/plain', card.dataset.id); } catch (_) {}
      card.classList.add('dragging');
    });
    card.addEventListener('dragend', () => { card.classList.remove('dragging'); _dragId = null; _clearDropTargets(); });
  });

  cols.querySelectorAll('.board-column').forEach(col => {
    const body = col.querySelector('.board-column-body');
    col.addEventListener('dragover', (e) => {
      if (!_dragId) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      col.classList.add('drop-target');
    });
    col.addEventListener('dragleave', (e) => {
      if (!col.contains(e.relatedTarget)) col.classList.remove('drop-target');
    });
    col.addEventListener('drop', (e) => {
      e.preventDefault();
      col.classList.remove('drop-target');
      if (!_dragId) return;
      const status = col.dataset.status;
      const index = _dropIndex(body, e.clientY);
      _handleDrop(_dragId, status, index);
    });
  });

  cols.querySelectorAll('.board-add-btn').forEach(btn => {
    btn.addEventListener('click', () => _openComposer(btn.dataset.status));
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
    if (wrap) wrap.innerHTML = `<button class="board-add-btn" data-status="${status}">+ Add a ticket</button>`;
    const btn = wrap?.querySelector('.board-add-btn');
    if (btn) btn.addEventListener('click', () => _openComposer(btn.dataset.status));
  }
}

async function _submitNewTicket(status, title) {
  _composerStatus = null;
  const temp = { id: 'tmp_' + _uid(), title, status, position: 9999, source: 'user', comment_count: 0 };
  _tickets.push(temp);
  _renderBoard();
  try {
    const created = await _createTicket({ title, status });
    Object.assign(temp, created);
    _renderBoard();
  } catch (e) {
    _tickets = _tickets.filter(t => t.id !== temp.id);
    _renderBoard();
    _toast('Failed to create ticket');
  }
}

// ---------------------------------------------------------------------------
// Detail dialog (edit + comments + history)
// ---------------------------------------------------------------------------

async function _openDetail(id) {
  _detailId = id;
  let data;
  try {
    data = await _fetchDetail(id);
  } catch (e) {
    _toast('Failed to load ticket');
    _detailId = null;
    return;
  }
  if (_detailId !== id) return;
  _closeDetail();
  _detailId = id;

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = 'board-detail-modal';
  modal.innerHTML = _detailHtml(data);
  document.body.appendChild(modal);
  _detailSig = _detailSignature(data);

  modal.addEventListener('click', (e) => { if (e.target === modal) _closeDetail(); });
  _bindDetailEvents(modal, data);
}

function _closeDetail() {
  const m = document.getElementById('board-detail-modal');
  if (m) m.remove();
  _detailId = null;
  _detailSig = null;
  if (_aiPollTimer) { clearTimeout(_aiPollTimer); _aiPollTimer = null; }
}

function _aiSectionHtml(t) {
  const ps = _pipelineState(t);
  const running = _isAiRunning(t);
  if (running) {
    const stage = ps.stage ? _esc(ps.stage) : 'AI';
    return `
      <div class="board-ai-box" id="bd-ai-box">
        <span class="board-ai-pill"><span class="board-ai-dot"></span>✦ AI working…</span>
        <span class="board-card-meta" id="bd-ai-status">Stage: ${stage}</span>
        <span style="flex:1"></span>
        <button class="board-btn" id="bd-stop-ai" title="Stop the AI pipeline for this ticket">⏹ Stop</button>
      </div>`;
  }
  // Show the assign button for any New ticket that is not currently running —
  // including one whose earlier run was stopped or errored (re-assign).
  if (t.status === 'New') {
    return `
      <div class="board-ai-box" id="bd-ai-box">
        <button class="board-btn" id="bd-assign-ai" title="Assign the AI pipeline to this ticket">✦ Assign to AI</button>
        <span class="board-card-meta" id="bd-ai-status">${ps && ps.status === 'stopped' ? '⏹ previous run stopped' : ''}</span>
      </div>`;
  }
  // Enrolled but not currently running → surface the parked/errored/finished state.
  if (ps && ps.status && ps.status !== 'done') {
    const label = ps.status === 'error' ? '⚠️ AI stopped'
      : ps.status === 'stopped' ? '⏹ AI stopped by user'
      : `✦ AI: ${_esc(ps.status)}`;
    const detail = ps.stage ? ` (${_esc(ps.stage)})` : '';
    return `
      <div class="board-ai-box" id="bd-ai-box">
        <span class="board-card-meta" id="bd-ai-status">${label}${detail}</span>
      </div>`;
  }
  return '';
}

function _detailHtml(t) {
  const prioOpts = ['', 'low', 'medium', 'high'].map(p =>
    `<option value="${p}"${(t.priority || '') === p ? ' selected' : ''}>${p ? p : '—'}</option>`).join('');
  const statusOpts = STATUSES.map(s =>
    `<option value="${s}"${t.status === s ? ' selected' : ''}>${s}</option>`).join('');
  const comments = (t.comments || []).map(_commentHtml).join('') || '<div class="board-empty" style="text-align:left">No comments yet</div>';
  const history = (t.history || []).map(_historyHtml).join('') || '<div class="board-empty" style="text-align:left">No history</div>';
  return `
    <div class="modal-content" style="width:min(620px,94vw);max-height:88vh;display:flex;flex-direction:column;">
      <div class="modal-header">
        <h4>Ticket</h4>
        <span style="flex:1"></span>
        <button class="close-btn" id="board-detail-close">✖</button>
      </div>
      <div class="board-detail-body">
        <div class="board-field">
          <label>Title</label>
          <input class="board-input" id="bd-title" value="${_esc(t.title || '')}">
        </div>
        <div class="board-row">
          <div class="board-field"><label>Column</label>
            <select class="board-select" id="bd-status">${statusOpts}</select></div>
          <div class="board-field"><label>Priority</label>
            <select class="board-select" id="bd-priority">${prioOpts}</select></div>
          <div class="board-field"><label>Assignee</label>
            <input class="board-input" id="bd-assignee" value="${_esc(t.assignee || '')}" placeholder="—"></div>
        </div>
        <div class="board-field">
          <label>Description
            <button class="board-md-edit" id="bd-desc-edit" title="Edit description">✏️ Edit</button>
          </label>
          <div class="board-md" id="bd-desc-view">${t.description ? _md(t.description) : '<span style="opacity:.4">No description</span>'}</div>
          <textarea class="board-textarea" id="bd-description" placeholder="Add a description…" style="display:none">${_esc(t.description || '')}</textarea>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          <button class="board-btn primary" id="bd-save">Save changes</button>
          <button class="board-btn" id="bd-delete" style="color:var(--red);border-color:color-mix(in srgb,var(--red) 30%,transparent);">Delete ticket</button>
          <span style="flex:1"></span>
          <span class="board-card-meta">created ${_esc(_timeAgo(t.created_at))}</span>
        </div>

        ${_aiSectionHtml(t)}
        ${_linkedHtml(t)}

        <div class="board-section-title">Comments</div>
        <div id="bd-comments">${comments}</div>
        <div class="board-field">
          <textarea class="board-textarea" id="bd-comment-input" placeholder="Write a comment…" style="min-height:56px"></textarea>
          <div><button class="board-btn primary" id="bd-comment-add" style="margin-top:6px;">Comment</button></div>
        </div>

        <div class="board-section-title">History</div>
        <div class="board-history" id="bd-history">${history}</div>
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
  return `<div class="board-section-title">Linked tickets</div><div class="board-links" id="bd-links">${rows}</div>`;
}

function _linkRowHtml(l, kind) {
  return `
    <div class="board-link-row" data-id="${_esc(l.id)}" title="Open ticket">
      <span class="board-link-kind">${_esc(kind)}</span>
      <span class="board-link-title">${_esc(l.title || 'Untitled')}</span>
      <span class="board-chip">${_esc(l.status || '')}</span>
    </div>`;
}

function _commentHtml(c) {
  return `
    <div class="board-comment" data-id="${_esc(c.id)}">
      <div class="board-comment-head">
        <span class="board-comment-author">${_esc(c.author || 'unknown')}</span>
        <span>· ${_esc(_timeAgo(c.created_at))}</span>
        <button class="board-comment-del" data-id="${_esc(c.id)}" title="Delete">🗑</button>
      </div>
      <div class="board-comment-body board-md">${_md(c.body)}</div>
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
    default: label = _esc(e.event_type);
  }
  const who = e.actor ? _esc(e.actor) : 'someone';
  return `<div class="board-hist-row"><span class="board-hist-dot">●</span><span><b>${who}</b> ${label}</span><span class="board-hist-time">${_esc(_timeAgo(e.created_at))}</span></div>`;
}

function _bindDetailEvents(modal, data) {
  const id = data.id;
  modal.querySelector('#board-detail-close').addEventListener('click', () => _closeDetail());

  const descEditBtn = modal.querySelector('#bd-desc-edit');
  if (descEditBtn) {
    descEditBtn.addEventListener('click', () => {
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

  modal.querySelector('#bd-status').addEventListener('change', async (e) => {
    try {
      await _moveTicket(id, e.target.value, null);
      await _fetchTickets();
      if (document.getElementById(MODAL_ID)) _renderBoard();
      _reloadDetail(id);
    } catch (_) { _toast('Failed to change column'); }
  });

  modal.querySelector('#bd-save').addEventListener('click', async () => {
    const patch = {
      title: modal.querySelector('#bd-title').value.trim() || 'Untitled',
      description: modal.querySelector('#bd-description').value,
      priority: modal.querySelector('#bd-priority').value || null,
      assignee: modal.querySelector('#bd-assignee').value.trim() || null,
    };
    try {
      await _updateTicket(id, patch);
      await _fetchTickets();
      if (document.getElementById(MODAL_ID)) _renderBoard();
      _reloadDetail(id);
    } catch (_) { _toast('Failed to save'); }
  });

  modal.querySelector('#bd-delete').addEventListener('click', async () => {
    if (!confirm('Delete this ticket? This cannot be undone.')) return;
    try {
      await _deleteTicket(id);
      _tickets = _tickets.filter(t => t.id !== id);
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
  modal.querySelector('#bd-comment-add').addEventListener('click', submitComment);
  commentInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submitComment(); }
  });

  modal.querySelectorAll('.board-comment-del').forEach(btn => {
    btn.addEventListener('click', async () => {
      try {
        await _deleteComment(id, btn.dataset.id);
        _reloadDetail(id);
      } catch (_) { _toast('Failed to delete comment'); }
    });
  });

  const assignBtn = modal.querySelector('#bd-assign-ai');
  if (assignBtn) {
    assignBtn.addEventListener('click', async () => {
      assignBtn.disabled = true;
      const status = modal.querySelector('#bd-ai-status');
      if (status) status.textContent = 'Starting…';
      try {
        await _assignAI(id);
        await _fetchTickets();
        if (document.getElementById(MODAL_ID)) _renderBoard();
        await _reloadDetail(id);
        _scheduleAiPoll(id);
      } catch (e) {
        assignBtn.disabled = false;
        if (status) status.textContent = 'Error: ' + (e && e.message ? e.message : 'unknown');
        _toast('AI assignment failed');
      }
    });
  }

  const stopBtn = modal.querySelector('#bd-stop-ai');
  if (stopBtn) {
    stopBtn.addEventListener('click', async () => {
      stopBtn.disabled = true;
      stopBtn.textContent = 'Stopping…';
      try {
        await _stopAI(id);
        await _fetchTickets();
        if (document.getElementById(MODAL_ID)) _renderBoard();
        _reloadDetail(id);
      } catch (e) {
        stopBtn.disabled = false;
        stopBtn.textContent = '⏹ Stop';
        _toast('Failed to stop the AI: ' + (e && e.message ? e.message : 'unknown'));
      }
    });
  }

  // Linked tickets → jump to the linked ticket's detail view.
  modal.querySelectorAll('.board-link-row').forEach(row => {
    row.addEventListener('click', () => { _openDetail(row.dataset.id); });
  });

  // Keep the detail view live while the pipeline runs.
  if (_isAiRunning(data)) _scheduleAiPoll(id);
}

// Light polling so streamed comments and column changes appear live while the
// AI pipeline works. Stops automatically once the pipeline is no longer running.
function _scheduleAiPoll(id) {
  if (_aiPollTimer) { clearTimeout(_aiPollTimer); _aiPollTimer = null; }
  _aiPollTimer = setTimeout(async () => {
    _aiPollTimer = null;
    if (_detailId !== id) return;
    await _fetchTickets();
    const changed = await _reloadDetail(id);
    // Only repaint the board when something actually changed, so neither the
    // board nor the open ticket flickers every 4s.
    if (changed && document.getElementById(MODAL_ID)) _renderBoard();
    const t = _tickets.find(x => x.id === id);
    if (_detailId === id && t && _isAiRunning(t)) _scheduleAiPoll(id);
  }, 4000);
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
  return JSON.stringify(_tickets.map(t => {
    const ps = _pipelineState(t);
    return [t.id, t.status, t.position || 0, t.title || '', t.priority || '',
            t.assignee || '', String(t.description || '').slice(0, 200),
            ps ? [ps.status || '', ps.stage || ''] : null];
  }));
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
    if (_boardSignature() !== _boardSig) _renderBoard();
  }
  _scheduleLivePoll();
}

// Catch up immediately when the user returns to the tab instead of waiting
// out the remainder of the poll interval.
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && _open) _livePollTick();
});

// Capture in-progress editing + scroll so a re-render doesn't wipe them.
function _captureDetailState(modal) {
  const active = document.activeElement;
  const cInput = modal.querySelector('#bd-comment-input');
  const dInput = modal.querySelector('#bd-description');
  const body = modal.querySelector('.board-detail-body');
  return {
    comment: cInput ? cInput.value : '',
    commentFocused: !!(cInput && active === cInput),
    desc: dInput ? dInput.value : null,
    descEditing: !!(dInput && dInput.style.display !== 'none'),
    descFocused: !!(dInput && active === dInput),
    scrollTop: body ? body.scrollTop : 0,
  };
}

function _restoreDetailState(modal, st) {
  if (!st) return;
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
  if (cInput && st.commentFocused) {
    cInput.focus();
    try { cInput.setSelectionRange(cInput.value.length, cInput.value.length); } catch (_) {}
  } else if (dInput && st.descFocused && st.descEditing) {
    dInput.focus();
  }
  const body = modal.querySelector('.board-detail-body');
  if (body) body.scrollTop = st.scrollTop;
}

// Returns true if it actually re-rendered (data changed since last render).
async function _reloadDetail(id) {
  if (_detailId !== id) return false;
  let data;
  try { data = await _fetchDetail(id); } catch (_) { return false; }
  if (_detailId !== id) return false;
  const modal = document.getElementById('board-detail-modal');
  if (!modal) return false;
  const sig = _detailSignature(data);
  if (sig === _detailSig) return false;   // nothing visible changed → don't flicker
  const st = _captureDetailState(modal);
  _detailSig = sig;
  modal.innerHTML = _detailHtml(data);
  _bindDetailEvents(modal, data);          // backdrop-click listener stays on the persistent modal el
  _restoreDetailState(modal, st);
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
  openPanel, closePanel, togglePanel, isPanelOpen, refresh, openTicket,
  openBoard: openPanel, closeBoard: closePanel, isBoardOpen: isPanelOpen,
};
export default boardModule;
export { openPanel as openBoard, closePanel as closeBoard, isPanelOpen as isBoardOpen };
if (typeof window !== 'undefined') { window.boardModule = boardModule; }
