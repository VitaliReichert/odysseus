// packages.js — Packages panel in the Brain modal's "Add" tab.
//
// Native-GUI equivalent of the ODYSSEUS_EXTRA_PIP_PACKAGES .env variable:
// install/remove pip packages (name, version spec, or git+https URL) at
// runtime, no .env edit or restart needed. Mirrors the Skills "Add" flow
// (same input + import-style button, same list/search interface) so the
// two feel like one consistent pattern.
//
// Two lists are shown:
//   - "Added here" — the registry of packages installed through this panel
//     (data/packages.json), with install status/errors.
//   - "Installed" (collapsible) — everything importable in this Python
//     environment right now (`pip list`), for a genuine "what do we have"
//     view independent of how it got there.

import uiModule from './ui.js';

const API = window.location.origin;

let registry = [];        // packages added via this panel
let installedAll = [];    // full `pip list` snapshot
let installedLoaded = false;
let installedOpen = false;

function esc(s) { return uiModule.esc(String(s ?? '')); }

async function loadPackages() {
  try {
    const res = await fetch(`${API}/api/packages`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    registry = data.packages || [];
  } catch (e) {
    registry = [];
  }
  renderPackagesList();
}

async function loadInstalledPackages(force = false) {
  if (installedLoaded && !force) { renderInstalledList(); return; }
  const list = document.getElementById('packages-installed-list');
  if (list) list.innerHTML = `<div style="text-align:center;opacity:0.4;padding:12px 0;font-size:11px;">Loading…</div>`;
  try {
    const res = await fetch(`${API}/api/packages/installed`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    installedAll = data.packages || [];
    installedLoaded = true;
  } catch (e) {
    uiModule.showError('Failed to load installed packages: ' + e.message);
    installedAll = [];
  }
  renderInstalledList();
}

function _statusPill(status) {
  const map = {
    installed: { label: 'installed', color: 'var(--green, #4caf50)' },
    installing: { label: 'installing…', color: 'var(--accent, var(--red))' },
    failed: { label: 'failed', color: 'var(--red, #e06c75)' },
  };
  const m = map[status] || { label: status || 'unknown', color: 'var(--fg-dim, #888)' };
  return `<span class="memory-cat-badge" style="border-color:${m.color};color:${m.color};">${esc(m.label)}</span>`;
}

function renderPackagesList() {
  const container = document.getElementById('packages-list');
  if (!container) return;

  if (!registry.length) {
    container.innerHTML = `<div style="text-align:center;opacity:0.4;padding:16px 0;font-size:11px;">No packages added yet — installs made here will show up as a list.</div>`;
    return;
  }

  container.innerHTML = '';
  for (const pkg of registry) {
    const item = document.createElement('div');
    item.className = 'memory-item';
    item.dataset.target = pkg.target;

    const content = document.createElement('div');
    content.className = 'memory-item-content';

    const textSpan = document.createElement('span');
    textSpan.className = 'memory-item-text';
    textSpan.innerHTML = `<code>${esc(pkg.name || pkg.target)}</code>`;

    const meta = document.createElement('div');
    meta.className = 'memory-item-meta';
    meta.innerHTML = _statusPill(pkg.status);
    if (pkg.target && pkg.target !== pkg.name) {
      const tgt = document.createElement('span');
      tgt.className = 'memory-cat-badge';
      tgt.style.opacity = '0.7';
      tgt.textContent = pkg.target;
      meta.appendChild(tgt);
    }
    if (pkg.status === 'failed' && pkg.error) {
      const err = document.createElement('div');
      err.style.cssText = 'color:var(--red, #e06c75);font-size:10.5px;margin-top:4px;white-space:pre-wrap;';
      err.textContent = pkg.error;
      content.appendChild(textSpan);
      content.appendChild(meta);
      content.appendChild(err);
    } else {
      content.appendChild(textSpan);
      content.appendChild(meta);
    }
    item.appendChild(content);

    const actions = document.createElement('div');
    actions.className = 'memory-item-actions';

    if (pkg.status === 'failed') {
      const retryBtn = document.createElement('button');
      retryBtn.className = 'memory-item-btn';
      retryBtn.textContent = 'retry';
      retryBtn.addEventListener('click', () => addPackage(pkg.target));
      actions.appendChild(retryBtn);
    }

    const delBtn = document.createElement('button');
    delBtn.className = 'memory-item-btn delete';
    delBtn.textContent = 'remove';
    delBtn.addEventListener('click', () => removePackage(pkg.target));
    actions.appendChild(delBtn);

    item.appendChild(actions);
    container.appendChild(item);
  }
}

function renderInstalledList() {
  const container = document.getElementById('packages-installed-list');
  if (!container) return;

  const q = (document.getElementById('packages-installed-search')?.value || '').trim().toLowerCase();
  const filtered = q ? installedAll.filter(p => p.name.toLowerCase().includes(q)) : installedAll;

  const countEl = document.getElementById('packages-installed-count');
  if (countEl) countEl.textContent = installedAll.length ? String(installedAll.length) : '';

  if (!filtered.length) {
    container.innerHTML = `<div style="text-align:center;opacity:0.4;padding:12px 0;font-size:11px;">${installedLoaded ? 'No matches' : 'Loading…'}</div>`;
    return;
  }

  container.innerHTML = filtered.map(p => `
    <div class="memory-item" style="padding:5px 8px;">
      <div class="memory-item-content">
        <span class="memory-item-text"><code>${esc(p.name)}</code></span>
        <div class="memory-item-meta"><span class="memory-cat-badge" style="opacity:0.7;">${esc(p.version)}</span></div>
      </div>
    </div>
  `).join('');
}

async function addPackage(prefillTarget) {
  const input = document.getElementById('new-package-target');
  const target = (prefillTarget || input?.value || '').trim();
  if (!target) {
    uiModule.showError('Enter a package name, version spec, or git+https URL first');
    return;
  }
  const btn = document.getElementById('add-package-btn');
  if (btn) { btn.disabled = true; btn.textContent = 'Installing…'; }
  try {
    const res = await fetch(`${API}/api/packages/add`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
    if (input) input.value = '';
    await loadPackages();
    if (data.ok) {
      uiModule.showToast(`Installed ${data.package?.name || target}`);
      installedLoaded = false; // refresh the "installed" view lazily next time it's opened
      if (installedOpen) loadInstalledPackages(true);
    } else {
      uiModule.showError(`Install failed: ${data.package?.error || 'see details above'}`);
    }
  } catch (err) {
    uiModule.showError('Failed to add package: ' + err.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Install'; }
  }
}

async function removePackage(target) {
  try {
    const res = await fetch(`${API}/api/packages/${encodeURIComponent(target)}`, { method: 'DELETE' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    await loadPackages();
    uiModule.showToast('Removed');
    installedLoaded = false;
    if (installedOpen) loadInstalledPackages(true);
  } catch (err) {
    uiModule.showError('Failed to remove package: ' + err.message);
  }
}

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('add-package-btn')?.addEventListener('click', () => addPackage());
  document.getElementById('new-package-target')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') addPackage();
  });
  document.getElementById('packages-installed-search')?.addEventListener('input', renderInstalledList);

  const toggleBtn = document.getElementById('packages-installed-toggle');
  const installedPanel = document.getElementById('packages-installed-panel');
  toggleBtn?.addEventListener('click', () => {
    installedOpen = !installedOpen;
    installedPanel?.classList.toggle('hidden', !installedOpen);
    toggleBtn.setAttribute('aria-expanded', String(installedOpen));
    toggleBtn.classList.toggle('open', installedOpen);
    if (installedOpen) loadInstalledPackages();
  });

  // Refresh the registry whenever the "Add" tab is opened.
  document.querySelector('.memory-tab[data-memory-tab="add"]')?.addEventListener('click', () => {
    loadPackages();
  });
});

export { loadPackages, loadInstalledPackages, addPackage, removePackage };
export default { loadPackages, loadInstalledPackages, addPackage, removePackage };
