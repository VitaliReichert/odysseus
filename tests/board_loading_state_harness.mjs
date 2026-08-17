// Harness for test_board_loading_state_js.py.
//
// Boots board.js inside jsdom against a stub /api/tickets backend whose ticket
// response is held back on purpose, so the loading state can be inspected while
// the request is still in flight. Reports the skeleton board that is shown
// while loading and the real board after it settles — in particular that no
// "Loading…" text node survives the first real paint into column 1.
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<!doctype html><html><body></body></html>', {
  url: 'http://localhost/',
  pretendToBeVisual: true,
});

for (const k of [
  'window', 'document', 'navigator', 'HTMLElement', 'Node', 'Element', 'Event',
  'CustomEvent', 'MouseEvent', 'KeyboardEvent', 'DocumentFragment', 'getComputedStyle',
  'requestAnimationFrame', 'cancelAnimationFrame', 'localStorage', 'DOMParser', 'NodeFilter',
  'MutationObserver', 'ResizeObserver', 'HTMLTextAreaElement', 'HTMLInputElement',
  'HTMLSelectElement', 'DragEvent', 'FormData', 'File', 'Blob', 'URL', 'matchMedia',
]) {
  globalThis[k] = k === 'window' ? dom.window : dom.window[k];
}
globalThis.confirm = () => true;

// ---------------------------------------------------------------------------
// Fake backend. The ticket list resolves only once `releaseTickets()` is called,
// which keeps the board pinned in its loading state until we have measured it.
// ---------------------------------------------------------------------------
const tickets = [
  {
    id: 'T1', title: 'First ticket', status: 'New', description: '', priority: null,
    assignee: null, group: '', source: 'user', position: 0, comment_count: 0,
    skills: [], comments: [], history: [], attachments: [],
  },
  {
    id: 'T2', title: 'Second ticket', status: 'Working', description: '', priority: null,
    assignee: null, group: '', source: 'user', position: 0, comment_count: 0,
    skills: [], comments: [], history: [], attachments: [],
  },
];

let releaseTickets;
const ticketsGate = new Promise((resolve) => { releaseTickets = resolve; });

globalThis.fetch = async (url) => {
  const u = String(url);
  const json = (body) => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) });
  if (u.includes('/api/tickets/groups')) return json([]);
  if (u.endsWith('/api/tickets')) {
    await ticketsGate;
    return json({ tickets, groups: [] });
  }
  return json({});
};

const board = await import('../static/js/board.js');

const q = (sel) => document.querySelector(sel);
const qa = (sel) => Array.from(document.querySelectorAll(sel));
const out = {};
const settle = () => new Promise(r => setTimeout(r, 60));

board.openPanel();
await settle();

// --- while the tickets request is still pending -----------------------------
const colsEl = () => document.getElementById('board-columns');
out.skeletonColumnsWhileLoading = qa('.board-column').length;
out.ariaBusyWhileLoading = colsEl() ? colsEl().getAttribute('aria-busy') : null;
out.skelCardsWhileLoading = qa('.board-skel-card').length;
out.skeletonStatusesWhileLoading = qa('.board-column').map(c => c.dataset.status);
out.columnsTextWhileLoading = colsEl() ? colsEl().textContent : null;

// --- let the board finish loading -------------------------------------------
releaseTickets();
await settle();
await settle();

out.columnsAfterLoad = qa('.board-column').length;
out.columnsText = colsEl() ? colsEl().textContent : null;
const head = q('.board-column-head');
out.firstColumnHeadText = head ? head.textContent : null;
out.skelCardsAfterLoad = qa('.board-skel-card').length;
out.ariaBusyAfterLoad = colsEl() ? colsEl().getAttribute('aria-busy') : null;
out.dotStatuses = qa('.board-column-dot').map(d => d.getAttribute('data-status'));
out.cardIds = qa('.board-card').map(c => c.dataset.id);
out.columnEmptyCount = qa('.board-column-empty').length;
out.legacyEmptyInColumns = qa('.board-columns .board-empty').length;

console.log(JSON.stringify(out));
// The board arms recurring poll timers that would keep the event loop alive
// forever; the measurements are done, so end the process outright.
process.exit(0);
