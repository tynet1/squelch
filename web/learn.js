'use strict';

// ── Groups → Unknown: talkgroups heard on the air with no name yet ──────────
// The server learns them from every status poll (server/learner.py). Each row
// plays the newest saved clip, takes a name (written to OP25's tags at once),
// and encrypted-only talkgroups can be hidden.
(() => {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const el = {
    page: $('page-groups'), all: $('groups-all-view'), box: $('unknown-view'),
    list: $('unknown-list'), meta: $('unknown-meta'), count: $('unknown-count'),
    showHidden: $('unknown-show-hidden'), player: $('unknown-player'),
  };
  let view = 'all';
  let rows = [];
  let lsys = null;
  let showHidden = false;
  let playing = null;
  let timer = null;
  let hiddenCount = 0;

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

  function ago(t) {
    const s = Math.max(0, Date.now() / 1000 - t);
    if (s < 60) return 'just now';
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    if (s < 86400) return `${Math.round(s / 3600)}h ago`;
    return `${Math.round(s / 86400)}d ago`;
  }

  function busiest(hours) {
    if (!hours || !hours.some(Boolean)) return '';
    const h = hours.indexOf(Math.max(...hours));
    const d = new Date(); d.setHours(h, 0, 0, 0);
    return `busiest ${d.toLocaleTimeString([], { hour: 'numeric' })}`;
  }

  async function load() {
    try {
      const body = await api('GET', `/api/learned/talkgroups?unknown=true${showHidden ? '&hidden=true' : ''}`);
      rows = body.talkgroups;
      lsys = body.system;
      el.count.textContent = rows.filter(r => !r.hidden).length || '';
      hiddenCount = body.hidden;
      if (view === 'unknown') render();
    } catch (e) {
      if (view === 'unknown') el.meta.textContent = e.message;
    }
  }

  function render() {
    const sysName = lsys ? (lsys.saved_name || `System ${lsys.wacn.toString(16).toUpperCase()}-${lsys.sysid.toString(16).toUpperCase()}`) : '';
    el.meta.textContent = !lsys
      ? 'Nothing learned yet. Talkgroups show up here as OP25 hears them.'
      : rows.length
        ? `${rows.length} talkgroup${rows.length === 1 ? '' : 's'} with no name${sysName ? ' · ' + sysName : ''}`
        : 'Every talkgroup heard so far has a name.';
    el.showHidden.hidden = !showHidden && !hiddenCount;
    el.showHidden.textContent = showHidden ? 'Hide hidden' : `Show ${hiddenCount} hidden`;
    el.list.innerHTML = rows.map(r => {
      const bits = [`${r.calls} call${r.calls === 1 ? '' : 's'}`, `last ${ago(r.last_heard)}`, busiest(r.hours)]
        .filter(Boolean).join(' · ');
      const enc = r.encrypted_only ? '<span class="unk-badge enc">Encrypted</span>'
        : r.enc_calls ? '<span class="unk-badge">Some encrypted</span>' : '';
      return `<li class="tg-item unk-row${r.hidden ? ' is-muted' : ''}" data-tgid="${r.tgid}">
        <button class="tg-action-btn unk-play${playing === r.latest_call && r.latest_call ? ' mute-on' : ''}"
          data-act="play" ${r.latest_call ? '' : 'disabled'} title="${r.latest_call ? 'Play the latest call' : 'No saved audio yet'}">
          ${playing === r.latest_call && r.latest_call ? '■' : '▶'}</button>
        <span class="call-info">
          <span class="call-tg">TG ${r.tgid} ${enc}</span>
          <span class="call-bits">${esc(bits)}</span>
          <form class="unk-name" data-act="name">
            <input class="groups-search unk-input" type="text" maxlength="60" placeholder="Name this talkgroup"
              autocorrect="off" autocapitalize="words" spellcheck="false">
            <button class="tg-action-btn" type="submit">Save</button>
          </form>
        </span>
        ${r.encrypted_only || r.hidden ? `<button class="tg-action-btn unk-hide" data-act="hide">${r.hidden ? 'Unhide' : 'Hide'}</button>` : ''}
      </li>`;
    }).join('');
  }

  el.list.addEventListener('click', async e => {
    const btn = e.target.closest('[data-act]');
    const row = e.target.closest('.unk-row');
    if (!btn || !row || btn.tagName === 'FORM') return;
    const r = rows.find(x => String(x.tgid) === row.dataset.tgid);
    if (!r) return;
    if (btn.dataset.act === 'play') {
      if (playing === r.latest_call) {
        el.player.pause(); playing = null;
      } else {
        playing = r.latest_call;
        el.player.src = `/api/calls/${r.latest_call}/audio`;
        el.player.play().catch(() => { playing = null; render(); });
      }
      render();
    } else if (btn.dataset.act === 'hide') {
      try {
        await api('PATCH', `/api/learned/talkgroups/${lsys.id}/${r.tgid}`, { hidden: !r.hidden });
      } catch (err) { el.meta.textContent = err.message; }
      load();
    }
  });
  el.player.addEventListener('ended', () => { playing = null; render(); });

  el.list.addEventListener('submit', async e => {
    e.preventDefault();
    const row = e.target.closest('.unk-row');
    const name = e.target.querySelector('input').value.trim();
    if (!row || !name || !lsys) return;
    try {
      await api('PATCH', `/api/learned/talkgroups/${lsys.id}/${row.dataset.tgid}`, { name });
      if (typeof refreshTgList === 'function') refreshTgList();
    } catch (err) { el.meta.textContent = err.message; }
    load();
  });

  el.showHidden.addEventListener('click', () => { showHidden = !showHidden; load(); });

  function showView(v) {
    view = v;
    el.page.querySelectorAll('.groups-views .calls-view')
      .forEach(b => b.classList.toggle('active', b.dataset.gview === v));
    el.box.hidden = v !== 'unknown';
    el.all.hidden = v !== 'all';
    clearInterval(timer);
    if (v === 'unknown') {
      load();
      timer = setInterval(() => { if (!document.hidden && !el.list.contains(document.activeElement)) load(); }, 15000);
    }
  }
  el.page.querySelectorAll('.groups-views .calls-view')
    .forEach(b => b.addEventListener('click', () => showView(b.dataset.gview)));

  document.querySelectorAll('.nav-tab').forEach(tab => {
    tab.addEventListener('click', () => {
      if (tab.dataset.page === 'groups') { load(); if (view === 'unknown') showView('unknown'); }
      else clearInterval(timer);
    });
  });
})();
