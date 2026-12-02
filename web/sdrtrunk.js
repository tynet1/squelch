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
    const live = data.live || {};
    const calls = `${ing.uploads || 0} call${ing.uploads === 1 ? '' : 's'} since Squelch started · last ${ago(ing.last_upload)}`
      + ` · last decoded activity ${ago(live.last_activity)}`
      + ((live.on_air || []).length ? ` · ${live.on_air.length} on air now` : '');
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

// ── DMR talkgroups (Groups tab) and RadioReference import (Status tab) ────────
// Each DMR system SDRTrunk follows gets its own talkgroup list with its own
// mute / lockout / alert / priority (sdrtrunk.json), separate from P25's.
(() => {
  const el = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const groupsPage = el('page-groups');
  const picker = el('groups-systems');
  const view = el('dmr-view');
  const list = el('dmr-list');
  let systems = [];
  let current = '';          // '' = P25, else a DMR system name
  let data = null;
  let query = '';
  let hold = null;           // {system, tgid, tag} while a DMR talkgroup is held

  async function req(method, url, body) {
    const r = await fetch(url, {
      method, headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    let res = {};
    try { res = await r.json(); } catch (_) {}
    if (!r.ok) throw new Error(res.detail || `Request failed (${r.status})`);
    return res;
  }

  async function loadSystems() {
    try {
      const r = await req('GET', '/api/sdrtrunk');
      systems = (r.config.systems || []).map(s => s.name);
    } catch (_) { systems = []; }
    if (current && !systems.includes(current)) current = '';
    renderPicker();
  }

  function renderPicker() {
    picker.hidden = !systems.length;
    picker.innerHTML = [['', 'P25'], ...systems.map(n => [n, `${n} · DMR`])].map(([v, t]) =>
      `<button class="calls-view${v === current ? ' active' : ''}" data-sys="${esc(v)}" role="tab">${esc(t)}</button>`).join('');
    picker.querySelectorAll('button').forEach(b => b.addEventListener('click', () => choose(b.dataset.sys)));
    showCurrent();
  }

  function showCurrent() {
    const dmr = !!current;
    groupsPage.querySelector('.groups-views').hidden = dmr;
    view.hidden = !dmr;
    if (dmr) {
      el('unknown-view').hidden = true;
      el('groups-all-view').hidden = true;
    } else if (el('groups-all-view').hidden && el('unknown-view').hidden) {
      groupsPage.querySelector('.groups-views .calls-view.active')?.click();
      if (el('groups-all-view').hidden && el('unknown-view').hidden) el('groups-all-view').hidden = false;
    }
  }

  function choose(sys) {
    current = sys;
    renderPicker();
    if (current) load();
  }

  async function load() {
    if (!current) return;
    try {
      data = await req('GET', `/api/sdrtrunk/talkgroups?system=${encodeURIComponent(current)}`);
    } catch (e) {
      el('dmr-meta').textContent = e.message;
      list.innerHTML = '';
      return;
    }
    render();
  }

  const icons = {
    bell: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>',
    on: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>',
    off: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>',
    lock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="4.93" y1="4.93" x2="19.07" y2="19.07"/></svg>',
  };

  function render() {
    if (!data) return;
    const tgs = data.talkgroups.filter(t => !query || String(t.tgid).includes(query)
      || (t.tag || '').toLowerCase().includes(query));
    const listed = data.talkgroups.filter(t => t.listed).length;
    const heard = data.talkgroups.length - listed;
    el('dmr-meta').textContent = `${listed} talkgroup${listed === 1 ? '' : 's'}`
      + (heard ? ` + ${heard} heard, not in the list` : '')
      + ` · ${data.system}${data.site ? ` (${data.site})` : ''} · ${data.frequencies_mhz.join(', ')} MHz`;
    hold = data.hold;
    renderHold();
    if (!tgs.length) {
      list.innerHTML = `<li class="call-item-empty">${data.talkgroups.length ? 'No matches' : 'No talkgroups yet'}</li>`;
      return;
    }
    list.innerHTML = tgs.map(t => {
      const held = hold && hold.tgid === t.tgid;
      const cls = ['tg-item', held ? 'is-active' : '', t.mute ? 'is-muted' : '', t.lockout ? 'is-lockedout' : ''].filter(Boolean).join(' ');
      const name = t.tag || (t.listed ? 'Unnamed' : 'Heard, no name');
      return `
        <li class="${cls}" data-tgid="${t.tgid}" data-tag="${esc(t.tag)}">
          <span class="tg-active-dot"></span>
          <span class="tg-tgid">${t.tgid}</span>
          <span class="tg-name dmr-rename" title="Rename">${esc(name)}${t.calls ? ` <small>· ${t.calls}</small>` : ''}</span>
          <div class="tg-actions">
            <button class="tg-action-btn tg-prio-btn${t.priority < 3 ? ' prio-high' : ''}" data-act="priority" title="Priority (1 = highest)">P${t.priority}</button>
            <button class="tg-action-btn tg-alert-btn${t.alert ? ' alert-on' : ''}" data-act="alert" title="${t.alert ? 'Stop alerts' : 'Alert me on calls'}">${icons.bell}</button>
            <button class="tg-action-btn tg-mute-btn${t.mute ? ' mute-on' : ''}" data-act="mute" title="${t.mute ? 'Unmute' : 'Mute'}">${t.mute ? icons.off : icons.on}</button>
            <button class="tg-action-btn tg-lockout-btn${t.lockout ? ' lockout-on' : ''}" data-act="lockout" title="${t.lockout ? 'Remove lockout' : 'Lockout'}">${icons.lock}</button>
          </div>
        </li>`;
    }).join('');
  }

  function renderHold() {
    const box = el('dmr-hold');
    const mine = hold && hold.system === current;
    box.hidden = !mine;
    if (mine) {
      box.innerHTML = `Holding TG ${hold.tgid}${hold.tag ? ` (${esc(hold.tag)})` : ''}: only its calls play.
        <button class="muted-clear-btn" id="dmr-release">Release</button>`;
      el('dmr-release').addEventListener('click', () => setHold(null));
    }
  }

  async function patch(tgid, change) {
    try {
      await req('PATCH', `/api/sdrtrunk/talkgroups/${tgid}?system=${encodeURIComponent(current)}`, change);
    } catch (e) { alert(e.message); }
    load();
  }

  async function setHold(t) {
    try {
      await req('POST', '/api/dmr/hold', t ? { system: current, tgid: t.tgid, tag: t.tag } : {});
    } catch (e) { alert(e.message); }
    load();
  }

  list.addEventListener('click', e => {
    const row = e.target.closest('.tg-item');
    if (!row || !data) return;
    const t = data.talkgroups.find(x => x.tgid === Number(row.dataset.tgid));
    if (!t) return;
    const act = e.target.closest('[data-act]')?.dataset.act;
    if (act === 'priority') {
      const v = prompt(`Priority for DMR talkgroup ${t.tgid}: 1 = highest, 9 = lowest (default 3).\n`
        + 'When several DMR calls are waiting, the lowest number plays first.', t.priority);
      if (v === null) return;
      const p = Number(v);
      if (!Number.isInteger(p) || p < 1 || p > 9) return alert('Use a number from 1 to 9');
      return patch(t.tgid, { priority: p });
    }
    if (act) return patch(t.tgid, { [act]: !t[act] });
    if (e.target.closest('.dmr-rename')) {
      const v = prompt(`Name for DMR talkgroup ${t.tgid}`, t.tag || '');
      if (v !== null) patch(t.tgid, { tag: v.trim() });
      return;
    }
    setHold(hold && hold.tgid === t.tgid && hold.system === current ? null : t);
  });

  el('dmr-search').addEventListener('input', e => { query = e.target.value.trim().toLowerCase(); render(); });

  el('dmr-remove').addEventListener('click', async () => {
    if (!current || !confirm(`Remove ${current} from SDRTrunk? Its calls stay in the Calls tab.`)) return;
    try {
      const r = await req('DELETE', `/api/sdrtrunk/systems/${encodeURIComponent(current)}`);
      el('dmr-meta').textContent = r.note || 'Removed.';
    } catch (e) { return alert(e.message); }
    current = '';
    loadSystems();
  });

  // Monitor: show when a DMR talkgroup is held (HOLD/SCAN act on DMR calls too).
  window.onDmrHold = h => {
    hold = h;
    const btn = el('btn-hold');
    btn.classList.toggle('held', !!h);
    btn.textContent = h ? `HOLD ${h.tgid}` : 'HOLD';
    btn.title = h ? `Holding DMR talkgroup ${h.tgid}${h.tag ? ` (${h.tag})` : ''}; tap SCAN to release` : '';
    if (current) renderHold();
  };

  // Monitor: DMR calls on the air now (from SDRTrunk's call event logs).
  window.onDmrLive = calls => {
    const box = el('dmr-live');
    box.hidden = !calls.length;
    box.innerHTML = calls.map(c => {
      const name = c.tag || `TG ${c.tgid}`;
      const bits = [c.system, c.tag ? `TG ${c.tgid}` : '', c.src ? `SRC ${c.src}` : '',
                    c.freq ? `${(c.freq / 1e6).toFixed(4)} MHz` : '', c.encrypted ? 'encrypted' : ''].filter(Boolean);
      return `<div class="dmr-live-row"><span class="call-badge active">DMR ON AIR</span>
        <span class="dmr-live-name">${esc(name)}</span> <span class="dmr-live-meta">${esc(bits.join(' · '))}</span></div>`;
    }).join('');
  };

  // Status → SDRTrunk setup: add a DMR system from RadioReference.
  el('st-rr-btn').addEventListener('click', async () => {
    const input = el('st-rr'), status = el('st-rr-status'), btn = el('st-rr-btn');
    if (!input.value.trim()) return;
    btn.disabled = true;
    status.className = 'save-status';
    status.textContent = 'Fetching from RadioReference…';
    try {
      const r = await req('POST', '/api/sdrtrunk/import', { system: input.value.trim() });
      status.className = 'save-status success';
      status.textContent = `Added ${r.system}: ${r.frequencies_mhz.length} repeaters, ${r.talkgroups} talkgroups. ${r.note || ''}`;
      input.value = '';
      loadSystems();
    } catch (e) {
      status.className = 'save-status error';
      status.textContent = `Error: ${e.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  new MutationObserver(() => {
    if (groupsPage.classList.contains('active')) { showCurrent(); loadSystems(); if (current) load(); }
  }).observe(groupsPage, { attributes: true, attributeFilter: ['class'] });
  loadSystems();
})();
