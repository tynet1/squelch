'use strict';

// ── DMR via SDRTrunk (Status tab) ─────────────────────────────────────────────
// Shows whether SDRTrunk is running and taking calls, what's in the way if it
// isn't, and picks its dongle / turns it on. Polls only while Status shows.
(() => {
  const el = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const statusPage = el('page-status');
  const cards = el('st-cards');
  let data = null;

  const ago = t => {
    if (!t) return 'never';
    const s = Math.max(0, Date.now() / 1000 - t);
    if (s < 90) return `${Math.round(s)}s ago`;
    if (s < 5400) return `${Math.round(s / 60)} min ago`;
    return new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  };

  async function refresh() {
    try {
      const r = await fetch('/api/sdrtrunk');
      if (!r.ok) throw new Error(r.status);
      data = await r.json();
    } catch (e) {
      cards.innerHTML = '<div class="call-item-empty">SDRTrunk status unavailable</div>';
      return;
    }
    const cfg = data.config, ing = data.ingest || {};
    const running = data.service === 'active';
    const systems = cfg.systems.map(s => s.name).join(', ') || 'no systems';
    let dot = 'inactive', label = 'Off';
    if (running && data.installed && data.codec === false) { dot = 'warn'; label = 'Running, but no DMR audio codec, so no calls'; }
    else if (running && (ing.last_test || ing.last_upload)) { dot = 'active'; label = 'Running, connected to Squelch'; }
    else if (running) { dot = 'warn'; label = 'Running, no contact yet (it checks in as it starts, then with each call)'; }
    else if (cfg.enabled) { dot = 'failed'; label = `Not running (${data.service})`; }
    const calls = `${ing.uploads || 0} call${ing.uploads === 1 ? '' : 's'} since Squelch started · last ${ago(ing.last_upload)}`;
    cards.innerHTML = `
      <div class="svc-card rx-card">
        <div class="svc-info">
          <span class="svc-dot ${dot}"></span>
          <div class="rx-text">
            <div><span class="svc-name">SDRTrunk</span>
                 <span class="svc-state">${esc(cfg.serial || 'no dongle')}</span></div>
            <div class="rx-detail">${esc(label)} · ${esc(systems)}</div>
            ${running || ing.uploads ? `<div class="rx-detail">${esc(calls)}</div>` : ''}
            ${ing.last_error ? `<div class="rx-detail">Last error: ${esc(ing.last_error)}</div>` : ''}
          </div>
        </div>
      </div>` +
      data.problems.map(p => `<div class="rx-hint">${esc(p)}</div>`).join('');
  }

  function fillForm() {
    if (!data) return;
    const cfg = data.config;
    const opts = [{ v: '', t: 'Choose a dongle', dis: false }];
    for (const d of data.dongles) {
      if (!d.serial) continue;
      const mine = d.owner === 'op25';
      opts.push({ v: d.serial, t: `${d.serial}${mine ? ' (OP25, in use)' : ''}`, dis: mine });
    }
    if (cfg.serial && !opts.some(o => o.v === cfg.serial)) {
      opts.push({ v: cfg.serial, t: `${cfg.serial} (not plugged in)`, dis: false });
    }
    el('st-serial').innerHTML = opts.map(o =>
      `<option value="${esc(o.v)}"${o.v === cfg.serial ? ' selected' : ''}${o.dis ? ' disabled' : ''}>${esc(o.t)}</option>`).join('');
    el('st-enabled').checked = cfg.enabled;
  }

  async function save() {
    const status = el('st-save-status'), btn = el('st-save-btn');
    btn.disabled = true;
    status.className = 'save-status';
    status.textContent = 'Saving…';
    try {
      const r = await fetch('/api/sdrtrunk', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: el('st-enabled').checked, serial: el('st-serial').value }),
      });
      const res = await r.json();
      if (!r.ok) throw new Error(res.detail || r.status);
      status.textContent = res.ok
        ? (el('st-enabled').checked ? 'Saved. SDRTrunk is starting; it takes about 20 seconds.' : 'Saved. SDRTrunk stopped.')
        : `Saved, but systemctl said: ${res.output || 'failed'}`;
      status.className = res.ok ? 'save-status success' : 'save-status error';
      setTimeout(refresh, 3000);
    } catch (e) {
      status.textContent = `Error: ${e.message}`;
      status.className = 'save-status error';
    } finally {
      btn.disabled = false;
    }
  }

  el('st-save-btn').addEventListener('click', save);
  el('st-setup').addEventListener('toggle', async () => {
    if (el('st-setup').open) { await refresh(); fillForm(); }
  });

  let timer = null;
  const tick = () => {
    if (statusPage.classList.contains('active')) {
      if (!timer) { refresh(); timer = setInterval(refresh, 5000); }
    } else if (timer) {
      clearInterval(timer); timer = null;
    }
  };
  new MutationObserver(tick).observe(statusPage, { attributes: true, attributeFilter: ['class'] });
  tick();
})();
