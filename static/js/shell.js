// shell.js — in-browser root shell tool ("Shell" in the left icon rail).
//
// Behaves like the other tool "apps" (Board, Tasks, VS Code …): a floating,
// draggable `.modal` window with the shared chrome (drag, dock, minimize,
// fullscreen). Unlike VS Code (a full IDE proxied through an iframe), this
// panel is a lightweight terminal-style command runner built directly on the
// existing admin-only shell API — no new backend surface, no extra process to
// manage, no extra port:
//
//   POST /api/shell/stream  (routes/shell_routes.py) — runs one command with a
//   real PTY (use_pty: true) and streams stdout/stderr back as they are
//   produced, so interactive/progress-bar output renders correctly.
//
// The command runs *inside this container* as the "odysseus" user (uid 1000)
// — the same user that owns every file the app itself can touch. There is no
// extra sandboxing on top of the existing admin gate: any admin who can open
// this panel can run anything that user can run (write files anywhere it owns,
// curl the network, pip/npm install, …). That is the point of the tool; see
// the security note in routes/shell_routes.py for the same reasoning already
// applied to /api/shell/exec and /api/shell/stream.
//
// ROOT VIA SUDO: the container image installs the `sudo` package (Dockerfile)
// and docker/entrypoint.sh writes /etc/sudoers.d/odysseus granting the
// PUID user `NOPASSWD: ALL`, so this panel *is* root-capable — `sudo apt-get
// update && sudo apt-get install -y <pkg>` really installs system packages.
// The entrypoint still drops to PUID/PGID before starting the app, so files
// created here stay owned by the host user and bind-mounted host trees remain
// editable; root is opt-in per command via `sudo` instead of the whole app
// running as root. Commands are spawned under bash (not /bin/sh, which is
// dash on this Debian image) by `_create_shell` in routes/shell_routes.py, so
// bash-only syntax ([[ ]], arrays, `source`, ${BASH_VERSION}) works.
//
// Admin-gated exactly like VS Code: the rail/sidebar entries ship hidden
// (`shell-admin-entry`) and app.js reveals them only after
// GET /api/auth/status confirms `is_admin`. Every /api/shell/* route also
// 403s server-side for non-admins, so hiding the button is a convenience, not
// the security boundary.

import * as Modals from './modalManager.js';
import { makeWindowDraggable } from './windowDrag.js';
import { getWorkspace } from './workspace.js';

const API_BASE = window.location.origin;
const MODAL_ID = 'shell-modal';
const FS_CLASS = 'shell-fullscreen';
const HISTORY_MAX = 200;

const _SHELL_SVG = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-3px;margin-right:6px"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>`;

let _stylesInjected = false;
let _running = false;
let _history = [];   // command history (strings), most recent last
let _historyPos = -1; // cursor into _history while browsing with Up/Down
let _abortController = null;

// ---------------------------------------------------------------------------
// Styles
// ---------------------------------------------------------------------------

function _injectStyles() {
  if (_stylesInjected) return;
  const css = `
  .shell-modal-content { display: flex; flex-direction: column; width: min(920px, 92vw); height: min(600px, 82vh); }
  .shell-head-tools { display: flex; align-items: center; gap: 7px; }
  .shell-toolbar { display: flex; align-items: center; gap: 8px; padding: 8px 2px 6px; flex-shrink: 0; flex-wrap: wrap; }
  .shell-cwd {
    font-size: 11px; opacity: 0.75; font-family: var(--mono-font, ui-monospace, monospace);
    max-width: 52ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .shell-btn {
    background: color-mix(in srgb, var(--fg) 6%, transparent); color: var(--fg);
    border: 1px solid var(--border); border-radius: 7px; padding: 5px 10px;
    font-size: 12px; cursor: pointer;
  }
  .shell-btn:hover { background: color-mix(in srgb, var(--fg) 12%, transparent); }
  .shell-btn:disabled { opacity: 0.45; cursor: default; }
  .shell-warning {
    font-size: 11px; opacity: 0.8; color: var(--accent-error, #e5534b); margin-left: auto;
  }
  .shell-body {
    flex: 1; min-height: 0; display: flex; flex-direction: column;
    border: 1px solid var(--border); border-radius: 8px; overflow: hidden;
    background: #0d0f12; color: #d9dee3;
  }
  .shell-output {
    flex: 1; min-height: 0; overflow-y: auto; padding: 10px 12px;
    font-family: var(--mono-font, ui-monospace, monospace); font-size: 12.5px;
    line-height: 1.5; white-space: pre-wrap; word-break: break-word;
  }
  .shell-line { white-space: pre-wrap; }
  .shell-line-cmd { color: #7fd88f; }
  .shell-line-cmd::before { content: "$ "; opacity: 0.7; }
  .shell-line-stderr { color: #ff8383; }
  .shell-line-meta { color: #8a97a6; font-style: italic; }
  .shell-inputrow {
    display: flex; align-items: center; gap: 8px; padding: 8px 10px;
    border-top: 1px solid rgba(127,127,127,0.25); flex-shrink: 0;
    background: color-mix(in srgb, #0d0f12 92%, var(--fg) 8%);
  }
  .shell-prompt { font-family: var(--mono-font, ui-monospace, monospace); font-size: 12.5px; color: #7fd88f; flex-shrink: 0; }
  .shell-input {
    flex: 1; background: transparent; border: 0; outline: none; color: #d9dee3;
    font-family: var(--mono-font, ui-monospace, monospace); font-size: 12.5px;
  }
  .shell-run-btn {
    background: var(--accent, var(--red)); border: 0; color: #fff; border-radius: 6px;
    padding: 5px 12px; font-size: 12px; cursor: pointer; flex-shrink: 0;
  }
  .shell-run-btn:disabled { opacity: 0.5; cursor: default; }
  #${MODAL_ID}.modal-dragging .shell-output,
  body.window-resizing-active .shell-output { pointer-events: none; }
  `;
  const style = document.createElement('style');
  style.id = 'shell-styles';
  style.textContent = css;
  document.head.appendChild(style);
  _stylesInjected = true;
}

// ---------------------------------------------------------------------------
// Output rendering helpers
// ---------------------------------------------------------------------------

function _appendLine(text, cls) {
  const out = document.getElementById('shell-output');
  if (!out) return;
  const div = document.createElement('div');
  div.className = 'shell-line' + (cls ? ' ' + cls : '');
  div.textContent = text;
  out.appendChild(div);
  out.scrollTop = out.scrollHeight;
}

function _setRunning(running) {
  _running = running;
  const runBtn = document.getElementById('shell-run-btn');
  const input = document.getElementById('shell-input-field');
  const killBtn = document.getElementById('shell-kill-btn');
  if (runBtn) runBtn.textContent = running ? 'Running…' : 'Run';
  if (runBtn) runBtn.disabled = running;
  if (input) input.disabled = running;
  if (killBtn) killBtn.style.display = running ? '' : 'none';
}

// ---------------------------------------------------------------------------
// Command execution — streams /api/shell/stream via fetch + ReadableStream
// (EventSource does not support POST bodies, so SSE is parsed by hand here).
// ---------------------------------------------------------------------------

async function _runCommand(cmd) {
  if (!cmd || _running) return;
  _appendLine(cmd, 'shell-line-cmd');
  _history.push(cmd);
  if (_history.length > HISTORY_MAX) _history.shift();
  _historyPos = _history.length;

  _setRunning(true);
  _abortController = new AbortController();

  try {
    const res = await fetch(`${API_BASE}/api/shell/stream`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      signal: _abortController.signal,
      body: JSON.stringify({ command: cmd, use_pty: true, timeout: 1800 }),
    });

    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const data = await res.json();
        detail = data.detail || data.error || detail;
      } catch (_) { /* not JSON */ }
      _appendLine(detail, 'shell-line-stderr');
      return;
    }
    if (!res.body) {
      _appendLine('Streaming is not supported by this browser.', 'shell-line-stderr');
      return;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) !== -1) {
        const chunk = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const line = chunk.split('\n').find((l) => l.startsWith('data: '));
        if (!line) continue;
        let evt;
        try { evt = JSON.parse(line.slice(6)); } catch (_) { continue; }
        if (evt.exit_code !== undefined) {
          if (evt.exit_code !== 0) {
            _appendLine(`[exit ${evt.exit_code}]`, 'shell-line-meta');
          }
        } else if (evt.data !== undefined) {
          _appendLine(evt.data, evt.stream === 'stderr' ? 'shell-line-stderr' : '');
        }
      }
    }
  } catch (e) {
    if (e && e.name === 'AbortError') {
      _appendLine('[cancelled]', 'shell-line-meta');
    } else {
      _appendLine(String(e && e.message ? e.message : e), 'shell-line-stderr');
    }
  } finally {
    _abortController = null;
    _setRunning(false);
    const input = document.getElementById('shell-input-field');
    if (input) input.focus();
  }
}

function _cancelRunning() {
  if (_abortController) _abortController.abort();
}

// ---------------------------------------------------------------------------
// Open / close / fullscreen (shared window chrome — same pattern as vscode.js)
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
    document.getElementById('shell-input-field')?.focus();
    return;
  }
  _injectStyles();
  document.getElementById('tool-shell-btn')?.classList.add('active');
  document.getElementById('rail-shell')?.classList.add('active');

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = MODAL_ID;
  modal.innerHTML = `
    <div class="modal-content shell-modal-content">
      <div class="modal-header">
        <h4 style="margin:0;margin-right:auto;">${_SHELL_SVG}Shell</h4>
        <div class="shell-head-tools">
          <button class="close-btn" id="shell-close-btn" title="Close">✖</button>
        </div>
      </div>
      <div class="shell-toolbar">
        <span class="shell-cwd" id="shell-cwd-label" title="Working directory"></span>
        <button class="shell-btn" id="shell-clear-btn" title="Clear the output panel">Clear</button>
        <button class="shell-btn" id="shell-kill-btn" title="Cancel the running command" style="display:none">Cancel</button>
        <span class="shell-warning" title="Runs as the Odysseus user (uid 1000) inside this container, with passwordless sudo — full read/write/network access and root via sudo, with no extra sandbox. Install system packages with &quot;sudo apt-get update &amp;&amp; sudo apt-get install -y &lt;pkg&gt;&quot;. System packages are lost when the container is recreated; they are not baked into the image.">⚠ Unsandboxed — runs as odysseus (uid 1000) with passwordless sudo</span>
      </div>
      <div class="shell-body">
        <div class="shell-output" id="shell-output"></div>
        <div class="shell-inputrow">
          <span class="shell-prompt">$</span>
          <input class="shell-input" id="shell-input-field" type="text" autocomplete="off"
                 spellcheck="false" placeholder="Type a command and press Enter…" />
          <button class="shell-run-btn" id="shell-run-btn">Run</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(modal);

  const content = modal.querySelector('.modal-content');
  const header = modal.querySelector('.modal-header');

  makeWindowDraggable(modal, {
    content,
    header,
    fsClass: FS_CLASS,
    enableFullscreen: true,
    skipSelector: 'button, input, select, textarea, .close-btn, .shell-btn',
    onEnterFullscreen: () => _enterFullscreen(content),
    onExitFullscreen: (cx, cy) => _exitFullscreen(content, cx, cy),
  });

  document.getElementById('shell-close-btn').addEventListener('click', () => closePanel());
  document.getElementById('shell-clear-btn').addEventListener('click', () => {
    const out = document.getElementById('shell-output');
    if (out) out.innerHTML = '';
  });
  document.getElementById('shell-kill-btn').addEventListener('click', () => _cancelRunning());

  const input = document.getElementById('shell-input-field');
  const runBtn = document.getElementById('shell-run-btn');
  const submit = () => {
    const cmd = input.value.trim();
    if (!cmd || _running) return;
    input.value = '';
    _runCommand(cmd);
  };
  runBtn.addEventListener('click', submit);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); submit(); return; }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (!_history.length) return;
      _historyPos = Math.max(0, _historyPos - 1);
      input.value = _history[_historyPos] || '';
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (!_history.length) return;
      _historyPos = Math.min(_history.length, _historyPos + 1);
      input.value = _history[_historyPos] || '';
    }
  });

  header.addEventListener('dblclick', (e) => {
    if (e.target.closest('button, input, select, textarea')) return;
    _toggleFullscreen(content);
  });
  document.addEventListener('keydown', _onKeydown);

  _ensureRegistered();
  _bringToFront();

  const cwdLabel = document.getElementById('shell-cwd-label');
  if (cwdLabel) cwdLabel.textContent = getWorkspace() || '~';

  _appendLine('Interactive bash — runs inside this container as the "odysseus" user (uid 1000).', 'shell-line-meta');
  _appendLine('Passwordless sudo is available: use "sudo apt-get update && sudo apt-get install -y <pkg>" to add system packages. They live only in this container and are gone after a recreate; "pip install --user" and "npm install" still work as before.', 'shell-line-meta');
  input.focus();
}

export function closePanel(direction) {
  if (direction === 'down') {
    try { Modals.minimize(MODAL_ID); return; } catch (_) {}
  }
  _forceClose();
}

function _forceClose() {
  document.removeEventListener('keydown', _onKeydown);
  document.getElementById('tool-shell-btn')?.classList.remove('active');
  document.getElementById('rail-shell')?.classList.remove('active');
  _cancelRunning();
  const m = document.getElementById(MODAL_ID);
  if (m) m.remove();
  try { if (Modals.unregister) Modals.unregister(MODAL_ID); } catch (_) {}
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
  const w = r0.width || Math.min(920, window.innerWidth * 0.92);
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
  // Don't steal Escape from the command input while the user is typing —
  // only close/exit-fullscreen when focus is elsewhere in the window.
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
        railBtnId: 'rail-shell',
        sidebarBtnId: 'tool-shell-btn',
        restoreFn: () => { openPanel(); },
        closeFn: () => { _forceClose(); },
      });
    }
  } catch (_) {}
}

export default {
  openPanel, closePanel, togglePanel, isPanelOpen,
};
