'use strict';

// ── Incidents board: what the calls were about, from Claude ──────────────────
// Columns: Open (live), ★ Saved (closed and kept), Closed, and the Archive
// (dismissed). Wide screens show the columns side by side; phones show one at
// a time under tabs. Tap a card for its detail panel (calls, editing, notes,
// merge); swipe a card on a touch screen for quick actions; Select mode acts
// on several at once. Playback goes through the Calls page's player
// (window.callsPlayer, calls.js).
(() => {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const PAGE = 50;
  const COLS = ['open', 'saved', 'closed', 'dismissed'];
  const KINDS = ['fire', 'medical', 'police', 'traffic', 'rescue', 'hazmat', 'weather', 'service', 'other'];
  const KIND_ICON = { fire: '🔥', medical: '🚑', police: '🚓', traffic: '🚗', rescue: '🛟',
                      hazmat: '☣️', weather: '🌩️', service: '🛠️', other: '📍' };
  const KIND_NAME = k => k[0].toUpperCase() + k.slice(1);
  const LIVE_SECS = 600;          // an open incident with a call this recent is "live"

  const el = {
    page: $('page-incidents'), nav: $('nav-incidents'), badge: $('nav-inc-badge'),
    search: $('inc-search'), system: $('inc-system'), range: $('inc-range'), kind: $('inc-kind'),
    tg: $('inc-tg'), sort: $('inc-sort'), high: $('inc-high'), clear: $('inc-clear'), select: $('inc-select'),
    board: $('inc-board'), tabs: [...document.querySelectorAll('#inc-tabs [data-col]')], empty: $('inc-empty'),
    bulk: $('inc-bulk'), bulkN: $('inc-bulk-n'), bulkActs: $('inc-bulk-acts'),
    sheet: $('inc-sheet'), panel: $('inc-sheet-panel'),
  };

  async function api(method, url, body) {
    const r = await fetch(url, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${r.status})`);
    return data;
  }

  // ── State ──
  const f = { q: '', system: '@active', hours: 168, kind: '', tgid: '', high: false, sort: 'recent' };
  const cols = Object.fromEntries(COLS.map(c => [c, { rows: [], exhausted: true }]));
  let tab = 'open';                 // the column a phone shows
  let showArchive = false;          // wide screens: Archive in place of Closed
  let selecting = false;
  const selected = new Set();
  let counts = {};
  let aiOn = false;
  let loadSeq = 0;
  let searchTimer = null;
  let seenBefore = 0;               // incidents made after this are "new" (since your last visit)
  const detail = { id: null, inc: null, calls: null, editing: false, newestFirst: false, picker: null };

  try {
    Object.assign(f, JSON.parse(localStorage.getItem('squelch.incFilters') || '{}'));
    f.q = '';
    tab = localStorage.getItem('squelch.incTab') || 'open';
    if (!COLS.includes(tab)) tab = 'open';
    seenBefore = Number(localStorage.getItem('squelch.incSeen')) || 0;
  } catch (_) {}
  const saveFilters = () => {
    try { localStorage.setItem('squelch.incFilters', JSON.stringify({ ...f, q: '' })); } catch (_) {}
  };

  const fmtTime = t => new Date(t * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' });
  const fmtClock = t => new Date(t * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  const sameDay = (a, b) => new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();
  function fmtDay(t) {
    const now = Date.now() / 1000;
    if (sameDay(t, now)) return 'Today';
    if (sameDay(t, now - 86400)) return 'Yesterday';
    return new Date(t * 1000).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
  }
  function span(i) {
    const a = fmtClock(i.first), b = fmtClock(i.last);
    return `${fmtDay(i.first)} ${a}${a !== b ? '–' + b : ''}`;
  }
  const isLive = i => i.status === 'open' && !i.dismissed && Date.now() / 1000 - i.last < LIVE_SECS;
  const isNew = i => seenBefore && i.created > seenBefore && !i.dismissed;
  const colOf = i => i.dismissed ? 'dismissed' : i.status === 'open' ? 'open' : i.saved ? 'saved' : 'closed';
  const allRows = () => COLS.flatMap(c => cols[c].rows);
  const findInc = id => allRows().find(i => i.id === id) || (detail.inc?.id === id ? detail.inc : null);

  // Mark the words searched for.
  function marked(text) {
    const words = (f.q.match(/[\p{L}\p{N}']+/gu) || []).filter(w => w.length > 1);
    if (!words.length) return esc(text);
    const re = new RegExp(`(${words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'gi');
    return String(text).split(re).map((p, i) => i % 2 ? `<mark>${esc(p)}</mark>` : esc(p)).join('');
  }

  function params(col, extra = {}) {
    const p = new URLSearchParams({ system: f.system, sort: f.sort, ...extra });
    if (col) {
      p.set('view', col);
      p.set('hours', col === 'closed' || col === 'dismissed' ? f.hours : 0);
    } else p.set('hours', f.hours);
    if (f.q.trim()) p.set('q', f.q.trim());
    if (f.kind) p.set('kind', f.kind);
    if (f.tgid !== '') p.set('tgid', f.tgid);
    if (f.high) p.set('priority', 'high');
    return p;
  }
  const filtered = () => !!(f.q.trim() || f.kind || f.tgid !== '' || f.high);

  // ── Loading ──
  async function loadSystems() {
    let res;
    try { res = await api('GET', '/api/calls/systems'); } catch (_) { return; }
    const others = res.systems.filter(x => x.system !== res.active && x.system);
    const opts = [
      `<option value="@active">${esc(res.active ? `${res.active} (in use)` : 'System in use')}</option>`,
      '<option value="">All systems</option>',
      ...others.map(x => `<option value="${esc(x.system)}">${esc(x.system)}</option>`),
    ];
    if (f.system && f.system !== '@active' && !others.some(x => x.system === f.system)) {
      opts.push(`<option value="${esc(f.system)}">${esc(f.system)}</option>`);
    }
    el.system.innerHTML = opts.join('');
    el.system.value = f.system;
  }

  async function loadFacets() {
    let res;
    try { res = await api('GET', `/api/incidents/facets?${new URLSearchParams({ system: f.system })}`); } catch (_) { return; }
    const kinds = res.kinds.map(k => k.kind);
    if (f.kind && !kinds.includes(f.kind)) kinds.push(f.kind);
    el.kind.innerHTML = '<option value="">All kinds</option>' + kinds.map(k => {
      const n = res.kinds.find(x => x.kind === k)?.n;
      return `<option value="${esc(k)}">${KIND_ICON[k] || '📍'} ${esc(KIND_NAME(k))}${n ? ` (${n})` : ''}</option>`;
    }).join('');
    el.kind.value = f.kind;
    const tgs = res.talkgroups;
    el.tg.innerHTML = '<option value="">All talkgroups</option>' + tgs.map(t =>
      `<option value="${t.tgid}">${esc(t.tag || `TG ${t.tgid}`)} (${t.n})</option>`).join('') +
      (f.tgid !== '' && !tgs.some(t => String(t.tgid) === String(f.tgid)) ? `<option value="${esc(f.tgid)}">TG ${esc(f.tgid)}</option>` : '');
    el.tg.value = String(f.tgid);
  }

  async function loadCounts() {
    try {
      counts = await api('GET', `/api/incidents/counts?${params(null)}`);
    } catch (_) { return; }
    for (const c of COLS) {
      const n = counts[c] || 0;
      $(`inc-n-${c}`).textContent = n || '';
      $(`inc-t-${c}`).textContent = n || '';
    }
    $('inc-n-arch2').textContent = counts.dismissed || '';
  }

  // Every page, first or "Load more", belongs to the load it started in:
  // if the filters changed (or the board reloaded) meanwhile, it's dropped,
  // so rows from the old filters never land under the new ones.
  async function loadCol(col, more = false) {
    const seq = loadSeq;
    const st = cols[col];
    const p = params(col, { limit: PAGE });
    if (more) p.set('offset', st.rows.length);
    const rows = await api('GET', `/api/incidents?${p}`);
    if (seq !== loadSeq) return false;
    if (more) {
      const seen = new Set(st.rows.map(i => i.id));
      st.rows = st.rows.concat(rows.filter(i => !seen.has(i.id)));
    } else st.rows = rows;
    st.exhausted = rows.length < PAGE;
    return true;
  }

  async function load() {
    const seq = ++loadSeq;
    try {
      await Promise.all([...COLS.map(c => loadCol(c)), loadCounts()]);
    } catch (e) {
      el.empty.hidden = false;
      el.empty.textContent = e.message;
      return;
    }
    if (seq !== loadSeq) return;
    for (const id of [...selected]) if (!findInc(id)) selected.delete(id);
    render();
  }

  // The tab's badge: incidents made since you last looked at the board.
  async function refreshBadge() {
    if (isShown() || !seenBefore) { el.badge.hidden = true; return; }
    try {
      const c = await api('GET', `/api/incidents/counts?${new URLSearchParams({ system: '', new_since: seenBefore })}`);
      el.badge.textContent = c.new > 99 ? '99+' : c.new;
      el.badge.hidden = !c.new;
    } catch (_) {}
  }

  // ── Board ──
  function cardHtml(i, col) {
    const sel = selected.has(i.id);
    const tgs = (i.talkgroups || []);
    const meta = [isLive(i) ? '<span class="inc-live">● LIVE</span>' : '', esc(span(i)),
                  `${i.calls} call${i.calls === 1 ? '' : 's'}`,
                  tgs.length ? esc(tgs.slice(0, 2).join(', ') + (tgs.length > 2 ? ` +${tgs.length - 2}` : '')) : '']
      .filter(Boolean).join(' · ');
    const swipe = col === 'dismissed'
      ? '<button data-sw="restore">Restore</button><button data-sw="delete" class="sw-danger">Delete</button>'
      : `<button data-sw="save" class="sw-save">${i.saved ? '☆ Unsave' : '★ Save'}</button>
         <button data-sw="status">${i.status === 'open' ? 'Close' : 'Reopen'}</button>
         <button data-sw="dismiss" class="sw-arch">Archive</button>`;
    const cls = ['inc-card', `p-${i.priority}`, sel ? 'is-sel' : '', detail.id === i.id ? 'is-current' : '',
                 i.status === 'closed' ? 'is-closed' : ''].filter(Boolean).join(' ');
    return `<li class="${cls}" data-iid="${i.id}">
      <div class="inc-swipe" aria-hidden="true">${swipe}</div>
      <div class="inc-card-body" role="button" tabindex="0" aria-label="${esc(i.title)}">
        ${selecting ? `<span class="inc-check ${sel ? 'on' : ''}" aria-hidden="true"></span>` : ''}
        <span class="inc-card-icon">${KIND_ICON[i.kind] || '📍'}</span>
        <span class="inc-card-main">
          <span class="inc-card-title">${isNew(i) ? '<span class="inc-new" title="New since you last looked"></span>' : ''}${marked(i.title)}</span>
          <span class="inc-card-meta">${meta}</span>
          ${i.summary ? `<span class="inc-card-sum">${marked(i.summary)}</span>` : ''}
        </span>
        <span class="inc-card-side">
          ${i.saved ? '<span class="inc-star" title="Saved">★</span>' : ''}
          ${i.priority !== 'normal' ? `<span class="inc-badge p-${esc(i.priority)}">${esc(i.priority)}</span>` : ''}
          ${i.notes ? '<span class="inc-has-notes" title="Has notes">📝</span>' : ''}
        </span>
      </div>
    </li>`;
  }

  function emptyColText(col) {
    if (filtered()) return 'Nothing here matches.';
    return {
      open: aiOn ? 'Nothing open. Incidents appear here as calls come in.' : 'Claude summaries are off.',
      saved: 'Saved incidents stay, with their calls, until you unsave them. Swipe a card or open it to save it.',
      closed: 'Nothing closed in this time range.',
      dismissed: 'Archived incidents wait here until the retention setting deletes them.',
    }[col];
  }

  function render() {
    el.board.dataset.tab = tab;
    el.board.classList.toggle('show-archive', showArchive);
    el.board.classList.toggle('selecting', selecting);
    el.tabs.forEach(b => b.classList.toggle('active', b.dataset.col === tab));
    el.select.classList.toggle('active', selecting);
    el.select.setAttribute('aria-pressed', String(selecting));
    el.select.textContent = selecting ? 'Done' : 'Select';
    el.high.classList.toggle('active', f.high);
    el.high.setAttribute('aria-pressed', String(f.high));
    el.kind.classList.toggle('active', !!f.kind);
    el.tg.classList.toggle('active', f.tgid !== '');
    el.system.classList.toggle('active', f.system !== '@active');
    el.range.classList.toggle('active', Number(f.hours) !== 168);
    el.sort.classList.toggle('active', f.sort !== 'recent');
    el.clear.hidden = !filtered();
    el.empty.hidden = true;

    if (!counts.total && !filtered()) {
      el.empty.hidden = false;
      el.empty.innerHTML = aiOn
        ? 'No incidents yet. They appear as Claude summarizes calls.'
        : 'No incidents yet. Turn on Claude summaries to group calls into incidents. <button class="calls-view inc-setup" data-act="setup">Open Claude settings</button>';
    }
    for (const c of COLS) {
      const st = cols[c];
      const list = $(`inc-cards-${c}`);
      list.innerHTML = st.rows.length
        ? st.rows.map(i => cardHtml(i, c)).join('')
        : `<li class="inc-col-empty">${emptyColText(c)}${c === 'open' && !aiOn && !filtered()
            ? ' <button class="inc-link" data-act="setup">Turn them on</button>' : ''}</li>`;
      el.board.querySelector(`[data-more="${c}"]`).hidden = st.exhausted || !st.rows.length;
    }
    el.board.querySelector('[data-colact="archive-all"]').hidden = !cols.closed.rows.length;
    renderBulk();
  }

  // ── Select mode ──
  function renderBulk() {
    el.bulk.hidden = !selecting;
    if (!selecting) return;
    const rows = [...selected].map(findInc).filter(Boolean);
    el.bulkN.textContent = rows.length ? `${rows.length} selected` : 'Tap cards to select';
    const any = p => rows.some(p);
    const b = (act, label, cls = '') => `<button class="calls-view ${cls}" data-bulk="${act}">${label}</button>`;
    el.bulkActs.innerHTML = !rows.length ? '' : [
      any(i => !i.dismissed) ? (rows.every(i => i.saved) ? b('unsave', '☆ Unsave') : b('save', '★ Save')) : '',
      any(i => !i.dismissed && i.status === 'open') ? b('close', 'Close') : '',
      any(i => !i.dismissed && i.status === 'closed') ? b('reopen', 'Reopen') : '',
      rows.length > 1 ? b('merge', 'Merge') : '',
      any(i => !i.dismissed) ? b('dismiss', 'Archive', 'inc-tint') : '',
      any(i => i.dismissed) ? b('restore', 'Restore') : '',
      any(i => i.dismissed) ? b('delete', 'Delete', 'inc-danger') : '',
    ].join('');
  }

  function setSelecting(on) {
    selecting = on;
    selected.clear();
    render();
  }

  async function bulk(action) {
    const ids = [...selected];
    if (!ids.length) return;
    try {
      if (action === 'merge') {
        const rows = ids.map(findInc).filter(Boolean).sort((a, b) => a.first - b.first);
        if (!confirm(`Merge ${rows.length} incidents into “${rows[0].title}”? Their calls and notes move into it.`)) return;
        await api('POST', '/api/incidents/merge', { into: rows[0].id, ids: rows.slice(1).map(i => i.id) });
      } else {
        if (action === 'delete' && !confirm(`Delete ${ids.length} incident${ids.length === 1 ? '' : 's'} for good? Their calls stay in the call log.`)) return;
        await api('POST', '/api/incidents/bulk', { ids, action });
      }
    } catch (e) { return toast(e.message); }
    selected.clear();
    load();
  }

  // A one-line note at the bottom of the board (errors, undo-less confirmations).
  let toastTimer = null;
  function toast(msg) {
    el.bulk.hidden = false;
    el.bulkN.textContent = msg;
    el.bulkActs.innerHTML = '';
    clearTimeout(toastTimer);
    toastTimer = setTimeout(renderBulk, 3500);
  }

  // ── One incident's actions (cards, swipes, detail panel) ──
  async function act(id, action) {
    const i = findInc(id);
    if (!i) return;
    let body;
    if (action === 'save') body = { saved: !i.saved };
    else if (action === 'status') body = { status: i.status === 'open' ? 'closed' : 'open' };
    else if (action === 'dismiss') body = { dismissed: true };
    else if (action === 'restore') body = { dismissed: false };
    try {
      if (action === 'delete') {
        if (!confirm(`Delete “${i.title}” for good? Its calls stay in the call log.`)) return false;
        await api('DELETE', `/api/incidents/${id}`);
        if (detail.id === id) closeSheet();
      } else if (body) {
        const r = await api('PATCH', `/api/incidents/${id}`, body);
        if (detail.id === id) { Object.assign(detail.inc, r); renderSheet(); }
      }
    } catch (e) { toast(e.message); return false; }
    load();
    return true;
  }

  // ── Swipe a card (touch) ──
  let drag = null;
  function closeSwipes(except) {
    el.board.querySelectorAll('.inc-card.swiped').forEach(c => {
      if (c !== except) { c.classList.remove('swiped'); c.querySelector('.inc-card-body').style.transform = ''; }
    });
  }
  el.board.addEventListener('pointerdown', e => {
    const body = e.target.closest('.inc-card-body');
    if (!body || e.pointerType === 'mouse' || selecting) return;
    drag = { body, card: body.parentElement, x: e.clientX, y: e.clientY, dx: 0, moving: false };
  });
  el.board.addEventListener('pointermove', e => {
    if (!drag) return;
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (!drag.moving) {
      if (Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) { drag = null; return; }
      if (Math.abs(dx) < 10) return;
      drag.moving = true;
      drag.width = drag.card.querySelector('.inc-swipe').offsetWidth;
      drag.base = drag.card.classList.contains('swiped') ? -drag.width : 0;
      closeSwipes(drag.card);
      drag.body.style.transition = 'none';
    }
    drag.dx = Math.max(-drag.width - 30, Math.min(0, drag.base + dx));
    drag.body.style.transform = `translateX(${drag.dx}px)`;
  });
  const endDrag = () => {
    if (!drag) return;
    const d = drag;
    drag = null;
    d.body.style.transition = '';
    if (!d.moving) return;
    const open = d.dx < -d.width / 2;
    d.card.classList.toggle('swiped', open);
    d.body.style.transform = open ? `translateX(${-d.width}px)` : '';
    d.card.dataset.justSwiped = '1';
    setTimeout(() => delete d.card.dataset.justSwiped, 50);
  };
  el.board.addEventListener('pointerup', endDrag);
  el.board.addEventListener('pointercancel', endDrag);

  // ── Board clicks ──
  el.page.addEventListener('click', e => {
    if (e.target.closest('[data-act="setup"]')) return window.openSettings?.('claude');
  });
  el.board.addEventListener('click', async e => {
    const more = e.target.closest('[data-more]');
    if (more) {
      let fresh;
      try { fresh = await loadCol(more.dataset.more, true); } catch (err) { return toast(err.message); }
      return fresh ? render() : undefined;
    }
    const colAct = e.target.closest('[data-colact]')?.dataset.colact;
    if (colAct === 'show-archive' || colAct === 'hide-archive') {
      showArchive = colAct === 'show-archive';
      return render();
    }
    if (colAct === 'archive-all') {
      const n = counts.closed || cols.closed.rows.length;
      if (!confirm(`Archive all ${n} closed incident${n === 1 ? '' : 's'}${filtered() ? ' that match the filters' : ''}? Saved ones stay.`)) return;
      try {
        await api('POST', '/api/incidents/bulk', { action: 'dismiss', filter: {
          view: 'closed', system: f.system, hours: Number(f.hours), q: f.q.trim(), kind: f.kind,
          priority: f.high ? 'high' : '', tgid: f.tgid === '' ? null : Number(f.tgid) } });
      } catch (err) { return toast(err.message); }
      return load();
    }
    const card = e.target.closest('.inc-card');
    if (!card) return;
    const id = Number(card.dataset.iid);
    const sw = e.target.closest('[data-sw]');
    if (sw) {
      closeSwipes();
      return act(id, sw.dataset.sw);
    }
    if (card.dataset.justSwiped) return;
    if (card.classList.contains('swiped')) return closeSwipes();
    if (selecting) {
      selected.has(id) ? selected.delete(id) : selected.add(id);
      card.classList.toggle('is-sel', selected.has(id));
      card.querySelector('.inc-check')?.classList.toggle('on', selected.has(id));
      return renderBulk();
    }
    openIncident(id);
  });
  el.board.addEventListener('keydown', e => {
    if ((e.key === 'Enter' || e.key === ' ') && e.target.classList.contains('inc-card-body')) {
      e.preventDefault();
      e.target.click();
    }
  });
  el.bulk.addEventListener('click', e => {
    const b = e.target.closest('[data-bulk]');
    if (b) bulk(b.dataset.bulk);
  });

  // ── Detail panel ──
  async function openIncident(id) {
    detail.id = id;
    detail.inc = findInc(id);
    detail.calls = null;
    detail.editing = false;
    detail.picker = null;
    el.sheet.hidden = false;
    document.body.classList.add('inc-sheet-open');
    renderSheet();
    el.board.querySelectorAll('.inc-card.is-current').forEach(c => c.classList.remove('is-current'));
    el.board.querySelector(`.inc-card[data-iid="${id}"]`)?.classList.add('is-current');
    await loadDetail();
    el.panel.focus?.();
  }

  async function loadDetail() {
    const id = detail.id;
    try {
      const inc = await api('GET', `/api/incidents/${id}`);
      if (detail.id !== id) return;
      detail.calls = inc.calls;
      delete inc.calls;
      detail.inc = inc;
    } catch (e) {
      if (detail.id !== id) return;
      detail.calls = [];
      if (!detail.inc) { closeSheet(); return toast(e.message); }
    }
    renderSheet();
  }

  function closeSheet() {
    detail.id = null;
    detail.inc = null;
    detail.calls = null;
    el.sheet.hidden = true;
    document.body.classList.remove('inc-sheet-open');
    el.board.querySelectorAll('.inc-card.is-current').forEach(c => c.classList.remove('is-current'));
  }

  function playBtn(c) {
    const playing = window.callsPlayer?.playingId() === c.id;
    return c.file
      ? `<button class="inc-play ${playing ? 'active' : ''}" data-d="play" aria-label="${playing ? 'Pause' : 'Play'}">${playing ? '❚❚' : '▶'}</button>`
      : '<span class="inc-play inc-noaudio" title="No audio saved">–</span>';
  }

  const opt = (v, label, cur) => `<option value="${esc(v)}" ${v === cur ? 'selected' : ''}>${esc(label)}</option>`;

  function renderSheet() {
    const i = detail.inc;
    if (!i) { el.panel.innerHTML = '<div class="inc-d-loading">Loading…</div>'; return; }
    const list = detail.calls;
    const ordered = list ? (detail.newestFirst ? [...list].reverse() : list) : null;
    const playable = (list || []).filter(c => c.file);
    const ids = (list || []).map(c => c.id).join(',');
    const tgs = new Set((list || []).map(c => c.tag || `TG ${c.tgid}`)).size;
    const meta = [isLive(i) ? '<span class="inc-live">● LIVE</span>' : '', esc(span(i)),
                  list ? `${list.length} call${list.length === 1 ? '' : 's'}` : '', tgs ? `${tgs} talkgroup${tgs === 1 ? '' : 's'}` : '',
                  '<span class="inc-badge inc-ai" title="Written by Claude from speech-to-text of radio traffic: anyone on the air can say anything, so check the calls">AI</span>']
      .filter(Boolean).join(' · ');
    const head = detail.editing
      ? `<input class="inc-d-input" id="inc-d-title" maxlength="200" value="${esc(i.title)}" aria-label="Title">
         <textarea class="inc-d-input" id="inc-d-summary" rows="3" maxlength="1000" aria-label="Summary">${esc(i.summary)}</textarea>
         <div class="inc-d-acts"><button class="calls-view active" data-d="save-edit">Save</button><button class="calls-view" data-d="cancel-edit">Cancel</button></div>`
      : `<h2 class="inc-d-title">${KIND_ICON[i.kind] || '📍'} ${marked(i.title)}</h2>
         <div class="inc-d-meta">${meta}</div>`;
    const dis = !!i.dismissed;
    const fields = `<div class="inc-d-fields">
        <label>Status <select class="inc-fsel" data-field="status" ${dis ? 'disabled' : ''}>${opt('open', 'Open', i.status)}${opt('closed', 'Closed', i.status)}</select></label>
        <label>Priority <select class="inc-fsel p-${esc(i.priority)}" data-field="priority">${opt('high', 'High', i.priority)}${opt('normal', 'Normal', i.priority)}${opt('low', 'Low', i.priority)}</select></label>
        <label>Kind <select class="inc-fsel" data-field="kind">${KINDS.map(k => opt(k, `${KIND_ICON[k]} ${KIND_NAME(k)}`, i.kind)).join('')}</select></label>
      </div>`;
    const actions = `<div class="inc-d-acts">
        <button class="calls-view inc-primary" data-d="playall" ${playable.length ? '' : 'disabled'}>${playable.some(c => c.id === window.callsPlayer?.playingId()) ? '■ Stop' : `▶ Play all ${playable.length}`}</button>
        ${dis ? `<button class="calls-view" data-d="restore">Restore</button><button class="calls-view inc-danger" data-d="delete">Delete</button>`
              : `<button class="calls-view ${i.saved ? 'active' : ''}" data-d="save">${i.saved ? '★ Saved' : '☆ Save'}</button>
                 <button class="calls-view" data-d="status">${i.status === 'open' ? 'Close' : 'Reopen'}</button>
                 <button class="calls-view" data-d="dismiss">Archive</button>`}
        <button class="calls-view" data-d="edit">Edit</button>
        <button class="calls-view" data-d="merge">Merge…</button>
        ${ids ? `<a class="calls-view" href="/api/calls/export?ids=${ids}&format=zip" download>Export</a>` : ''}
      </div>`;
    const picker = detail.picker ? pickerHtml() : '';
    const rows = !ordered ? '<li class="rel-empty">Loading calls…</li>'
      : !ordered.length ? '<li class="rel-empty">Its calls have been deleted (retention). The summary is all that is left.</li>'
      : ordered.map(c => `
        <li class="inc-d-call" data-cid="${c.id}">
          <span class="inc-d-time">${fmtTime(c.started)}${sameDay(c.started, i.first) ? '' : `<br>${esc(fmtDay(c.started))}`}</span>
          <span class="inc-d-info"><span class="inc-d-tg">${esc(c.tag || `TG ${c.tgid}`)}</span>
            ${c.summary ? `<span class="inc-d-sum">${esc(c.summary)}</span>` : ''}
            ${c.transcript ? `<span class="inc-d-said">“${marked(c.transcript)}”</span>` : ''}</span>
          ${playBtn(c)}
          ${dis ? '' : `<button class="inc-play inc-more-btn" data-d="call-menu" aria-label="Move or remove this call">⋯</button>`}
          ${detail.picker?.call === c.id ? callMenuHtml(c) : ''}
        </li>`).join('');
    el.panel.innerHTML = `
      <div class="inc-d-head">
        <button class="inc-link inc-d-close" data-d="close">‹ Board</button>
        ${head}
        ${detail.editing ? '' : fields}
        ${detail.editing || !i.summary ? '' : `<p class="inc-d-summary">${marked(i.summary)}</p>`}
        ${detail.editing ? '' : actions}
        ${picker}
      </div>
      <div class="inc-d-body">
        <label class="inc-d-notes-label" for="inc-d-notes">Your notes <span>(never sent to Claude)</span></label>
        <textarea id="inc-d-notes" class="inc-d-notes" rows="2" maxlength="4000" placeholder="Add a note…">${esc(i.notes || '')}</textarea>
        <div class="inc-d-tl-head"><span>CALLS · ${detail.newestFirst ? 'NEWEST' : 'OLDEST'} FIRST</span>
          <button class="inc-link" data-d="order">${detail.newestFirst ? 'Oldest first' : 'Newest first'}</button></div>
        <ul class="inc-d-calls">${rows}</ul>
      </div>`;
  }

  // Other incidents to merge with or move a call to: recent, not archived.
  async function pickerChoices() {
    const p = new URLSearchParams({ system: '', view: 'active', hours: 72, limit: 100 });
    const rows = await api('GET', `/api/incidents?${p}`);
    return rows.filter(r => r.id !== detail.id);
  }
  function choiceOpts(rows) {
    return rows.map(r => `<option value="${r.id}">${KIND_ICON[r.kind] || '📍'} ${esc(r.title)} · ${esc(span(r))}</option>`).join('');
  }
  function pickerHtml() {
    const p = detail.picker;
    if (p.call) return '';
    if (!p.rows) return '<div class="inc-d-picker">Loading…</div>';
    if (!p.rows.length) return '<div class="inc-d-picker">No other incidents from the last 3 days to merge with. <button class="inc-link" data-d="picker-cancel">OK</button></div>';
    return `<div class="inc-d-picker"><label>Merge into this incident:
        <select class="inc-fsel" id="inc-d-pick">${choiceOpts(p.rows)}</select></label>
        <button class="calls-view active" data-d="merge-go">Merge</button><button class="calls-view" data-d="picker-cancel">Cancel</button></div>`;
  }
  function callMenuHtml() {
    const p = detail.picker;
    return `<div class="inc-d-callmenu">
      ${!p.rows ? 'Loading…' : p.rows.length ? `<select class="inc-fsel" id="inc-d-pick" aria-label="Move to">${choiceOpts(p.rows)}</select>
        <button class="calls-view active" data-d="move-go">Move</button>` : '<span>No other recent incidents.</span>'}
      <button class="calls-view inc-danger" data-d="drop">Remove</button>
      <button class="calls-view" data-d="picker-cancel">Cancel</button></div>`;
  }

  el.panel.addEventListener('click', async e => {
    const b = e.target.closest('[data-d]');
    if (!b) return;
    const d = b.dataset.d;
    const i = detail.inc;
    const list = detail.calls || [];
    const callId = Number(b.closest('.inc-d-call')?.dataset.cid);
    if (d === 'close') return closeSheet();
    if (d === 'order') { detail.newestFirst = !detail.newestFirst; return renderSheet(); }
    if (d === 'play') {
      const c = list.find(x => x.id === callId);
      return c && window.callsPlayer?.play(c, list.slice(list.indexOf(c) + 1));
    }
    if (d === 'playall') {
      if (list.some(c => c.file && c.id === window.callsPlayer?.playingId())) return window.callsPlayer.stop();
      const [first, ...rest] = list.filter(c => c.file);
      return first && window.callsPlayer?.play(first, rest);
    }
    if (d === 'edit') { detail.editing = true; renderSheet(); return $('inc-d-title')?.focus(); }
    if (d === 'cancel-edit') { detail.editing = false; return renderSheet(); }
    if (d === 'picker-cancel') { detail.picker = null; return renderSheet(); }
    if (d === 'merge' || d === 'call-menu') {
      if (d === 'call-menu' && detail.picker?.call === callId) { detail.picker = null; return renderSheet(); }
      detail.picker = { call: d === 'call-menu' ? callId : null, rows: null };
      renderSheet();
      const want = detail.picker;
      try { want.rows = await pickerChoices(); } catch (err) { detail.picker = null; toast(err.message); }
      if (detail.picker === want) renderSheet();
      return;
    }
    try {
      if (d === 'save-edit') {
        const title = $('inc-d-title').value.trim();
        if (!title) return $('inc-d-title').focus();
        const summary = $('inc-d-summary').value.trim();
        const body = {};
        if (title !== i.title) body.title = title;
        if (summary !== (i.summary || '')) body.summary = summary;
        const r = Object.keys(body).length ? await api('PATCH', `/api/incidents/${i.id}`, body) : {};
        Object.assign(detail.inc, r);
        detail.editing = false;
      } else if (d === 'merge-go') {
        const other = Number($('inc-d-pick').value);
        const name = detail.picker.rows.find(r => r.id === other)?.title || 'that incident';
        if (!confirm(`Merge “${name}” into this one? Its calls and notes move here and it goes away.`)) return;
        await api('POST', '/api/incidents/merge', { into: i.id, ids: [other] });
        detail.picker = null;
        await loadDetail();
      } else if (d === 'move-go') {
        await api('POST', `/api/incidents/${i.id}/calls/${detail.picker.call}/move`, { to: Number($('inc-d-pick').value) });
        detail.picker = null;
        await loadDetail();
      } else if (d === 'drop') {
        await api('DELETE', `/api/incidents/${i.id}/calls/${detail.picker.call}`);
        detail.picker = null;
        await loadDetail();
      } else {
        await act(i.id, d);         // save, status, dismiss, restore, delete
        return;
      }
    } catch (err) { return toast(err.message); }
    renderSheet();
    load();
  });

  el.panel.addEventListener('change', async e => {
    const field = e.target.dataset.field;
    if (!field || !detail.inc) return;
    try {
      Object.assign(detail.inc, await api('PATCH', `/api/incidents/${detail.inc.id}`, { [field]: e.target.value }));
    } catch (err) { toast(err.message); }
    renderSheet();
    load();
  });

  // Notes save as you type (after a pause) and when you leave the box.
  let notesTimer = null;
  async function saveNotes() {
    clearTimeout(notesTimer);
    const box = $('inc-d-notes');
    if (!box || !detail.inc || box.value === (detail.inc.notes || '')) return;
    const id = detail.inc.id, notes = box.value;
    try {
      await api('PATCH', `/api/incidents/${id}`, { notes });
      if (detail.inc?.id === id) detail.inc.notes = notes;
      const row = allRows().find(r => r.id === id);
      if (row && !!row.notes !== !!notes) { row.notes = notes; render(); }
    } catch (err) { toast(err.message); }
  }
  el.panel.addEventListener('input', e => {
    if (e.target.id !== 'inc-d-notes') return;
    clearTimeout(notesTimer);
    notesTimer = setTimeout(saveNotes, 800);
  });
  el.panel.addEventListener('focusout', e => { if (e.target.id === 'inc-d-notes') saveNotes(); });
  el.sheet.addEventListener('click', e => { if (e.target.dataset.act === 'close-sheet') { saveNotes(); closeSheet(); } });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !el.sheet.hidden && isShown()) { saveNotes(); closeSheet(); }
  });

  // ── Filters and tabs ──
  el.tabs.forEach(b => b.addEventListener('click', () => {
    tab = b.dataset.col;
    try { localStorage.setItem('squelch.incTab', tab); } catch (_) {}
    render();
    el.board.scrollTop = 0;
  }));
  const changed = () => { saveFilters(); load(); };
  el.system.addEventListener('change', () => { f.system = el.system.value; loadFacets(); changed(); });
  el.range.addEventListener('change', () => { f.hours = Number(el.range.value); changed(); });
  el.kind.addEventListener('change', () => { f.kind = el.kind.value; changed(); });
  el.tg.addEventListener('change', () => { f.tgid = el.tg.value; changed(); });
  el.sort.addEventListener('change', () => { f.sort = el.sort.value; changed(); });
  el.high.addEventListener('click', () => { f.high = !f.high; changed(); });
  el.clear.addEventListener('click', () => {
    Object.assign(f, { q: '', kind: '', tgid: '', high: false });
    el.search.value = ''; el.kind.value = ''; el.tg.value = '';
    changed();
  });
  el.select.addEventListener('click', () => setSelecting(!selecting));
  el.search.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { f.q = el.search.value; load(); }, 250);
  });
  el.range.value = String(f.hours);
  el.sort.value = f.sort;

  // ── Page life ──
  const isShown = () => el.page.classList.contains('active');
  let shownAt = 0;

  // From a call's incident chip on the Calls page.
  let pendingOpen = null;
  window.openIncident = id => {
    pendingOpen = id;
    window.showPage?.('incidents');
  };

  window.onPageShown = window.onPageShown || {};
  window.onPageShown.incidents = async () => {
    // "New" marks what came in since your previous visit; this visit counts as seen.
    shownAt = Date.now() / 1000;
    el.badge.hidden = true;
    await loadSystems();
    loadFacets();
    await load();
    try { localStorage.setItem('squelch.incSeen', String(shownAt)); } catch (_) {}
    if (pendingOpen !== null) { const id = pendingOpen; pendingOpen = null; openIncident(id); }
  };
  // Leaving the board: what you saw stops being new.
  document.querySelectorAll('.nav-tab').forEach(t => t.addEventListener('click', () => {
    if (t.dataset.page !== 'incidents' && shownAt) {
      seenBefore = shownAt;
      shownAt = 0;
      if (!el.sheet.hidden) { saveNotes(); closeSheet(); }
    }
  }));

  // Claude made or changed incidents (WebSocket → calls.js → here).
  let changeTimer = null;
  window.onIncidentsChanged = () => {
    el.nav.hidden = false;
    clearTimeout(changeTimer);
    changeTimer = setTimeout(() => {
      if (!isShown()) return refreshBadge();
      load();
      if (detail.id !== null && !detail.editing && !detail.picker) loadDetail();
    }, 400);
  };
  // Playback started or stopped: redraw the ▶ buttons.
  window.onCallPlayback = () => {
    if (isShown() && detail.id !== null && !detail.editing && document.activeElement?.id !== 'inc-d-notes') renderSheet();
  };

  // The tab shows once Claude is on or has made incidents (settings.js → here).
  window.onAiChanged = s => {
    aiOn = !!s.enabled;
    if (s.enabled || s.month_requests) el.nav.hidden = false;
  };
  api('GET', '/api/incidents/counts?system=').then(c => {
    if (c.total) el.nav.hidden = false;
    refreshBadge();
  }).catch(() => {});
})();
