'use strict';

// ── Incidents page: what the calls were about, from Claude ───────────────────
// Active / Saved / Dismissed, search, and each incident's calls. Playback goes
// through the Calls page's player (window.callsPlayer, calls.js).
(() => {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const PAGE = 50;
  const KIND_ICON = { fire: '🔥', medical: '🚑', police: '🚓', traffic: '🚗', rescue: '🛟',
                      hazmat: '☣️', weather: '🌩️', service: '🛠️', other: '📍' };

  const el = {
    page: $('page-incidents'), nav: $('nav-incidents'), list: $('incidents-list'), meta: $('incidents-meta'),
    search: $('inc-search'), system: $('inc-system'), range: $('inc-range'), more: $('inc-more'),
    views: [...document.querySelectorAll('#inc-views .calls-view')],
  };

  async function api(method, url, body) {
    const r = await fetch(url, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || `Request failed (${r.status})`);
    return data;
  }

  let view = 'active';
  // Each view keeps its own time range: saved ones are usually older.
  const ranges = { active: 24, saved: 0, dismissed: 0 };
  let systemFilter = '@active';
  let incidents = [];
  let exhausted = true;
  let loading = false;
  let searchTimer = null;
  const open = { id: null, calls: null };       // the expanded incident
  let aiOn = false;

  try {
    Object.assign(ranges, JSON.parse(localStorage.getItem('squelch.incRanges') || '{}'));
    systemFilter = localStorage.getItem('squelch.incSystem') ?? '@active';
  } catch (_) {}

  const fmtTime = t => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  const fmtClock = t => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  const fmtShortDay = t => new Date(t * 1000).toLocaleDateString([], { month: 'short', day: 'numeric' });
  const fmtDay = t => new Date(t * 1000).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });

  function span(i) {
    const a = fmtClock(i.first), b = fmtClock(i.last);
    return `${fmtShortDay(i.first)} ${a}${a !== b ? '–' + b : ''}`;
  }

  // Mark the words searched for in a title or summary.
  function marked(text) {
    const words = (el.search.value.match(/[\p{L}\p{N}']+/gu) || []).filter(w => w.length > 1);
    if (!words.length) return esc(text);
    const re = new RegExp(`(${words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'gi');
    return String(text).split(re).map((p, i) => i % 2 ? `<mark>${esc(p)}</mark>` : esc(p)).join('');
  }

  function params() {
    const p = new URLSearchParams({ view, hours: ranges[view], limit: PAGE });
    p.set('system', systemFilter);
    const q = el.search.value.trim();
    if (q) p.set('q', q);
    return p;
  }

  async function loadSystems() {
    let res;
    try { res = await api('GET', '/api/calls/systems'); } catch (_) { return; }
    const others = res.systems.filter(x => x.system !== res.active && x.system);
    const opts = [
      `<option value="@active">${esc(res.active ? `${res.active} (in use)` : 'System in use')}</option>`,
      '<option value="">All systems</option>',
      ...others.map(x => `<option value="${esc(x.system)}">${esc(x.system)}</option>`),
    ];
    if (systemFilter && systemFilter !== '@active' && !others.some(x => x.system === systemFilter)) {
      opts.push(`<option value="${esc(systemFilter)}">${esc(systemFilter)}</option>`);
    }
    el.system.innerHTML = opts.join('');
    el.system.value = systemFilter;
  }

  async function loadCounts() {
    try {
      const c = await api('GET', `/api/incidents/counts?${new URLSearchParams({ system: systemFilter })}`);
      $('inc-n-active').textContent = c.active || '';
      $('inc-n-saved').textContent = c.saved || '';
      $('inc-n-dismissed').textContent = c.dismissed || '';
    } catch (_) {}
  }

  async function load(more = false) {
    if (loading) return;
    loading = true;
    try {
      const p = params();
      if (more) p.set('offset', incidents.length);
      const rows = await api('GET', `/api/incidents?${p}`);
      if (more) {
        const seen = new Set(incidents.map(i => i.id));
        incidents = incidents.concat(rows.filter(i => !seen.has(i.id)));
      } else incidents = rows;
      exhausted = rows.length < PAGE;
      if (open.id !== null) await loadCalls(open.id, false);
      render();
    } catch (e) {
      el.meta.textContent = e.message;
    } finally {
      loading = false;
    }
    loadCounts();
  }

  async function loadCalls(id, draw = true) {
    try { open.calls = (await api('GET', `/api/incidents/${id}`)).calls; } catch (_) { open.calls = []; }
    if (draw) render();
  }

  function playBtn(c) {
    const playing = window.callsPlayer?.playingId() === c.id;
    return c.file
      ? `<button class="tg-action-btn call-play ${playing ? 'active' : ''}" data-act="play" aria-label="Play">${playing ? '❚❚' : '▶'}</button>`
      : '<span class="tg-action-btn call-noaudio" title="No audio saved">–</span>';
  }

  function emptyText() {
    const q = el.search.value.trim();
    if (q) return `No ${view === 'active' ? '' : view + ' '}incidents match “${esc(q)}”${ranges[view] ? ' in this time range' : ''}.`;
    const when = { 24: 'in the last 24 hours', 168: 'in the last 7 days', 720: 'in the last 30 days' }[ranges[view]] || '';
    if (view === 'saved') return `No saved incidents ${when}. Tap ☆ on an incident to keep it, with its calls, for as long as you like.`;
    if (view === 'dismissed') return `No dismissed incidents ${when}. Dismissed incidents wait here until they are deleted by the retention setting.`;
    return aiOn
      ? `No incidents ${when}. They appear as calls come in.`
      : 'No incidents yet. Turn on Claude summaries in Settings › Claude.';
  }

  function render() {
    el.views.forEach(b => b.classList.toggle('active', b.dataset.iview === view));
    el.range.value = String(ranges[view]);
    el.range.classList.toggle('active', view === 'active' ? ranges[view] !== 24 : ranges[view] !== 0);
    el.system.classList.toggle('active', systemFilter !== '@active');
    el.more.hidden = exhausted || !incidents.length;
    if (!incidents.length) {
      el.list.innerHTML = `<li class="call-item-empty">${emptyText()}${!aiOn && view === 'active' && !el.search.value.trim()
        ? ' <button class="calls-view inc-setup" data-act="setup">Open Claude settings</button>' : ''}</li>`;
      el.meta.textContent = '';
      return;
    }
    const nOpen = incidents.filter(i => i.status === 'open').length;
    el.meta.textContent = `${incidents.length}${exhausted ? '' : '+'} INCIDENT${incidents.length === 1 ? '' : 'S'}` +
      (view === 'active' ? ` · ${nOpen} OPEN` : '');
    let html = '', day = '';
    for (const i of incidents) {
      const d = fmtDay(i.last);
      if (d !== day) { day = d; html += `<li class="calls-day">${esc(d)}</li>`; }
      html += itemHtml(i);
    }
    el.list.innerHTML = html;
  }

  function itemHtml(i) {
    const isOpen = open.id === i.id;
    const bits = [span(i), `${i.calls} call${i.calls === 1 ? '' : 's'}`, (i.talkgroups || []).join(', ')]
      .filter(Boolean).join(' · ');
    let detail = '';
    if (isOpen) {
      const list = open.calls;
      const rows = !list ? '<li class="rel-empty">Loading…</li>'
        : !list.length ? '<li class="rel-empty">Its calls have been deleted (retention). The summary is all that is left.</li>'
        : list.map(c => `
          <li class="inc-call" data-cid="${c.id}">
            <span class="rel-time">${fmtTime(c.started)}</span>
            <span class="rel-info"><span class="rel-name">${esc(c.tag || `TG ${c.tgid}`)}</span>
              ${c.summary ? `<span class="rel-text">${esc(c.summary)}</span>` : ''}
              ${c.transcript ? `<span class="rel-bits">“${marked(c.transcript)}”</span>` : ''}</span>
            ${playBtn(c)}
            ${i.dismissed ? '' : '<button class="tg-action-btn" data-act="drop" title="Not part of this incident" aria-label="Remove from incident">✕</button>'}
          </li>`).join('');
      const playable = (list || []).filter(c => c.file).length;
      const ids = (list || []).map(c => c.id).join(',');
      const actions = i.dismissed
        ? `<button class="calls-view" data-act="restore">Restore</button>
           <button class="calls-view inc-danger" data-act="delete">Delete</button>`
        : `<button class="calls-view" data-act="status">${i.status === 'open' ? 'Mark closed' : 'Reopen'}</button>
           <button class="calls-view" data-act="rename">Rename</button>
           <button class="calls-view" data-act="dismiss">Dismiss</button>`;
      detail = `<ul class="inc-calls">${rows}</ul>
        <div class="inc-actions">
          <button class="calls-view" data-act="playall" ${playable ? '' : 'disabled'}>▶ Play all ${playable}</button>
          ${ids ? `<a class="calls-view" href="/api/calls/export?ids=${ids}&format=zip" download>Export</a>` : ''}
          ${actions}
        </div>`;
    }
    const cls = ['tg-item', 'inc-item', i.status === 'closed' ? 'is-closed' : '', isOpen ? 'is-open' : '', i.dismissed ? 'is-dismissed' : '']
      .filter(Boolean).join(' ');
    return `<li class="${cls}" data-iid="${i.id}">
      <div class="inc-head">
        <span class="inc-icon">${KIND_ICON[i.kind] || '📍'}</span>
        <span class="inc-main">
          <button class="inc-title" data-act="toggle" aria-expanded="${isOpen}">${marked(i.title)}</button>
          <span class="inc-badge inc-ai" title="Written by Claude from speech-to-text of radio traffic: anyone on the air can say anything, so check the calls">AI</span>
          ${i.priority !== 'normal' ? `<span class="inc-badge p-${esc(i.priority)}">${esc(i.priority)}</span>` : ''}
          ${i.status === 'closed' ? '<span class="inc-badge">closed</span>' : ''}
          ${i.dismissed ? '<span class="inc-badge">dismissed</span>' : ''}
          <div class="inc-bits">${esc(bits)}</div>
        </span>
        <button class="tg-action-btn call-star inc-save ${i.saved ? 'active' : ''}" data-act="save"
          aria-pressed="${!!i.saved}" aria-label="${i.saved ? 'Saved' : 'Save'}"
          title="${i.saved ? 'Saved: kept, with its calls, until you unsave it' : 'Save: keep it and its calls past the retention limit'}">${i.saved ? '★' : '☆'}</button>
      </div>
      ${i.summary ? `<button class="inc-summary" data-act="toggle">${marked(i.summary)}</button>` : ''}
      ${detail}
    </li>`;
  }

  async function openIncident(id) {
    open.id = id;
    open.calls = null;
    // It may be dismissed, older than the range, or on another system: show it anyway.
    if (!incidents.some(i => i.id === id)) {
      try {
        const inc = await api('GET', `/api/incidents/${id}`);
        open.calls = inc.calls;
        delete inc.calls;
        incidents.unshift(inc);
      } catch (_) {}
    }
    render();
    if (!open.calls) await loadCalls(id);
    el.list.querySelector(`[data-iid="${id}"]`)?.scrollIntoView({ block: 'nearest' });
  }

  // From a call's incident chip on the Calls page.
  window.openIncident = async id => {
    pendingOpen = id;
    window.showPage?.('incidents');
  };
  let pendingOpen = null;

  el.list.addEventListener('click', async e => {
    const btn = e.target.closest('[data-act]');
    if (!btn) return;
    if (btn.dataset.act === 'setup') return window.openSettings?.('claude');
    const item = e.target.closest('.inc-item');
    if (!item) return;
    const id = Number(item.dataset.iid);
    const i = incidents.find(x => x.id === id);
    const act = btn.dataset.act;
    const list = open.calls || [];
    if (act === 'toggle') {
      if (open.id === id) { open.id = null; open.calls = null; return render(); }
      return openIncident(id);
    }
    if (act === 'play') {
      const c = list.find(x => x.id === Number(btn.closest('.inc-call').dataset.cid));
      return c && window.callsPlayer?.play(c, list.slice(list.indexOf(c) + 1));
    }
    if (act === 'playall') {
      const playable = list.filter(c => c.file);
      if (playable.some(c => c.id === window.callsPlayer?.playingId())) return window.callsPlayer.stop();
      const [first, ...rest] = playable;
      return first && window.callsPlayer?.play(first, rest);
    }
    try {
      if (act === 'save') {
        Object.assign(i, await api('PATCH', `/api/incidents/${id}`, { saved: !i.saved }));
        if (view === 'saved' && !i.saved) incidents = incidents.filter(x => x.id !== id);
        render(); loadCounts();
        return;
      }
      if (act === 'drop') {
        const cid = Number(btn.closest('.inc-call').dataset.cid);
        await api('DELETE', `/api/incidents/${id}/calls/${cid}`);
      } else if (act === 'status') {
        await api('PATCH', `/api/incidents/${id}`, { status: i.status === 'open' ? 'closed' : 'open' });
      } else if (act === 'rename') {
        const title = window.prompt('Incident name', i.title);
        if (!title || !title.trim()) return;
        await api('PATCH', `/api/incidents/${id}`, { title: title.trim() });
      } else if (act === 'dismiss' || act === 'restore') {
        await api('PATCH', `/api/incidents/${id}`, { dismissed: act === 'dismiss' });
        if (open.id === id) { open.id = null; open.calls = null; }
      } else if (act === 'delete') {
        if (!confirm(`Delete “${i.title}” for good? Its calls stay in the call log.`)) return;
        await api('DELETE', `/api/incidents/${id}`);
        if (open.id === id) { open.id = null; open.calls = null; }
      } else return;
    } catch (err) { el.meta.textContent = err.message; return; }
    load();
  });

  el.views.forEach(b => b.addEventListener('click', () => {
    if (view === b.dataset.iview) return;
    view = b.dataset.iview;
    open.id = null; open.calls = null;
    load();
  }));
  el.range.addEventListener('change', () => {
    ranges[view] = Number(el.range.value);
    try { localStorage.setItem('squelch.incRanges', JSON.stringify(ranges)); } catch (_) {}
    load();
  });
  el.system.addEventListener('change', () => {
    systemFilter = el.system.value;
    try { localStorage.setItem('squelch.incSystem', systemFilter); } catch (_) {}
    load();
  });
  el.search.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => load(), 250);
  });
  el.more.addEventListener('click', () => load(true));

  window.onPageShown = window.onPageShown || {};
  window.onPageShown.incidents = async () => {
    await loadSystems();
    await load();
    if (pendingOpen !== null) { const id = pendingOpen; pendingOpen = null; openIncident(id); }
  };

  const isShown = () => el.page.classList.contains('active');
  // Claude made or changed incidents (WebSocket → calls.js → here).
  window.onIncidentsChanged = () => {
    el.nav.hidden = false;
    if (isShown() && !loading) load();
  };
  // Playback started or stopped: redraw the ▶ buttons.
  window.onCallPlayback = () => { if (isShown() && open.id !== null) render(); };

  // The tab shows once Claude is on or has made incidents (settings.js → here).
  window.onAiChanged = s => {
    aiOn = !!s.enabled;
    if (s.enabled || s.month_requests) el.nav.hidden = false;
  };
  api('GET', '/api/incidents/counts?system=').then(c => { if (c.total) el.nav.hidden = false; }).catch(() => {});
})();
