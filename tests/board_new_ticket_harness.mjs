// Harness for test_board_new_ticket_js.py.
//
// Boots board.js inside jsdom against a stub /api/tickets backend, clicks the
// toolbar "+ New ticket" button and reports what happened: which POST went out,
// whether the full ticket detail dialog opened (instead of the small inline
// composer), and whether the new card is on the board behind it.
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
// Fake backend. The board starts empty; the POST adds the one ticket.
// ---------------------------------------------------------------------------
const createdTicket = {
  id: 'NEW1',
  title: 'Untitled',
  status: 'New',
  description: '',
  priority: null,
  assignee: null,
  group: '',
  source: 'user',
  position: 0,
  comment_count: 0,
  skills: [],
  comments: [],
  history: [],
  attachments: [],
};

const state = { tickets: [], posts: [] };

globalThis.fetch = async (url, opts) => {
  const u = String(url);
  const json = (body) => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) });
  if (u.includes('/api/tickets/groups')) return json([]);
  if (u.endsWith('/api/tickets') && opts && opts.method === 'POST') {
    state.posts.push(opts.body ? JSON.parse(opts.body) : {});
    state.tickets = [createdTicket];
    return json(createdTicket);
  }
  if (/\/api\/tickets\/NEW1$/.test(u)) return json(createdTicket);
  if (u.endsWith('/api/tickets')) return json({ tickets: state.tickets });
  return json({});
};

const board = await import('../static/js/board.js');

const q = (sel) => document.querySelector(sel);
const out = {};
const settle = () => new Promise(r => setTimeout(r, 60));

board.openPanel();
await settle();

const newBtn = q('#board-new-btn');
newBtn.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
await settle();

const posted = state.posts[0] || {};
out.postedTitle = posted.title;
out.postedStatus = posted.status;
out.detailOpened = !!q('#board-detail-modal');
out.titleFieldPresent = !!q('#bd-title');
out.titleFieldValue = q('#bd-title') ? q('#bd-title').value : null;
out.descriptionFieldPresent = !!q('#bd-description');
out.statusSelectValue = q('#bd-status') ? q('#bd-status').value : null;
out.saveButtonPresent = !!q('#bd-save');
out.commentInputPresent = !!q('#bd-comment-input');
out.composerOpened = !!q('#board-composer-active');
out.cardOnBoard = !!q('.board-card[data-id="NEW1"]');
out.postCount = state.posts.length;

console.log(JSON.stringify(out));
// The board arms recurring poll timers that would keep the event loop alive
// forever; the measurements are done, so end the process outright.
process.exit(0);
