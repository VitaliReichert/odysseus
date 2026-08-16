// Harness for test_board_incremental_render_js.py.
//
// Boots board.js inside jsdom against a stub /api/tickets backend, opens a
// ticket, then feeds it successive backend payloads through the same polling
// path the real board uses (_reloadDetail). It reports what the DOM did:
// whether nodes survived, where the scrollbars ended up, and how many writes
// the update performed.
//
// Node identity is the whole point of the assertions — if an update replaces a
// node instead of updating it in place, the recorded reference stops matching
// the one in the document, which is exactly the bug this guards against.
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
// Fake backend. `state.ticket` is what GET /api/tickets/<id> returns.
// ---------------------------------------------------------------------------
const state = { ticket: null, detailFetches: 0 };

globalThis.fetch = async (url) => {
  const u = String(url);
  const json = (body) => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) });
  if (u.includes('/api/tickets/groups')) return json([]);
  if (/\/api\/tickets\/[^/]+$/.test(u) && !u.endsWith('/api/tickets')) {
    state.detailFetches++;
    return json(state.ticket);
  }
  if (u.includes('/api/tickets')) return json({ tickets: [state.ticket] });
  if (u.includes('/skills')) return json([]);
  return json({});
};

// jsdom has no layout: every element reports 0 for scrollHeight/clientHeight,
// so a scroll container can never be "not at the bottom" and the follow-bottom
// logic would be untestable. Back the three geometry properties with plain
// values the test can set, which is what a browser would give us.
//
// `scrollHeight` may be a function. That is how "the content grew during this
// update" is modelled: the dialog body derives its height from the number of
// comments on screen, so appending one grows the container exactly when the
// morph inserts it — between the capture and the restore, like in a browser.
function makeScrollable(el, { scrollHeight, clientHeight, scrollTop }) {
  let _top = scrollTop;
  const height = typeof scrollHeight === 'function' ? scrollHeight : () => scrollHeight;
  Object.defineProperties(el, {
    scrollHeight: { configurable: true, get: height },
    clientHeight: { configurable: true, get: () => clientHeight },
    scrollTop: {
      configurable: true,
      get: () => _top,
      set: (v) => { _top = Math.max(0, Math.min(v, height() - clientHeight)); },
    },
  });
  return el;
}

const _commentCount = () => document.querySelectorAll('.board-comment').length;

const board = await import('../static/js/board.js');

const q = (sel) => document.querySelector(sel);
const out = {};

function baseTicket(over) {
  return Object.assign({
    id: 'T1',
    title: 'Fix the streaming',
    status: 'Working',
    description: 'Some description',
    priority: 'high',
    assignee: 'ada',
    group: '',
    source: 'user',
    position: 1,
    comment_count: 1,
    skills: [],
    comments: [
      { id: 'c1', author: 'agent', body: 'first comment', created_at: '2024-01-01T00:00:00Z' },
    ],
    history: [
      { id: 'h1', event_type: 'created', to_value: 'New', actor: 'ada', created_at: '2024-01-01T00:00:00Z' },
    ],
    attachments: [],
    links: [],
    pipeline_state: {
      status: 'running',
      stage: 'Coder',
      live: { round: 1, max_rounds: 10, tool: 'bash', command: 'pytest', tail: 'line1\nline2\n', text: '', elapsed_s: 5 },
    },
  }, over || {});
}

// ---------------------------------------------------------------------------
// Open the board and the ticket.
// ---------------------------------------------------------------------------
state.ticket = baseTicket();
board.openPanel();
await new Promise(r => setTimeout(r, 50));
await board.default.refresh();
await new Promise(r => setTimeout(r, 20));

// _openDetail is not exported; the board opens a ticket when its card is
// clicked, which is the path a user takes too.
const card = q('.board-card[data-id="T1"]');
out.cardFound = !!card;
card.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
await new Promise(r => setTimeout(r, 50));

const modal = q('#board-detail-modal');
out.detailOpened = !!modal;

// References to the exact nodes on screen right now. If an update replaces any
// of them, the identity checks below fail.
const before = {
  modal,
  content: q('.modal-content'),
  body: q('.board-detail-body'),
  title: q('#bd-title'),
  status: q('#bd-status'),
  comment1: q('.board-comment[data-id="c1"]'),
  commentInput: q('#bd-comment-input'),
  liveOut: q('[data-live-scroll="out"]'),
};
out.hasLiveOut = !!before.liveOut;
out.hasCommentDataId = !!before.comment1;

// Give the scroll containers a real geometry and park the user mid-document:
// body scrolled to 120 (not at the end), the live output pane at its end.
makeScrollable(before.body, { scrollHeight: () => 2000 + 200 * _commentCount(), clientHeight: 400, scrollTop: 120 });
makeScrollable(before.liveOut, { scrollHeight: 1000, clientHeight: 140, scrollTop: 860 });
out.liveOutStartedAtBottom = before.liveOut.scrollHeight - before.liveOut.scrollTop - before.liveOut.clientHeight <= 20;

// Count DOM writes from here on, so "an update with no changes writes nothing"
// is measured rather than assumed.
let mutations = 0;
const observer = new dom.window.MutationObserver((recs) => { mutations += recs.length; });
observer.observe(modal, { childList: true, subtree: true, attributes: true, characterData: true });

const settle = () => new Promise(r => setTimeout(r, 30));

// --- 1. A refresh that changes nothing must not touch the DOM. -------------
mutations = 0;
await board._reloadDetail('T1');
await settle();
out.noopMutations = mutations;
out.noopScrollTop = before.body.scrollTop;

// --- 2. New output arrives; the user is NOT at the bottom of the dialog. ---
state.ticket = baseTicket({
  pipeline_state: {
    status: 'running',
    stage: 'Coder',
    live: { round: 2, max_rounds: 10, tool: 'bash', command: 'pytest', tail: 'line1\nline2\nline3\nline4\n', text: '', elapsed_s: 9 },
  },
});
mutations = 0;
await board._reloadDetail('T1');
await settle();
out.streamMutations = mutations;
out.bodyScrollAfterStream = before.body.scrollTop;          // must stay 120
out.liveOutScrollAfterStream = before.liveOut.scrollTop;    // followed to the end
out.liveOutText = q('[data-live-scroll="out"]').textContent;
out.sameLiveOutNode = q('[data-live-scroll="out"]') === before.liveOut;
out.sameBodyNode = q('.board-detail-body') === before.body;
out.sameModalNode = q('#board-detail-modal') === before.modal;
out.sameComment1Node = q('.board-comment[data-id="c1"]') === before.comment1;
out.sameCommentInput = q('#bd-comment-input') === before.commentInput;

// --- 3. The user scrolls up in the output pane; new lines must not yank. ---
before.liveOut.scrollTop = 200;
state.ticket = baseTicket({
  pipeline_state: {
    status: 'running',
    stage: 'Coder',
    live: { round: 3, max_rounds: 10, tool: 'bash', command: 'pytest', tail: 'line1\nline2\nline3\nline4\nline5\nline6\n', text: '', elapsed_s: 14 },
  },
});
await board._reloadDetail('T1');
await settle();
out.liveOutScrollAfterScrollUp = before.liveOut.scrollTop;   // must stay 200

// --- 4. A new comment appends; the existing one is reused. -----------------
state.ticket = baseTicket({
  comment_count: 2,
  comments: [
    { id: 'c1', author: 'agent', body: 'first comment', created_at: '2024-01-01T00:00:00Z' },
    { id: 'c2', author: 'agent', body: 'second comment', created_at: '2024-01-01T00:05:00Z' },
  ],
});
await board._reloadDetail('T1');
await settle();
out.commentIds = [...document.querySelectorAll('.board-comment')].map(el => el.dataset.id);
out.comment1SurvivedAppend = q('.board-comment[data-id="c1"]') === before.comment1;
out.bodyScrollAfterComment = before.body.scrollTop;          // still 120

// --- 5. A status change updates the field in place. ------------------------
state.ticket = baseTicket({ status: 'Reviewable', comment_count: 2, comments: state.ticket.comments });
await board._reloadDetail('T1');
await settle();
out.statusValue = q('#bd-status').value;
out.sameStatusNode = q('#bd-status') === before.status;
out.sameTitleNode = q('#bd-title') === before.title;
out.detailStillOpen = !!q('#board-detail-modal');
out.bodyScrollAfterStatus = before.body.scrollTop;

// --- 6. An unsaved comment draft survives an update. -----------------------
before.commentInput.value = 'a draft the user is typing';
state.ticket = baseTicket({
  status: 'Reviewable',
  comment_count: 3,
  comments: [
    ...state.ticket.comments,
    { id: 'c3', author: 'agent', body: 'third comment', created_at: '2024-01-01T00:09:00Z' },
  ],
});
await board._reloadDetail('T1');
await settle();
out.draftSurvived = q('#bd-comment-input').value;

// --- 7. The board list reuses its cards across a refresh. ------------------
// Settle the board first: the ticket changed column during the steps above, and
// a card that moves column genuinely has to be re-created. What must NOT happen
// is a rebuild when the card stays put, so measure across two later refreshes.
await board.default.refresh();
await settle();
const cardBefore = q('.board-card[data-id="T1"]');
out.cardInBoardBefore = !!cardBefore;

await board.default.refresh();          // identical data
await settle();
out.sameCardNodeNoChange = q('.board-card[data-id="T1"]') === cardBefore;

// A new comment bumps the card's 💬 count: the card must be updated, not replaced.
state.ticket = baseTicket({
  status: 'Reviewable',
  comment_count: 7,
  comments: state.ticket.comments,
});
await board.default.refresh();
await settle();
out.sameCardNodeAfterChange = q('.board-card[data-id="T1"]') === cardBefore;
out.cardCommentCount = q('.board-card[data-id="T1"]').textContent.includes('7');
out.detailStillOpenAfterBoardRefresh = !!q('#board-detail-modal');

// --- 8. Parked at the newest comment, the dialog keeps up by itself. -------
// The mirror image of step 4: there the reader sat mid-document and had to be
// left alone, here they sit at the end and must not be left behind. Three
// comments on screen -> the body is 2600 tall, so its end is 2200; the fourth
// comment grows it to 2800 and the end moves to 2400.
before.body.scrollTop = 99999;                  // clamps to the current end
out.bodyStartedAtBottom = before.body.scrollTop === 2200;
state.ticket = baseTicket({
  status: 'Reviewable',
  comment_count: 4,
  comments: [
    ...state.ticket.comments,
    { id: 'c4', author: 'agent', body: 'fourth comment', created_at: '2024-01-01T00:12:00Z' },
  ],
});
await board._reloadDetail('T1');
await settle();
out.bodyScrollWhenFollowing = before.body.scrollTop;

// --- 9. The running command ends: the live block changes SHAPE. -----------
// While a tool runs the block is [name, command, output]; the moment it
// finishes only [output] is left. Matched positionally, the output pane is
// lined up against the name span, replaced, and the reader's scroll is gone.
state.ticket = baseTicket({
  status: 'Reviewable', comment_count: 4, comments: state.ticket.comments,
  pipeline_state: {
    status: 'running', stage: 'Coder',
    live: { round: 4, max_rounds: 10, tool: 'bash', command: 'pytest -q', tail: 'A\nB\nC\n', text: '', elapsed_s: 20 },
  },
});
await board._reloadDetail('T1');
await settle();
const outPane = q('[data-live-scroll="out"]');
out.hasOutPaneWithTool = !!outPane;
makeScrollable(outPane, { scrollHeight: 1000, clientHeight: 140, scrollTop: 200 });

state.ticket = baseTicket({
  status: 'Reviewable', comment_count: 4, comments: state.ticket.comments,
  pipeline_state: {
    status: 'running', stage: 'Coder',
    live: { round: 4, max_rounds: 10, tool: null, command: '', tail: 'A\nB\nC\nD\n', text: '', elapsed_s: 24 },
  },
});
await board._reloadDetail('T1');
await settle();
// Read from whatever pane is on screen NOW, not from the captured reference:
// a replaced pane is a fresh node scrolled to 0, and measuring the detached
// old one would report the reader's offset as intact when it is gone.
const outNow = q('[data-live-scroll="out"]');
out.sameOutPaneAfterToolEnded = outNow === outPane;
out.outScrollAfterToolEnded = outNow ? outNow.scrollTop : -1;
out.outTextAfterToolEnded = outNow ? outNow.textContent : '';
out.toolRowGone = !q('.board-ai-live-tool .cmd');

// --- 10. The whole AI section disappears when the run ends. ----------------
// Two children vanish from the dialog body at once. Everything below them
// (attachments, comments, history) must stay put instead of sliding up into
// the neighbouring node.
const commentsBox = q('#bd-comments');
const historyBox = q('#bd-history');
const comment1Again = q('.board-comment[data-id="c1"]');
state.ticket = baseTicket({
  status: 'Reviewable', comment_count: 4, comments: state.ticket.comments,
  pipeline_state: null,
});
await board._reloadDetail('T1');
await settle();
out.aiSectionGone = !q('#bd-ai-box') && !q('#bd-ai-live');
out.sameCommentsBoxAfterAiGone = q('#bd-comments') === commentsBox;
out.sameHistoryBoxAfterAiGone = q('#bd-history') === historyBox;
out.sameCommentAfterAiGone = q('.board-comment[data-id="c1"]') === comment1Again;
out.commentCountAfterAiGone = document.querySelectorAll('.board-comment').length;

observer.disconnect();
console.log(JSON.stringify(out));
// The board arms recurring poll timers that would keep the event loop alive
// forever; the measurements are done, so end the process outright.
process.exit(0);
