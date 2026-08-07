// vscode.js — browser VS Code (code-server) tool module.
//
// Behaves like the other tool "apps" (Board, Tasks, Library …): a floating,
// draggable `.modal` window with the shared chrome (drag, dock, minimize,
// fullscreen). The content is a single iframe pointed at /vscode/, which
// app.py proxies same-origin to a code-server instance — see
// routes/vscode_routes.py. Same origin means the session cookie carries over,
// so there is no second login and nothing to expose on another port.
//
// The panel opens the active chat workspace when one is set (the folder the
// agent's file tools are confined to), otherwise the server's default folder —
// so "look at the code the agents just wrote" is one click.

import * as Modals from './modalManager.js';
import { makeWindowDraggable } from './windowDrag.js';
import { getWorkspace } from './workspace.js';

const API_BASE = window.location.origin;
const MODAL_ID = 'vscode-modal';
const FS_CLASS = 'vscode-fullscreen';
const IFRAME_ID = 'vscode-frame';

let _stylesInjected = false;
let _status = null;
let _folder = '';        // folder currently loaded in the iframe
let _starting = false;

const _CODE_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>';

function _esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// ---------------------------------------------------------------------------
// Styles (injected once; token-driven so themes apply automatically)
// ---------------------------------------------------------------------------

function _injectStyles() {
  if (_stylesInjected || document.getElementById('vscode-styles')) { _stylesInjected = true; return; }
  const css = `
  .vscode-modal-content {
    width: min(1280px, 95vw); max-width: min(1280px, 95vw);
    height: min(84vh, 900px); max-height: 90vh;
    padding: 10px; display: flex; flex-direction: column; overflow: hidden;
  }
  #${MODAL_ID}.${FS_CLASS} .modal-content { border-radius: 0; }
  @media (min-width: 769px) {
    #${MODAL_ID} {
      left: calc(var(--icon-rail-w, 48px) + var(--sidebar-w, 0px));
      width: calc(100% - (var(--icon-rail-w, 48px) + var(--sidebar-w, 0px)));
      box-sizing: border-box;
      transition: left 0.25s ease, width 0.25s ease;
    }
  }
  /* Header controls sit next to the minimize button modalManager injects.
     Defined here rather than reusing board.js's .board-head-tools, whose styles
     only exist once the board has been opened at least once. */
  .vscode-head-tools { display: flex; align-items: center; gap: 7px; }
  .vscode-toolbar { display: flex; align-items: center; gap: 8px; padding: 8px 2px 6px; flex-shrink: 0; flex-wrap: wrap; }
  .vscode-folder {
    font-size: 11px; opacity: 0.75; font-family: var(--mono-font, ui-monospace, monospace);
    max-width: 46ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .vscode-btn {
    background: color-mix(in srgb, var(--fg) 6%, transparent); color: var(--fg);
    border: 1px solid var(--border); border-radius: 7px; padding: 5px 10px;
    font-size: 12px; cursor: pointer;
  }
  .vscode-btn:hover { background: color-mix(in srgb, var(--fg) 12%, transparent); }
  .vscode-btn.primary { background: var(--accent, var(--red)); border-color: transparent; color: #fff; }
  .vscode-body { flex: 1; min-height: 0; position: relative; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
  #${IFRAME_ID} { width: 100%; height: 100%; border: 0; display: block; background: #1e1e1e; }
  /* While the window is being dragged or resized the iframe must stop
     swallowing mouse events, otherwise the pointer "falls into" VS Code the
     moment it crosses the frame and the gesture dies mid-move. Both classes are
     set by the shared chrome (windowDrag.js / windowResize.js). */
  #${MODAL_ID}.modal-dragging #${IFRAME_ID},
  body.window-resizing-active #${IFRAME_ID} { pointer-events: none; }
  .vscode-placeholder {
    position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 12px; text-align: center; padding: 24px;
  }
  .vscode-placeholder h5 { margin: 0; font-size: 14px; }
  .vscode-placeholder p { margin: 0; font-size: 12.5px; opacity: 0.75; max-width: 62ch; line-height: 1.5; }
  .vscode-placeholder code {
    display: block; font-family: var(--mono-font, ui-monospace, monospace); font-size: 12px;
    background: var(--code-bg, rgba(127,127,127,0.12)); color: var(--code-fg, inherit);
    padding: 9px 12px; border-radius: 7px; user-select: all; word-break: break-all;
  }
  .vscode-error { font-size: 12px; color: var(--accent-error, #e5534b); white-space: pre-wrap; text-align: left; max-width: 70ch; }
  `;
  const style = document.createElement('style');
  style.id = 'vscode-styles';
  style.textContent = css;
  document.head.appendChild(style);
  _stylesInjected = true;
}

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

async function _api(path, options = {}) {
  const res = await fetch(`${API_BASE}${path}`, { credentials: 'same-origin', ...options });
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.error || ('HTTP ' + res.status));
  return data;
}

async function _fetchStatus() {
  try {
    _status = await _api('/api/vscode/status');
  } catch (e) {
    _status = { mode: 'error', ready: false, error: e.message };
  }
  return _status;
}

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------

function _targetFolder() {
  // The chat workspace wins when set — that's the folder the agent tools are
  // pointed at, so it's the one you want to inspect. Fall back to whatever the
  // server considers default (ODYSSEUS_TICKET_WORKSPACE, else $HOME).
  return getWorkspace() || (_status && _status.default_folder) || '';
}

function _frameSrc(folder) {
  return folder ? `/vscode/?folder=${encodeURIComponent(folder)}` : '/vscode/';
}

function _renderBody() {
  const body = document.getElementById('vscode-body');
  if (!body) return;
  const st = _status || {};

  if (st.ready) {
    _folder = _targetFolder();
    body.innerHTML = `<iframe id="${IFRAME_ID}" src="${_esc(_frameSrc(_folder))}"
      title="VS Code" allow="clipboard-read; clipboard-write"></iframe>`;
    _syncToolbar();
    return;
  }

  let title, detail, action = '';
  if (st.mode === 'disabled') {
    title = 'VS Code is switched off';
    detail = 'Set ODYSSEUS_VSCODE_ENABLED=1 (and restart Odysseus) to enable the editor panel.';
  } else if (st.mode === 'unavailable') {
    title = 'code-server is not installed';
    detail = 'Odysseus embeds Coder\'s code-server — a full VS Code that runs on this machine. '
           + 'Install it once, then reopen this panel:';
    action = `<code>${_esc(st.install_hint || 'curl -fsSL https://code-server.dev/install.sh | sh')}</code>
              <button class="vscode-btn" id="vscode-recheck-btn">Check again</button>`;
  } else if (st.mode === 'external') {
    title = 'Waiting for the code-server container';
    detail = `Odysseus proxies ${_esc(st.upstream || '')}, but it is not answering. `
           + 'Start it with: docker compose up -d code-server';
    action = '<button class="vscode-btn" id="vscode-recheck-btn">Check again</button>';
  } else if (st.mode === 'error') {
    title = 'Could not reach Odysseus';
    detail = _esc(st.error || '');
    action = '<button class="vscode-btn" id="vscode-recheck-btn">Check again</button>';
  } else {
    title = _starting ? 'Starting VS Code…' : 'VS Code is not running';
    detail = _starting
      ? 'code-server is booting. The first start takes a few seconds.'
      : `code-server was found at ${_esc(st.binary || '')} and will run on loopback, proxied through this window.`;
    action = _starting
      ? ''
      : '<button class="vscode-btn primary" id="vscode-start-btn">Start VS Code</button>';
  }

  body.innerHTML = `
    <div class="vscode-placeholder">
      <h5>${_esc(title)}</h5>
      <p>${detail}</p>
      ${st.error && st.mode !== 'error' ? `<div class="vscode-error">${_esc(st.error)}</div>` : ''}
      ${action}
    </div>`;

  document.getElementById('vscode-start-btn')?.addEventListener('click', () => _start());
  document.getElementById('vscode-recheck-btn')?.addEventListener('click', async () => {
    await _fetchStatus();
    _renderBody();
  });
  _syncToolbar();
}

function _syncToolbar() {
  const st = _status || {};
  const folderEl = document.getElementById('vscode-folder-label');
  if (folderEl) {
    const folder = st.ready ? _folder : _targetFolder();
    folderEl.textContent = folder || '';
    folderEl.title = folder ? `Open folder: ${folder}` : '';
  }
  const running = !!st.ready;
  document.getElementById('vscode-reload-btn')?.toggleAttribute('disabled', !running);
  document.getElementById('vscode-newtab-btn')?.toggleAttribute('disabled', !running);
  const stopBtn = document.getElementById('vscode-stop-btn');
  if (stopBtn) stopBtn.style.display = (running && st.mode === 'managed') ? '' : 'none';
  const marketplace = document.getElementById('vscode-marketplace-note');
  if (marketplace) marketplace.style.display = running ? '' : 'none';
}

async function _start() {
  if (_starting) return;
  _starting = true;
  _renderBody();
  try {
    _status = await _api('/api/vscode/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder: _targetFolder() }),
    });
  } catch (e) {
    _status = { ..._status, ready: false, error: e.message };
  } finally {
    _starting = false;
  }
  _renderBody();
}

async function _stop() {
  try {
    _status = await _api('/api/vscode/stop', { method: 'POST' });
  } catch (e) {
    _status = { ..._status, error: e.message };
  }
  _renderBody();
}

/** Reload the editor, picking up a workspace change since it was opened. */
function _reload() {
  const frame = document.getElementById(IFRAME_ID);
  const want = _targetFolder();
  if (!frame) { _renderBody(); return; }
  _folder = want;
  // Assigning src (rather than calling location.reload on the frame) is what
  // lets a changed ?folder= take effect — code-server reads it at load.
  frame.src = _frameSrc(want);
  _syncToolbar();
}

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
    existing.classList.remove('hidden');
    existing.style.display = '';
    _bringToFront();
    return;
  }
  _injectStyles();
  document.getElementById('tool-vscode-btn')?.classList.add('active');
  document.getElementById('rail-vscode')?.classList.add('active');

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = MODAL_ID;
  modal.innerHTML = `
    <div class="modal-content vscode-modal-content">
      <div class="modal-header">
        <h4 style="margin:0;margin-right:auto;">${_CODE_SVG}VS Code</h4>
        <div class="vscode-head-tools">
          <button class="close-btn" id="vscode-close-btn" title="Close">✖</button>
        </div>
      </div>
      <div class="vscode-toolbar">
        <span class="vscode-folder" id="vscode-folder-label"></span>
        <button class="vscode-btn" id="vscode-reload-btn" title="Reload the editor with the current workspace folder">Reload</button>
        <button class="vscode-btn" id="vscode-newtab-btn" title="Open the editor in its own browser tab">New tab</button>
        <button class="vscode-btn" id="vscode-stop-btn" title="Stop the code-server process" style="display:none">Stop</button>
        <span class="vscode-folder" id="vscode-marketplace-note" style="margin-left:auto;display:none"
              title="code-server ships the Open VSX registry; Microsoft's marketplace is licensed for Microsoft products only.">Extensions: Open VSX</span>
      </div>
      <div class="vscode-body" id="vscode-body"></div>
    </div>`;
  document.body.appendChild(modal);

  const content = modal.querySelector('.modal-content');
  const header = modal.querySelector('.modal-header');

  makeWindowDraggable(modal, {
    content,
    header,
    fsClass: FS_CLASS,
    enableFullscreen: true,
    skipSelector: 'button, input, select, textarea, .close-btn, .vscode-btn',
    onEnterFullscreen: () => _enterFullscreen(content),
    onExitFullscreen: (cx, cy) => _exitFullscreen(content, cx, cy),
  });

  document.getElementById('vscode-close-btn').addEventListener('click', () => closePanel());
  document.getElementById('vscode-reload-btn').addEventListener('click', () => _reload());
  document.getElementById('vscode-newtab-btn').addEventListener('click', () => {
    window.open(_frameSrc(_targetFolder()), '_blank', 'noopener');
  });
  document.getElementById('vscode-stop-btn').addEventListener('click', () => _stop());
  header.addEventListener('dblclick', (e) => {
    if (e.target.closest('button, input, select, textarea')) return;
    _toggleFullscreen(content);
  });
  document.addEventListener('keydown', _onKeydown);

  _ensureRegistered();
  _bringToFront();

  const body = document.getElementById('vscode-body');
  if (body) body.innerHTML = '<div class="vscode-placeholder"><p>Checking VS Code…</p></div>';
  _fetchStatus().then(async () => {
    // A managed instance that isn't up yet is started on open — the panel is an
    // explicit "give me the editor", so a second click just to boot it is noise.
    if (!_status.ready && _status.mode === 'managed') { await _start(); return; }
    _renderBody();
  });
}

export function closePanel(direction) {
  if (direction === 'down') {
    try { Modals.minimize(MODAL_ID); return; } catch (_) {}
  }
  _forceClose();
}

function _forceClose() {
  document.removeEventListener('keydown', _onKeydown);
  document.getElementById('tool-vscode-btn')?.classList.remove('active');
  document.getElementById('rail-vscode')?.classList.remove('active');
  const m = document.getElementById(MODAL_ID);
  if (m) m.remove();
  try { if (Modals.unregister) Modals.unregister(MODAL_ID); } catch (_) {}
  // The code-server process deliberately keeps running: closing the window is
  // "hide the editor", not "throw away my unsaved buffers and extension host".
  // Stop is an explicit toolbar action.
}

export function togglePanel() {
  if (_isVisible()) closePanel();
  else openPanel();
}

export function isPanelOpen() { return _isVisible(); }

function _bringToFront() {
  try {
    if (Modals.bringToFront) { Modals.bringToFront(MODAL_ID); return; }
  } catch (_) {}
  const m = document.getElementById(MODAL_ID);
  if (m) m.style.zIndex = '251';
}

const _FILL = {
  position: 'fixed', left: '0', top: '0', right: '0', bottom: '0',
  width: '100vw', 'max-width': '100vw', height: '100vh', 'max-height': '100vh',
  'border-radius': '0', margin: '0', transform: 'none',
};

function _enterFullscreen(content) {
  const modal = document.getElementById(MODAL_ID);
  if (!content || (modal && modal.classList.contains(FS_CLASS))) return;
  if (modal) {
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
  const w = r0.width || Math.min(1280, window.innerWidth * 0.95);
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
  // Only fires for keys pressed OUTSIDE the iframe — VS Code keeps its own
  // (Escape closes its palettes, not this window), which is what you want.
  if (e.key !== 'Escape') return;
  const modal = document.getElementById(MODAL_ID);
  if (modal && modal.classList.contains(FS_CLASS)) {
    _exitFullscreen(modal.querySelector('.modal-content'), null, null);
    return;
  }
  closePanel();
}

function _ensureRegistered() {
  try {
    if (Modals.isRegistered && Modals.isRegistered(MODAL_ID)) return;
    if (Modals.register) {
      Modals.register(MODAL_ID, {
        railBtnId: 'rail-vscode',
        sidebarBtnId: 'tool-vscode-btn',
        restoreFn: () => { openPanel(); },
        closeFn: () => { _forceClose(); },
      });
    }
  } catch (_) {}
}

export default {
  openPanel, closePanel, togglePanel, isPanelOpen,
  openVSCode: openPanel, closeVSCode: closePanel, isVSCodeOpen: isPanelOpen,
};
