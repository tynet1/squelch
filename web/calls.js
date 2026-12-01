'use strict';

// ── Calls tab: the call log, with replay ─────────────────────────────────────
(() => {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const PAGE = 50;

  const el = {
    page: $('page-calls'), list: $('calls-list'), meta: $('calls-meta'),
    search: $('calls-search'), starred: $('calls-starred'), more: $('calls-more'),
    chip: $('calls-tg-chip'), player: $('calls-player'),
    saveAudio: $('calls-save-audio'), usage: $('calls-usage'),
  };

  let calls = [];               // newest first
  let tgFilter = null;          // { tgid, tag }
  let starredOnly = false;
  let loading = false;
  let exhausted = false;
  let playingId = null;
  let searchTimer = null;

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

  function query(before) {
    const p = new URLSearchParams({ limit: PAGE });
    const q = el.search.value.trim();
    if (q) p.set('q', q);
    if (tgFilter) p.set('tgid', tgFilter.tgid);
    if (starredOnly) p.set('kept', 'true');
    if (before) p.set('before', before);
    return `/api/calls?${p}`;
  }

  async function load(more = false) {
    if (loading) return;
    loading = true;
    try {
      const before = more && calls.length ? calls[calls.length - 1].started : null;
      const rows = await api('GET', query(before));
      calls = more ? calls.concat(rows) : rows;
      exhausted = rows.length < PAGE;
      render();
    } catch (e) {
      el.meta.textContent = e.message;
    } finally {
      loading = false;
    }
  }

  async function loadSettings() {
    try {
      const s = await api('GET', '/api/calls/settings');
      el.saveAudio.checked = s.save_audio;
      el.saveAudio.disabled = !s.enabled;
      el.usage.textContent = s.enabled
        ? `Call audio uses ${s.audio_mb} MB of ${s.keep_mb} MB. Calls are kept ${s.keep_days} days; starred calls are kept until you delete them.`
        : 'The call log is turned off on the server (SQUELCH_CALL_LOG=0).';
    } catch (_) {}
  }

  const fmtTime = t => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  const fmtDay = t => new Date(t * 1000).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
  const fmtDur = s => s >= 60 ? `${Math.floor(s / 60)}m ${Math.round(s % 60)}s` : `${Math.max(1, Math.round(s))}s`;

  function rowHtml(c) {
    const name = c.tag || (c.tgid ? `TG ${c.tgid}` : 'Unknown talkgroup');
    const unit = c.src ? (window.unitTags?.get(c.src) || `Unit ${c.src}`) : '';
    const bits = [c.tgid ? `TG ${c.tgid}` : '', fmtDur(c.duration), c.muted ? 'muted' : '']
      .filter(Boolean).join(' · ');
    const unitBtn = c.src ? ` · <button class="call-unit" data-act="unit" title="Name this unit">${esc(unit)}</button>` : '';
    const play = c.file
      ? `<button class="tg-action-btn call-play ${playingId === c.id ? 'active' : ''}" data-act="play" aria-label="Play">${playingId === c.id ? '❚❚' : '▶'}</button>`
      : `<span class="tg-action-btn call-noaudio" title="No audio saved">–</span>`;
    return `<li class="tg-item call-row" data-id="${c.id}">
      <span class="call-time">${fmtTime(c.started)}</span>
      <span class="call-info">
        <button class="call-tg" data-act="filter">${esc(name)}</button>
        <span class="call-bits">${esc(bits)}${unitBtn}</span>
      </span>
      <span class="tg-actions">
        ${play}
        <button class="tg-action-btn call-star ${c.keep ? 'active' : ''}" data-act="star" aria-label="Keep">${c.keep ? '★' : '☆'}</button>
        <button class="tg-action-btn" data-act="delete" aria-label="Delete">✕</button>
      </span>
    </li>`;
  }

  function render() {
    el.chip.hidden = !tgFilter;
    if (tgFilter) el.chip.querySelector('span').textContent = tgFilter.tag || `TG ${tgFilter.tgid}`;
    el.starred.classList.toggle('active', starredOnly);
    el.starred.setAttribute('aria-pressed', String(starredOnly));
    el.more.hidden = exhausted || !calls.length;

    if (!calls.length) {
      const filtered = el.search.value.trim() || tgFilter || starredOnly;
      el.list.innerHTML = `<li class="call-item-empty">${filtered ? 'No calls match' : 'No calls logged yet. Calls appear here as they are heard.'}</li>`;
      el.meta.textContent = '';
      return;
    }
    let html = '', day = '';
    for (const c of calls) {
      const d = fmtDay(c.started);
      if (d !== day) { day = d; html += `<li class="calls-day">${esc(d)}</li>`; }
      html += rowHtml(c);
    }
    el.list.innerHTML = html;
    el.meta.textContent = `${calls.length}${exhausted ? '' : '+'} ${calls.length === 1 && exhausted ? 'CALL' : 'CALLS'}`;
  }

  function filtersActive() {
    return el.search.value.trim() || tgFilter || starredOnly;
  }

  window.onUnitsChanged = () => { if (calls.length) render(); };

  // A call was just logged (WebSocket, from app.js).
  window.onCallLogged = c => {
    if (!el.page.classList.contains('active') || filtersActive()) return;
    if (calls.some(x => x.id === c.id)) return;
    calls.unshift(c);
    render();
  };

  // ── Playback ──
  function stopPlayback() {
    el.player.pause();
    el.player.removeAttribute('src');
    el.player.load();
    playingId = null;
  }

  window.stopCallReplay = () => { if (playingId !== null) { stopPlayback(); render(); } };

  function play(c) {
    if (playingId === c.id) { stopPlayback(); render(); return; }
    // One thing at a time: pause live P25 and analog audio.
    if (typeof wantAudio !== 'undefined' && wantAudio && typeof stopAudio === 'function') stopAudio();
    if (typeof window.stopAnalogAudio === 'function') window.stopAnalogAudio();
    playingId = c.id;
    el.player.src = `/api/calls/${c.id}/audio`;
    el.player.play().catch(() => { playingId = null; render(); });
    window.setNowPlaying?.(c.tag || `TG ${c.tgid}`, `Replay · ${fmtDay(c.started)} ${fmtTime(c.started)}`);
    render();
  }

  el.player.addEventListener('ended', () => {
    // Carry on with the next newer call, like a scanner replay.
    const i = calls.findIndex(x => x.id === playingId);
    const next = i > 0 ? calls.slice(0, i).reverse().find(x => x.file) : null;
    playingId = null;
    if (next) play(next); else render();
  });
  el.player.addEventListener('error', () => { if (playingId !== null) { playingId = null; render(); } });

  // ── Row actions ──
  el.list.addEventListener('click', async e => {
    const btn = e.target.closest('[data-act]');
    const row = e.target.closest('.call-row');
    if (!btn || !row) return;
    const c = calls.find(x => x.id === Number(row.dataset.id));
    if (!c) return;
    const act = btn.dataset.act;
    if (act === 'play') return play(c);
    if (act === 'unit') return window.nameUnit?.(c.src);
    if (act === 'filter') {
      if (!c.tgid) return;
      tgFilter = { tgid: c.tgid, tag: c.tag };
      return load();
    }
    try {
      if (act === 'star') {
        Object.assign(c, await api('PATCH', `/api/calls/${c.id}`, { keep: !c.keep }));
        render();
      } else if (act === 'delete') {
        if (!confirm(`Delete this ${c.tag || 'call'} call${c.file ? ' and its audio' : ''}?`)) return;
        await api('DELETE', `/api/calls/${c.id}`);
        if (playingId === c.id) stopPlayback();
        calls = calls.filter(x => x.id !== c.id);
        render();
      }
    } catch (err) {
      el.meta.textContent = err.message;
    }
  });

  el.chip.addEventListener('click', () => { tgFilter = null; load(); });
  el.starred.addEventListener('click', () => { starredOnly = !starredOnly; load(); });
  el.more.addEventListener('click', () => load(true));
  el.search.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => load(), 250);
  });
  el.saveAudio.addEventListener('change', async () => {
    try {
      await api('PUT', '/api/calls/settings', { save_audio: el.saveAudio.checked });
    } catch (e) {
      el.saveAudio.checked = !el.saveAudio.checked;
    }
    loadSettings();
  });

  // ── Tab lifecycle ──
  document.querySelectorAll('.nav-tab').forEach(tab => {
    tab.addEventListener('click', () => {
      if (tab.dataset.page === 'calls') { load(); loadSettings(); }
    });
  });
})();
