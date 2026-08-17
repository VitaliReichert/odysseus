// Harness for test_board_placeholder_cleanup_js.py.
//
// Boots board.js inside jsdom against a stub /api/tickets backend and replays
// the whole "+ New ticket" → close lifecycle in several variants: closed via
// the X button / Escape / a backdrop click without typing anything (the ticket
// must be DELETED), closed after filling in a field (it must be KEPT), an
// EXISTING empty "Untitled" ticket merely opened and closed (never deleted),
// and a delete call that fails (dialog closes, ticket stays, no throw).
//
// Exactly ONE scenario runs per process (its name is argv[2]): board.js arms
// recurring poll timers, and a second scenario in the same process would have
// the previous instance's timers render into the new document.
import { JSDOM } from 'jsdom';

function boot() {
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
  return dom;
}

// A backend whose ticket table starts from `seed`. Records every DELETE/PUT.
function makeBackend({ seed = [], failDelete = false } = {}) {
  const state = {
    tickets: seed.map(t => ({ ...t })),
    deletes: [],
    puts: [],
    posts: [],
    nextId: 1,
  };
  const base = {
    title: 'Untitled', status: 'New', description: '', priority: null,
    assignee: null, group: '', source: 'user', position: 0, comment_count: 0,
    labels: [], skills: [], comments: [], history: [], attachments: [],
    pipeline_state: null,
  };
  globalThis.fetch = async (url, opts) => {
    const u = String(url);
    const method = (opts && opts.method) || 'GET';
    const json = (body, ok = true, status = 200) => ({
      ok, status, json: async () => body, text: async () => JSON.stringify(body),
    });
    if (u.includes('/api/tickets/groups')) return json([]);
    if (u.endsWith('/api/tickets') && method === 'POST') {
      const payload = opts.body ? JSON.parse(opts.body) : {};
      state.posts.push(payload);
      const t = { ...base, ...payload, id: `NEW${state.nextId++}` };
      state.tickets.push(t);
      return json({ ...t });
    }
    const m = u.match(/\/api\/tickets\/([A-Za-z0-9_-]+)$/);
    if (m && method === 'DELETE') {
      state.deletes.push(m[1]);
      if (failDelete) return json({ detail: 'boom' }, false, 500);
      state.tickets = state.tickets.filter(t => t.id !== m[1]);
      return json({ ok: true });
    }
    if (m && method === 'PUT') {
      const patch = opts.body ? JSON.parse(opts.body) : {};
      state.puts.push({ id: m[1], patch });
      const t = state.tickets.find(x => x.id === m[1]);
      if (t) Object.assign(t, patch);
      return json(t ? { ...t } : {});
    }
    if (m && method === 'GET') {
      const t = state.tickets.find(x => x.id === m[1]);
      return t ? json({ ...t }) : json({ detail: 'gone' }, false, 404);
    }
    // Copies, not the live array: board.js keeps the list it is handed as its
    // own client state and mutates it, which would alias the fake DB.
    if (u.endsWith('/api/tickets')) return json({ tickets: state.tickets.map(t => ({ ...t })) });
    return json({});
  };
  return state;
}

const settle = () => new Promise(r => setTimeout(r, 80));
const q = (sel) => document.querySelector(sel);

async function clickNewTicket(dom) {
  q('#board-new-btn').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  await settle();
}

function closeViaX(dom) {
  q('#board-detail-modal #board-detail-close')
    .dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
}

function closeViaEscape(dom) {
  document.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
}

function closeViaBackdrop(dom) {
  const modal = q('#board-detail-modal');
  // The click only closes when the press STARTED on the backdrop.
  modal.dispatchEvent(new dom.window.MouseEvent('mousedown', { bubbles: true }));
  modal.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
}

// --- Scenario registry -----------------------------------------------------
const SCENARIOS = {};
const scenario = (name, spec) => { SCENARIOS[name] = spec; };

async function run(name) {
  const { seed, failDelete, act } = SCENARIOS[name];
  const dom = boot();
  const backend = makeBackend({ seed, failDelete });
  const board = await import('../static/js/board.js');
  board.openPanel();
  await settle();
  const res = await act({ dom, board, backend });
  await settle();
  return {
    ...res,
    deletes: backend.deletes,
    puts: backend.puts,
    ticketsLeft: backend.tickets.map(t => ({ id: t.id, title: t.title })),
    dialogOpen: !!q('#board-detail-modal'),
    untitledCards: [...document.querySelectorAll('.board-card-title')]
      .filter(el => el.textContent.trim() === 'Untitled').length,
    cardIds: [...document.querySelectorAll('.board-card')].map(c => c.dataset.id),
  };
}

// 1. Creation still works exactly as before.
scenario('create', {
  act: async ({ dom, backend }) => {
    await clickNewTicket(dom);
    return {
      detailOpened: !!q('#board-detail-modal'),
      postedTitle: (backend.posts[0] || {}).title,
      postCount: backend.posts.length,
      cardOnBoard: !!q('.board-card[data-id="NEW1"]'),
    };
  },
});

// 2. Close via X without typing → deleted.
scenario('close_x_empty', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    closeViaX(dom);
    await settle();
    return {};
  },
});

// 3. Close via Escape without typing → deleted.
scenario('close_escape_empty', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    closeViaEscape(dom);
    await settle();
    return {};
  },
});

// 4. Close via backdrop click without typing → deleted.
scenario('close_backdrop_empty', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    closeViaBackdrop(dom);
    await settle();
    return {};
  },
});

// 5. Typed a title, then closed → kept, with that title.
scenario('close_with_title', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    q('#bd-title').value = 'Fix the login bug';
    closeViaX(dom);
    await settle();
    return {};
  },
});

// 6. Title left empty but a description typed → kept.
scenario('close_with_description', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    q('#bd-title').value = '';
    q('#bd-description').value = 'Some notes about what to do.';
    closeViaX(dom);
    await settle();
    return {};
  },
});

// 7. Only an assignee set → kept.
scenario('close_with_assignee', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    q('#bd-assignee').value = 'vitali';
    closeViaX(dom);
    await settle();
    return {};
  },
});

// 8. Only a priority set → kept.
scenario('close_with_priority', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    q('#bd-priority').value = 'high';
    closeViaX(dom);
    await settle();
    return {};
  },
});

// 9. Typed a title and then deleted it again → still an empty placeholder.
scenario('close_title_typed_then_cleared', {
  act: async ({ dom }) => {
    await clickNewTicket(dom);
    q('#bd-title').value = 'oops';
    q('#bd-title').value = '   ';
    closeViaX(dom);
    await settle();
    return {};
  },
});

// 10. An EXISTING empty "Untitled" ticket, merely opened and closed.
scenario('existing_untitled_untouched', {
  seed: [{
    id: 'OLD1', title: 'Untitled', status: 'New', description: '', priority: null,
    assignee: null, group: '', source: 'user', position: 0, comment_count: 0,
    labels: [], skills: [], comments: [], history: [], attachments: [], pipeline_state: null,
  }],
  act: async ({ dom }) => {
    const card = q('.board-card[data-id="OLD1"]');
    card.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
    await settle();
    const opened = !!q('#board-detail-modal');
    closeViaX(dom);
    await settle();
    return { opened };
  },
});

// 11. Delete fails → dialog still closes, ticket stays, error logged, no throw.
scenario('delete_fails', {
  failDelete: true,
  act: async ({ dom }) => {
    const errors = [];
    const origErr = console.error;
    console.error = (...a) => { errors.push(a.map(String).join(' ')); };
    let threw = false;
    try {
      await clickNewTicket(dom);
      closeViaX(dom);
      await settle();
    } catch (_) { threw = true; }
    console.error = origErr;
    return {
      threw,
      loggedError: errors.some(e => e.toLowerCase().includes('placeholder')),
      errorDialog: !!document.querySelector('.board-error-dialog'),
    };
  },
});

const name = process.argv[2];
if (name === '--list') {
  console.log(JSON.stringify(Object.keys(SCENARIOS)));
  process.exit(0);
}
if (!SCENARIOS[name]) {
  console.error(`unknown scenario: ${name}`);
  process.exit(2);
}
console.log(JSON.stringify(await run(name)));
// The board arms recurring poll timers that would keep the event loop alive
// forever; the measurements are done, so end the process outright.
process.exit(0);
