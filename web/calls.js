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
    tg: $('calls-tg'), sort: $('calls-sort'), player: $('calls-player'), system: $('calls-system'),
    exportBox: $('calls-export'), exportZip: $('calls-export-zip'), exportCsv: $('calls-export-csv'),
    said: $('calls-said'),
  };

  let calls = [];               // in the chosen sort order
  let tgFilter = null;          // { tgid, tag }
  let starredOnly = false;
  let sort = 'newest';
  // '@active': only the system OP25 runs now; '': every system; else a system name.
  let systemFilter = '@active';
  let activeSystem = null;      // its name, from /api/calls/systems
  let loading = false;
  let exhausted = false;
  let playingId = null;
  let playQueue = [];           // calls to carry on with when one ends, in order
  let searchTimer = null;
  let copiesOpen = null;        // { id, copies } for the open "heard by" panel
  let related = null;           // { id, scope, calls, error } for the open "related" panel
  let saidMode = false;         // the search box searches transcripts
  const openTexts = new Set();  // calls whose transcript is shown in full

  try { sort = localStorage.getItem('squelch.callsSort') || 'newest'; } catch (_) {}
  if (![...el.sort.options].some(o => o.value === sort)) sort = 'newest';
  el.sort.value = sort;
  try { systemFilter = localStorage.getItem('squelch.callsSystem') ?? '@active'; } catch (_) {}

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

  function filterParams() {
    const p = new URLSearchParams();
    const q = el.search.value.trim();
    if (q) p.set(saidMode ? 'said' : 'q', q);
    if (tgFilter) p.set('tgid', tgFilter.tgid);
    if (starredOnly) p.set('kept', 'true');
    if (systemFilter) p.set('system', systemFilter);
    return p;
  }

  const systemLabel = name => name || 'No system name';

  // System picker: the system in use, every system, or one heard before.
  async function loadSystems() {
    let res;
    try { res = await api('GET', '/api/calls/systems'); } catch (_) { return; }
    activeSystem = res.active;
    const others = res.systems.filter(x => x.system !== res.active);
    const opts = [
      `<option value="@active">${esc(res.active ? `${res.active} (in use)` : 'System in use (none set up)')}</option>`,
      '<option value="">All systems</option>',
      ...others.map(x => `<option value="${esc(x.system)}">${esc(systemLabel(x.system))} · ${x.calls}</option>`),
    ];
    // A system picked earlier that has no calls left still shows as chosen.
    if (systemFilter && systemFilter !== '@active' && !others.some(x => x.system === systemFilter)) {
      opts.push(`<option value="${esc(systemFilter)}">${esc(systemLabel(systemFilter))}</option>`);
    }
    el.system.innerHTML = opts.join('');
    el.system.value = systemFilter;
    el.system.title = res.active ? `In use: ${res.active}` : 'No system set up';
  }

  // Does a live call belong to the chosen system?
  function systemMatches(c) {
    if (!systemFilter) return true;
    const want = systemFilter === '@active' ? activeSystem : systemFilter;
    return want !== null && (c.system || '') === want;
  }

  function query(more) {
    const p = filterParams();
    p.set('limit', PAGE);
    p.set('sort', sort);
    if (more && calls.length) {
      // Newest first pages by time so calls arriving meanwhile don't shift it.
      if (sort === 'newest') p.set('before', calls[calls.length - 1].started);
      else p.set('offset', calls.length);
    }
    return `/api/calls?${p}`;
  }

  function exportUrl(format, ids) {
    const p = ids ? new URLSearchParams({ ids: ids.join(',') }) : filterParams();
    p.set('sort', sort);
    p.set('format', format);
    return `/api/calls/export?${p}`;
  }

  async function load(more = false) {
    if (loading) return;
    loading = true;
    try {
      const rows = await api('GET', query(more));
      if (more) {
        const seen = new Set(calls.map(c => c.id));
        calls = calls.concat(rows.filter(c => !seen.has(c.id)));
      } else {
        calls = rows;
        related = null;
      }
      exhausted = rows.length < PAGE;
      render();
    } catch (e) {
      el.meta.textContent = e.message;
    } finally {
      loading = false;
    }
  }

  // Talkgroup picker: every talkgroup in the log, most recently heard first.
  async function loadTalkgroups() {
    let tgs = [];
    const p = systemFilter ? `?${new URLSearchParams({ system: systemFilter })}` : '';
    try { tgs = await api('GET', `/api/calls/talkgroups${p}`); } catch (_) { return; }
    const opts = ['<option value="">All talkgroups</option>'];
    for (const t of tgs) {
      const name = t.tag ? `${t.tag} (${t.tgid})` : `TG ${t.tgid}`;
      opts.push(`<option value="${t.tgid}" data-tag="${esc(t.tag)}">${esc(name)} · ${t.calls}</option>`);
    }
    if (tgFilter && !tgs.some(t => t.tgid === tgFilter.tgid)) {
      opts.push(`<option value="${tgFilter.tgid}">${esc(tgFilter.tag || `TG ${tgFilter.tgid}`)}</option>`);
    }
    el.tg.innerHTML = opts.join('');
    el.tg.value = tgFilter ? String(tgFilter.tgid) : '';
  }

  function setTalkgroup(tgid, tag) {
    tgFilter = tgid ? { tgid: Number(tgid), tag: tag || '' } : null;
    if (tgFilter && ![...el.tg.options].some(o => o.value === String(tgFilter.tgid))) {
      el.tg.insertAdjacentHTML('beforeend',
        `<option value="${tgFilter.tgid}">${esc(tgFilter.tag || `TG ${tgFilter.tgid}`)}</option>`);
    }
    el.tg.value = tgFilter ? String(tgFilter.tgid) : '';
    load();
  }

  // 💬 (search what was said) shows once there are transcripts or they are on.
  async function loadTranscribe() {
    let s;
    try { s = await api('GET', '/api/transcripts'); } catch (_) { return; }
    el.said.hidden = !(s.enabled || s.done);
    if (el.said.hidden && saidMode) { saidMode = false; applySaidMode(); }
  }
  window.onTranscribeChanged = loadTranscribe;

  function applySaidMode() {
    el.said.classList.toggle('active', saidMode);
    el.said.setAttribute('aria-pressed', String(saidMode));
    el.search.placeholder = saidMode ? 'Search what was said… ("a phrase", engine*)' : 'Search name, TGID or unit…';
  }

  const fmtTime = t => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  const fmtClock = t => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  const fmtDay = t => new Date(t * 1000).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
  const fmtShortDay = t => new Date(t * 1000).toLocaleDateString([], { month: 'short', day: 'numeric' });
  const fmtDur = s => s >= 60 ? `${Math.floor(s / 60)}m ${Math.round(s % 60)}s` : `${Math.max(1, Math.round(s))}s`;
  const byTime = () => sort === 'newest' || sort === 'oldest';

  function playBtn(c) {
    return c.file
      ? `<button class="tg-action-btn call-play ${playingId === c.id ? 'active' : ''}" data-act="play" aria-label="Play">${playingId === c.id ? '❚❚' : '▶'}</button>`
      : `<span class="tg-action-btn call-noaudio" title="No audio saved">–</span>`;
  }

  function rowHtml(c) {
    const name = c.tag || (c.tgid ? `TG ${c.tgid}` : 'Unknown talkgroup');
    const unit = c.src ? (window.unitTags?.get(c.src) || `Unit ${c.src}`) : '';
    const bits = [c.tgid ? `TG ${c.tgid}` : '', byTime() ? fmtDur(c.duration) : '', c.muted ? 'muted' : '']
      .filter(Boolean).join(' · ');
    const sos = c.emergency ? '<span class="call-emergency">EMERGENCY</span> · ' : '';
    // Which boxes heard it: this one, a node, or several (one row per call).
    const by = [c.node_id || 'local', ...(c.also_by ? String(c.also_by).split(',') : [])];
    const from = by.length > 1 || by[0] !== 'local'
      ? `<button class="call-node" data-act="copies" aria-expanded="${copiesOpen?.id === c.id}" title="${by.length > 1 ? 'Heard by more than one box: compare the copies' : 'Heard by a remote node'}">${esc(by.map(nodeLabel).join(' + '))}</button> · ` : '';
    const unitBtn = c.src ? ` · <button class="call-unit" data-act="unit" title="Name this unit">${esc(unit)}</button>` : '';
    // Sorted by length: the length leads, and each row carries its own date.
    const time = byTime()
      ? `<span class="call-time">${fmtTime(c.started)}</span>`
      : `<span class="call-time call-time-len"><b>${fmtDur(c.duration)}</b><small>${esc(fmtShortDay(c.started))} ${fmtClock(c.started)}</small></span>`;
    const open = related?.id === c.id;
    return `<li class="tg-item call-row ${open ? 'is-open' : ''}" data-id="${c.id}">
      ${time}
      <span class="call-info">
        <button class="call-tg" data-act="filter" title="Show only this talkgroup">${esc(name)}</button>
        <span class="call-bits">${sos}${from}${esc(bits)}${unitBtn}</span>
      </span>
      <span class="tg-actions">
        ${playBtn(c)}
        <button class="tg-action-btn call-rel ${open ? 'active' : ''}" data-act="related" aria-label="Related calls" aria-expanded="${open}" title="Calls before and after">⋯</button>
        <button class="tg-action-btn call-star ${c.keep ? 'active' : ''}" data-act="star" aria-label="Keep">${c.keep ? '★' : '☆'}</button>
        <button class="tg-action-btn" data-act="delete" aria-label="Delete">✕</button>
      </span>
      ${c.summary ? `<span class="call-summary">${esc(c.summary)}</span>` : ''}
      ${incChips(c)}
      ${textHtml(c)}
      ${open ? relatedHtml() : ''}
      ${copiesOpen?.id === c.id ? copiesHtml(c) : ''}
    </li>`;
  }

  function nodeLabel(id) {
    return id === 'local' ? 'This box' : (window.nodeNames?.get(id) || 'Node');
  }

  function copiesHtml(c) {
    const list = copiesOpen.copies || [];
    if (!list.length) return '<span class="call-copies"><span class="config-hint">Loading copies…</span></span>';
    return `<span class="call-copies">${list.map((k, i) => `
      <span class="call-copy" data-cid="${k.id}">
        ${k.file ? `<button class="tg-action-btn call-play ${playingId === k.id ? 'active' : ''}" data-act="copy-play" aria-label="Play this copy">${playingId === k.id ? '❚❚' : '▶'}</button>`
          : '<span class="tg-action-btn call-noaudio" title="Audio no longer kept">–</span>'}
        <span><b>${esc(nodeLabel(k.node_id))}</b>${i === 0 ? ' · shown' : ''}<br>
          <small>${k.quality != null ? `decode ${Math.round(k.quality)}%` : 'decode not measured'} · ${fmtDur(k.duration)}</small></span>
      </span>`).join('')}</span>`;
  }

  // ── Incidents (Claude) ──
  const KIND_ICON = { fire: '🔥', medical: '🚑', police: '🚓', traffic: '🚗', rescue: '🛟',
                      hazmat: '☣️', weather: '🌩️', service: '🛠️', other: '📍' };
  function incChips(c) {
    if (!c.incidents?.length) return '';
    return `<span class="call-incs">${c.incidents.map(i =>
      `<button class="inc-chip p-${esc(i.priority)} ${i.status === 'closed' ? 'is-closed' : ''}" data-act="incident" data-inc="${i.id}" title="Open this incident">${KIND_ICON[i.kind] || '📍'} ${esc(i.title)}</button>`).join('')}</span>`;
  }

  // ── Transcripts ──
  // Words searched for, to mark in the text (only when searching what was said).
  function searchWords() {
    if (!saidMode) return [];
    return (el.search.value.match(/[\p{L}\p{N}']+/gu) || []).filter(w => w.length > 1);
  }

  function markWords(text) {
    const words = searchWords();
    if (!words.length) return esc(text);
    const re = new RegExp(`\\b(${words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'gi');
    // Split the raw text so marks never land inside an escaped entity.
    return text.split(re).map((part, i) => i % 2 ? `<mark>${esc(part)}</mark>` : esc(part)).join('');
  }

  function textHtml(c) {
    if (!c.transcript) return '';
    const full = openTexts.has(c.id);
    return `<button class="call-text ${full ? 'is-full' : ''}" data-act="text" aria-expanded="${full}" title="Transcript (made on this box)">${markWords(c.transcript)}</button>`;
  }

  // ── Related calls: the two before and two after, within 10 minutes ──
  function relatedHtml() {
    const r = related;
    const tabs = `<div class="rel-head">
        <span class="rel-scope" role="tablist">
          <button class="${r.scope === 'tg' ? 'active' : ''}" data-act="rel-scope" data-scope="tg">Same talkgroup</button>
          <button class="${r.scope === 'all' ? 'active' : ''}" data-act="rel-scope" data-scope="all">All talkgroups</button>
        </span>
      </div>`;
    if (r.error) return `<div class="call-related">${tabs}<div class="rel-empty">${esc(r.error)}</div></div>`;
    if (!r.calls) return `<div class="call-related">${tabs}<div class="rel-empty">Loading…</div></div>`;
    const anchor = r.calls.find(x => x.id === r.id);
    const rows = r.calls.map(c => {
      const name = c.tag || (c.tgid ? `TG ${c.tgid}` : 'Unknown');
      let gap = '';
      if (anchor && c.id !== r.id) {
        const d = Math.round(c.started - anchor.started);
        gap = d < 0 ? `${fmtDur(-d)} before` : `${fmtDur(d)} after`;
      }
      return `<li class="rel-row ${c.id === r.id ? 'is-this' : ''}" data-rid="${c.id}">
        <span class="rel-time">${fmtTime(c.started)}</span>
        <span class="rel-info"><span class="rel-name">${esc(name)}</span>
          <span class="rel-bits">${esc([fmtDur(c.duration), c.id === r.id ? 'this call' : gap].filter(Boolean).join(' · '))}</span>
          ${c.transcript ? `<span class="rel-text">${esc(c.transcript)}</span>` : ''}</span>
        ${playBtn(c).replace('data-act="play"', 'data-act="rel-play"')}
      </li>`;
    }).join('');
    const playable = r.calls.filter(c => c.file).length;
    const note = r.calls.length === 1
      ? `<div class="rel-empty">No other ${r.scope === 'tg' ? 'calls on this talkgroup' : 'calls'} within 10 minutes.</div>` : '';
    return `<div class="call-related">${tabs}<ul class="rel-list">${rows}</ul>${note}
      <div class="rel-actions">
        <button class="calls-view" data-act="rel-playall" ${playable ? '' : 'disabled'}>▶ Play all ${playable}</button>
        <a class="calls-view" href="${exportUrl('zip', r.calls.map(c => c.id))}" download>Export these</a>
      </div></div>`;
  }

  async function openRelated(id, scope) {
    if (related?.id === id && !scope) { related = null; return render(); }
    scope = scope || related?.scope || 'tg';
    related = { id, scope, calls: null };
    render();
    try {
      const res = await api('GET', `/api/calls/${id}/related?scope=${scope}&n=2`);
      if (related?.id === id && related.scope === scope) related.calls = res.calls;
    } catch (e) {
      if (related?.id === id) related.error = e.message;
    }
    render();
  }

  function render() {
    window.onCallPlayback?.();
    el.starred.classList.toggle('active', starredOnly);
    el.starred.setAttribute('aria-pressed', String(starredOnly));
    el.tg.classList.toggle('active', !!tgFilter);
    el.system.classList.toggle('active', systemFilter !== '@active');
    el.sort.classList.toggle('active', sort !== 'newest');
    el.more.hidden = exhausted || !calls.length;
    el.more.textContent = sort === 'newest' ? 'Load older calls' : 'Load more calls';
    el.exportZip.href = exportUrl('zip');
    el.exportCsv.href = exportUrl('csv');

    if (!calls.length) {
      const filtered = filtersActive();
      const sysOnly = systemFilter === '@active'
        ? ` on ${activeSystem ? esc(activeSystem) : 'this system'}. Pick “All systems” to see calls from others.`
        : systemFilter ? ` on ${esc(systemLabel(systemFilter))}.` : '. Calls appear here as they are heard.';
      el.list.innerHTML = `<li class="call-item-empty">${filtered ? 'No calls match' : `No calls logged yet${sysOnly}`}</li>`;
      el.meta.textContent = '';
      return;
    }
    let html = '', day = '';
    for (const c of calls) {
      if (byTime()) {
        const d = fmtDay(c.started);
        if (d !== day) { day = d; html += `<li class="calls-day">${esc(d)}</li>`; }
      }
      html += rowHtml(c);
    }
    el.list.innerHTML = html;
    const n = `${calls.length}${exhausted ? '' : '+'} ${calls.length === 1 && exhausted ? 'CALL' : 'CALLS'}`;
    const how = { oldest: 'OLDEST FIRST', longest: 'LONGEST FIRST', shortest: 'SHORTEST FIRST' }[sort];
    const sysName = systemFilter === '@active' ? activeSystem : systemFilter;
    el.meta.textContent = [n, systemFilter ? systemLabel(sysName).toUpperCase() : 'ALL SYSTEMS',
                           tgFilter ? (tgFilter.tag || `TG ${tgFilter.tgid}`).toUpperCase() : '', how]
      .filter(Boolean).join(' · ');
  }

  function filtersActive() {
    return el.search.value.trim() || tgFilter || starredOnly;
  }

  window.onUnitsChanged = () => { if (calls.length) render(); };

  // A call's transcript just finished (WebSocket, from app.js).
  window.onTranscript = t => {
    let hit = false;
    for (const list of [calls, related?.calls || []]) {
      const c = list.find(x => x.id === t.id);
      if (c) { c.transcript = t.text || null; c.transcript_status = t.status; hit = true; }
    }
    if (hit && el.page.classList.contains('active')) render();
  };

  // Claude summarized some calls (WebSocket, from app.js).
  window.onSummaries = m => {
    let hit = false;
    for (const list of [calls, related?.calls || []]) {
      for (const c of list) {
        const s = m.calls?.[c.id];
        if (s) { c.summary = s.summary || null; c.incidents = s.incidents || []; hit = true; }
      }
    }
    window.onIncidentsChanged?.();
    if (hit && el.page.classList.contains('active')) render();
  };

  // A call was just logged (WebSocket, from app.js).
  window.onCallLogged = c => {
    if (!el.page.classList.contains('active')) return;
    if (c.dup_of) {
      // Another box's copy of a call already in the list: just note who heard it.
      const main = calls.find(x => x.id === c.dup_of);
      if (main) {
        main.also_by = [main.also_by, c.node_id].filter(Boolean).join(',');
        render();
      }
      return;
    }
    if (c.replaced?.length) {
      // A better copy takes the place of one already in the list.
      const i = calls.findIndex(x => c.replaced.includes(x.id));
      if (i >= 0) {
        const old = calls[i];
        calls[i] = { ...old, ...c, transcript: old.transcript, transcript_status: old.transcript_status,
                     summary: old.summary, incidents: old.incidents, keep: old.keep || c.keep };
        calls = calls.filter((x, j) => j === i || !c.replaced.includes(x.id));
        if (copiesOpen && c.replaced.includes(copiesOpen.id)) copiesOpen = null;
        render();
        return;
      }
    }
    if (filtersActive() || sort !== 'newest') return;
    if (!systemMatches(c)) return;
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
    playQueue = [];
  }

  window.stopCallReplay = () => {
    if (playingId !== null) { stopPlayback(); render(); }
    if (quickReplay) { quickReplay.resumeLive = false; finishQuickReplay(); }
  };

  // Lock-screen play/pause during a replay pause and resume this player.
  const replayTarget = {
    play: () => { if (el.player.getAttribute('src')) el.player.play().catch(() => {}); },
    pause: () => el.player.pause(),
  };

  // What plays after c in the main list: newer calls by time when sorted by
  // time (like a scanner replay), otherwise the next row down.
  function listQueue(c) {
    if (sort === 'newest') return calls.slice(0, calls.indexOf(c)).reverse();
    return calls.slice(calls.indexOf(c) + 1);
  }

  function play(c, queue = []) {
    if (playingId === c.id) { stopPlayback(); render(); return; }
    // One thing at a time: pause live P25 and analog audio.
    if (typeof wantAudio !== 'undefined' && wantAudio && typeof stopAudio === 'function') stopAudio();
    if (typeof window.stopAnalogAudio === 'function') window.stopAnalogAudio();
    playingId = c.id;
    playQueue = queue.filter(x => x.file);
    window.setMediaTarget?.(replayTarget);
    el.player.src = `/api/calls/${c.id}/audio`;
    el.player.play().catch(() => { playingId = null; playQueue = []; render(); });
    window.setNowPlaying?.(c.tag || `TG ${c.tgid}`, `Replay · ${fmtDay(c.started)} ${fmtTime(c.started)}`);
    render();
  }

  // The Incidents page plays calls through this same player.
  window.callsPlayer = {
    play: (c, queue = []) => { if (quickReplay) { quickReplay.resumeLive = false; finishQuickReplay(); } play(c, queue); },
    stop: () => { stopPlayback(); render(); },
    playingId: () => playingId,
  };

  // ── Instant replay (the ⟲ button on Monitor) ──
  // Plays the most recent saved call, like a scanner's replay key. If live
  // audio was on, it comes back when the replay ends or is stopped.
  let quickReplay = null;            // { resumeLive } while a Monitor replay plays
  const replayBtn = $('replay-btn');

  function finishQuickReplay() {
    const q = quickReplay;
    quickReplay = null;
    replayBtn?.classList.remove('active');
    window.setAudioNote?.('');
    if (q?.resumeLive && typeof startAudio === 'function') startAudio();
  }

  async function replayLastCall() {
    if (quickReplay) {               // second tap: stop
      stopPlayback(); render();
      return finishQuickReplay();
    }
    let rows;
    try { rows = await api('GET', '/api/calls?limit=20'); } catch (e) {
      return window.setAudioNote?.(e.message, 4000);
    }
    const c = rows.find(x => x.file);
    if (!c) return window.setAudioNote?.('No saved calls yet', 4000);
    const resumeLive = typeof wantAudio !== 'undefined' && wantAudio;
    if (playingId !== null) stopPlayback();
    play(c);
    if (playingId !== c.id) return;  // playback refused
    quickReplay = { resumeLive };
    replayBtn?.classList.add('active');
    window.setAudioNote?.(`Replay: ${c.tag || `TG ${c.tgid}`} · ${fmtTime(c.started)}`);
  }
  window.replayLastCall = replayLastCall;
  replayBtn?.addEventListener('click', replayLastCall);

  el.player.addEventListener('ended', () => {
    if (quickReplay) {               // one call only, then back to live
      playingId = null; playQueue = []; render();
      return finishQuickReplay();
    }
    const [next, ...rest] = playQueue;
    playingId = null;
    if (next) play(next, rest); else { playQueue = []; render(); }
  });
  el.player.addEventListener('error', () => {
    if (playingId !== null) { playingId = null; playQueue = []; render(); }
    if (quickReplay) finishQuickReplay();
  });

  // ── Row actions ──
  el.list.addEventListener('click', async e => {
    const btn = e.target.closest('[data-act]');
    const row = e.target.closest('.call-row');
    if (!btn || !row) return;
    const c = calls.find(x => x.id === Number(row.dataset.id));
    if (!c) return;
    const act = btn.dataset.act;
    const stopQuick = () => { if (quickReplay) { quickReplay.resumeLive = false; finishQuickReplay(); } };
    if (act === 'play') { stopQuick(); return play(c, listQueue(c)); }
    if (act === 'related') return openRelated(c.id);
    if (act === 'copies') {
      if (copiesOpen?.id === c.id) { copiesOpen = null; return render(); }
      copiesOpen = { id: c.id, copies: [] };
      render();
      try {
        const r = await fetch(`/api/calls/${c.id}/copies`);
        const d = await r.json();
        if (copiesOpen?.id === c.id) { copiesOpen.copies = d.copies || []; render(); }
      } catch (_) { copiesOpen = null; render(); }
      return;
    }
    if (act === 'copy-play') {
      const k = copiesOpen?.copies.find(x => x.id === Number(btn.closest('[data-cid]').dataset.cid));
      if (!k) return;
      stopQuick();
      return play({ ...c, ...k, tag: c.tag, tgid: c.tgid });
    }
    if (act === 'incident') return window.openIncident?.(Number(btn.dataset.inc));
    if (act === 'text') {
      if (openTexts.has(c.id)) openTexts.delete(c.id); else openTexts.add(c.id);
      return render();
    }
    if (act === 'rel-scope') return openRelated(c.id, btn.dataset.scope);
    if (act === 'rel-play' || act === 'rel-playall') {
      const list = related?.calls || [];
      const rc = act === 'rel-play'
        ? list.find(x => x.id === Number(btn.closest('[data-rid]').dataset.rid))
        : (playingId !== null && list.some(x => x.id === playingId) ? null : list.find(x => x.file));
      stopQuick();
      if (!rc) { stopPlayback(); return render(); }   // "Play all" again stops it
      return play(rc, list.slice(list.indexOf(rc) + 1));
    }
    if (act === 'unit') return window.nameUnit?.(c.src);
    if (act === 'filter') {
      if (!c.tgid) return;
      return setTalkgroup(c.tgid, c.tag);
    }
    try {
      if (act === 'star') {
        Object.assign(c, await api('PATCH', `/api/calls/${c.id}`, { keep: !c.keep }));
        render();
      } else if (act === 'delete') {
        if (!confirm(`Delete this ${c.tag || 'call'} call${c.file ? ' and its audio' : ''}?`)) return;
        await api('DELETE', `/api/calls/${c.id}`);
        if (playingId === c.id) stopPlayback();
        if (related?.id === c.id) related = null;
        calls = calls.filter(x => x.id !== c.id);
        render();
      }
    } catch (err) {
      el.meta.textContent = err.message;
    }
  });

  el.tg.addEventListener('change', () => {
    const opt = el.tg.selectedOptions[0];
    setTalkgroup(el.tg.value, opt?.dataset.tag || '');
  });
  el.system.addEventListener('change', () => {
    systemFilter = el.system.value;
    try { localStorage.setItem('squelch.callsSystem', systemFilter); } catch (_) {}
    // A talkgroup number means something else on another system.
    tgFilter = null;
    loadTalkgroups();
    if (view === 'activity') loadActivity(); else load();
  });
  el.sort.addEventListener('change', () => {
    sort = el.sort.value;
    try { localStorage.setItem('squelch.callsSort', sort); } catch (_) {}
    load();
  });
  // Close the export menu after picking, or on a tap elsewhere.
  el.exportBox.addEventListener('click', e => {
    if (e.target.closest('a')) setTimeout(() => { el.exportBox.open = false; }, 0);
  });
  document.addEventListener('click', e => {
    if (el.exportBox.open && !el.exportBox.contains(e.target)) el.exportBox.open = false;
  });
  el.starred.addEventListener('click', () => { starredOnly = !starredOnly; load(); });
  el.more.addEventListener('click', () => load(true));
  el.search.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => load(), 250);
  });
  el.said.addEventListener('click', () => {
    saidMode = !saidMode;
    applySaidMode();
    if (el.search.value.trim()) load(); else render();
    el.search.focus();
  });
  // ── Activity: calls per talkgroup per hour, to decide what to mute ──
  const act = { box: $('calls-activity'), log: $('calls-log'), list: $('activity-list'), meta: $('activity-meta') };
  let view = 'log';
  let days = 1;

  function slotLabel(start, bucket, i) {
    const t = new Date((start + i * bucket) * 1000);
    return days === 1
      ? t.toLocaleTimeString([], { hour: 'numeric' })
      : `${t.toLocaleDateString([], { weekday: 'short' })} ${t.toLocaleTimeString([], { hour: 'numeric' })}`;
  }

  async function loadActivity() {
    try {
      const p = new URLSearchParams({ days });
      if (systemFilter) p.set('system', systemFilter);
      const st = await api('GET', `/api/calls/stats?${p}`);
      const sysName = systemFilter === '@active' ? activeSystem : systemFilter;
      $('activity-system').textContent = systemFilter
        ? `${systemLabel(sysName)} only` : 'All systems';
      const peak = Math.max(1, ...st.talkgroups.flatMap(t => t.slots));
      act.meta.textContent = `${st.total_calls} CALLS · ${st.talkgroups.length} TALKGROUPS · BARS = ${days === 1 ? 'HOURS' : '6-HOUR BLOCKS'}, OLDEST LEFT`;
      if (!st.talkgroups.length) {
        act.list.innerHTML = '<li class="call-item-empty">No calls in this period yet.</li>';
        return;
      }
      act.list.innerHTML = st.talkgroups.map(t => {
        const name = t.tag || (t.tgid ? `TG ${t.tgid}` : 'Unknown talkgroup');
        const muted = t.tgid && typeof isMuted === 'function' && isMuted(t.tgid);
        const locked = t.tgid && typeof isLockedOut === 'function' && isLockedOut(t.tgid);
        const bars = t.slots.map((n, i) =>
          `<span class="act-bar" style="height:${n ? Math.max(8, Math.round(100 * n / peak)) : 0}%" title="${esc(slotLabel(st.since, st.bucket, i))}: ${n} call${n === 1 ? '' : 's'}"></span>`).join('');
        const mins = t.seconds >= 60 ? `${Math.round(t.seconds / 60)} min` : `${t.seconds}s`;
        return `<li class="tg-item act-row" data-tgid="${t.tgid || ''}" data-tag="${esc(t.tag)}">
          <span class="call-info">
            <button class="call-tg act-name" data-act="show" title="Show these calls">${esc(name)}</button>
            <span class="call-bits">${t.tgid ? `TG ${t.tgid} · ` : ''}${t.calls} call${t.calls === 1 ? '' : 's'} · ${mins} on air</span>
            <span class="act-bars">${bars}</span>
          </span>
          ${t.tgid ? `<span class="tg-actions">
            <button class="tg-action-btn ${muted ? 'mute-on' : ''}" data-act="mute">${muted ? 'Unmute' : 'Mute'}</button>
            <button class="tg-action-btn ${locked ? 'lockout-on' : ''}" data-act="lockout">${locked ? 'Unlock' : 'Lock out'}</button>
          </span>` : ''}
        </li>`;
      }).join('');
    } catch (e) {
      act.meta.textContent = e.message;
    }
  }

  act.list.addEventListener('click', e => {
    const btn = e.target.closest('[data-act]');
    const row = e.target.closest('.act-row');
    if (!btn || !row || !row.dataset.tgid) return;
    if (btn.dataset.act === 'show') {
      // Jump to the log, filtered to this talkgroup.
      tgFilter = { tgid: Number(row.dataset.tgid), tag: row.dataset.tag };
      showView('log');
      return loadTalkgroups();
    }
    if (btn.dataset.act === 'mute') toggleMute(row.dataset.tgid, row.dataset.tag);
    else toggleLockout(row.dataset.tgid, row.dataset.tag);
    setTimeout(loadActivity, 300);
  });

  function showView(v) {
    view = v;
    document.querySelectorAll('#page-calls .calls-views:not(.calls-range) .calls-view')
      .forEach(b => b.classList.toggle('active', b.dataset.view === v));
    act.box.hidden = v !== 'activity';
    act.log.hidden = v !== 'log';
    if (v === 'activity') loadActivity();
    else { load(); loadTalkgroups(); }
  }

  // Fetch the system list first so the picker and live-call filter know the
  // active system's name, then load the view.
  async function openCalls() {
    await loadSystems();
    showView(view);
  }
  document.querySelectorAll('#page-calls .calls-views:not(.calls-range) .calls-view')
    .forEach(b => b.addEventListener('click', () => showView(b.dataset.view)));
  document.querySelectorAll('#page-calls .calls-range .calls-view').forEach(b => b.addEventListener('click', () => {
    days = Number(b.dataset.days);
    document.querySelectorAll('#page-calls .calls-range .calls-view').forEach(x => x.classList.toggle('active', x === b));
    loadActivity();
  }));

  // ── Tab lifecycle ──
  document.querySelectorAll('.nav-tab').forEach(tab => {
    tab.addEventListener('click', () => {
      if (tab.dataset.page === 'calls') { openCalls(); loadTranscribe(); }
    });
  });
})();
