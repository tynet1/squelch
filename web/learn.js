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

// ── Learn tab and the "learn mode is running" banner ────────────────────────
(() => {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const hex = n => Number(n || 0).toString(16).toUpperCase();

  const STAGES = {
    starting: 'Starting', waiting: 'Waiting', sweeping: 'Sweeping the bands',
    checking: 'Checking candidates', tracking: 'Tracking a control channel',
    listening: 'Listening for talkgroups', done: 'Done',
  };
  const VERDICTS = {
    '': 'not checked yet', p25_cc: 'P25 control channel', smartnet_cc: 'Motorola SmartNet control channel',
    voice: 'voice channel', not_p25: 'not P25 or SmartNet',
    undecodable: 'strong but undecodable', no_signal: 'no signal', checking: 'checking…',
    error: 'not checked (OP25 error)',
  };
  const REASONS = {
    stopped: 'you stopped it', 'time limit': 'it hit the time limit', finished: 'it finished',
    'server shutting down': 'Squelch restarted',
  };

  let st = null;
  let tick = null;
  let pageOpen = false;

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

  const mins = s => s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m`
    : s >= 60 ? `${Math.round(s / 60)} min` : `${s}s`;

  function secondsLeft() {
    return st?.run ? Math.max(0, Math.round(st.run.deadline - Date.now() / 1000)) : 0;
  }

  function banner() {
    const b = $('wd-banner');
    window.learnActive = !!st?.active;
    if (!st?.active) {
      $('learn-banner-stop').hidden = true;
      if (typeof wdState !== 'undefined' && wdState) renderWatchdog(wdState);
      else b.hidden = true;
      return;
    }
    b.hidden = false;
    b.classList.remove('danger');
    $('wd-banner-title').textContent = 'Learn mode is running. Live audio is paused.';
    $('wd-banner-detail').textContent =
      `${STAGES[st.run.stage] || st.run.stage} · ${mins(secondsLeft())} left. OP25 comes back when it ends.`;
    $('wd-banner-retry').hidden = true;
    $('learn-banner-stop').hidden = false;
  }

  function renderSetup() {
    const bandsEl = $('learn-bands');
    if (!bandsEl.dataset.ready) {
      bandsEl.innerHTML = st.bands.map(b => `<label class="learn-band">
        <input type="checkbox" value="${esc(b.id)}" ${b.default ? 'checked' : ''}> ${esc(b.label)}</label>`).join('');
      bandsEl.dataset.ready = '1';
    }
    const last = st.last;
    const lastText = last ? `Last run ${new Date((last.ended || 0) * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}: ended because ${REASONS[last.reason] || last.reason}; ${last.candidates} candidate${last.candidates === 1 ? '' : 's'}, ${last.control_channels} control channel${last.control_channels === 1 ? '' : 's'}${last.smartnet ? `, ${last.smartnet} SmartNet` : ''}.` : '';
    const dongles = st.dongles > 1 ? 'Uses both dongles: one sweeps while the other checks.'
      : 'Uses your one dongle: it sweeps first, then checks what it found.';
    $('learn-note').textContent = [dongles, lastText].filter(Boolean).join(' ');
  }

  function renderRun() {
    const run = st.run;
    $('learn-stage').textContent = STAGES[run.stage] || run.stage;
    $('learn-left').textContent = `${mins(secondsLeft())} left`;
    $('learn-message').textContent = run.message || '';
    $('learn-strips').innerHTML = run.bands.map(id => {
      const band = st.bands.find(b => b.id === id) || { label: id };
      const sw = run.sweep[id] || { done: 0, passes: 0 };
      return `<div class="learn-strip"><span>${esc(band.label)}</span>
        <span class="learn-bar"><span style="width:${Math.round((sw.done || 0) * 100)}%"></span></span>
        <span class="learn-passes">${sw.passes || 0} pass${sw.passes === 1 ? '' : 'es'}</span></div>`;
    }).join('');
    $('learn-cands').innerHTML = run.candidates.length ? run.candidates.map(candHtml).join('')
      : '<li class="call-item-empty">No candidates yet</li>';
  }

  const candHtml = c => `
      <li class="tg-item learn-cand v-${esc(c.verdict || 'none')}">
        <span class="tg-tgid">${Number(c.freq_mhz).toFixed(5).replace(/0$/, "")}</span>
        <span class="call-info">
          <span class="call-tg">${esc(VERDICTS[c.verdict || ''] || c.verdict)}</span>
          <span class="call-bits">${c.power_db != null ? `${Number(c.power_db).toFixed(1)} dB` : ''}${c.duty != null ? ` · on ${Math.round(c.duty * 100)}% of passes` : ''}${c.detail ? ' · ' + esc(c.detail) : ''}</span>
        </span>
        ${!st?.active && ['not_p25', 'undecodable', 'error'].includes(c.verdict)
          ? `<button class="tg-action-btn learn-analog" data-freq="${esc(c.freq_mhz)}" title="Listen in analog (NFM)">Listen</button>` : ''}
      </li>`;

  let lastShown = null;
  async function renderLastRun() {
    const last = st.last;
    $('learn-lastrun').hidden = !last || !last.id;
    if (!last || !last.id) return;
    $('learn-lastmsg').textContent = last.message || '';
    if (lastShown === last.id) return;
    try {
      const rows = await api('GET', `/api/learn/runs/${encodeURIComponent(last.id)}/candidates`);
      lastShown = last.id;
      $('learn-lastcands').innerHTML = rows.length ? rows.map(candHtml).join('')
        : '<li class="call-item-empty">No always-on carriers found</li>';
    } catch (_) {}
  }

  // ── RadioReference check (server/rr_match.py) ──
  const RR_STATUS = {
    match: ['Matches RadioReference', 'ok'],
    issues: ['Matches, with differences', 'warn'],
    unconfirmed: ['Frequencies match; RR lists no system ID', 'warn'],
    different: ['Different system', 'bad'],
  };
  let rrInfo = { zip: '', signed_in: false };
  const rrOpen = new Set();          // cards with the check form open

  function rrHtml(s) {
    const r = s.rr_report;
    let out = '';
    if (r) {
      const [label, cls] = RR_STATUS[r.status] || [r.status, 'warn'];
      const tg = r.talkgroups || {};
      const when = r.checked ? new Date(r.checked * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
      const issues = (r.issues || []).slice(0, 8).map(i => `<li class="rr-${esc(i.level)}">${esc(i.text)}</li>`).join('');
      const names = (tg.names || []).slice(0, 8).map(n => `${n.tgid} ${esc(n.name)}`).join(', ');
      const imported = s.saved_rr_sid && s.saved_rr_sid === r.rr_sid;
      out += `<div class="rr-result">
        <span class="call-tg"><span class="rr-badge rr-${cls}">${esc(label)}</span>
          <a href="https://www.radioreference.com/db/sid/${Number(r.rr_sid)}" target="_blank" rel="noopener">${esc(r.rr_name)}</a></span>
        <span class="call-bits">${r.rr_location ? esc(r.rr_location) + ' · ' : ''}${(r.sites || []).filter(x => x.status !== 'not_in_rr').length} of ${(r.sites || []).length} heard site${(r.sites || []).length === 1 ? '' : 's'} on RR (RR lists ${r.rr_site_count}) ·
          ${tg.on_rr || 0} of ${tg.heard || 0} heard talkgroups named on RR (RR lists ${tg.rr_total || 0})</span>
        ${issues ? `<ul class="rr-issues">${issues}</ul>` : ''}
        ${names && !imported ? `<span class="call-bits">Import would name ${esc(names)}${(tg.names || []).length > 8 ? '…' : ''}</span>` : ''}
        <span class="call-bits">Checked ${esc(when)}${r.searched ? ' against ' + esc(r.searched) : ''}</span>
        <div class="rr-actions">
          ${r.status !== 'different' && !imported ? `<button class="rr-fetch-btn" data-act="rr-import" data-sid="${Number(r.rr_sid)}">Import from RadioReference</button>` : ''}
          ${imported ? '<span class="call-bits">Imported as a saved system.</span>' : ''}
        </div>
      </div>`;
    }
    const open = rrOpen.has(String(s.id));
    out += `<div class="rr-check">
      <button class="rr-toggle" data-act="rr-toggle">${r ? 'Check again' : 'Check against RadioReference'}</button>
      <div class="rr-form" ${open ? '' : 'hidden'}>
        ${rrInfo.signed_in ? '' : '<div class="config-hint">Sign in to RadioReference in ⚙ Settings first (Premium + app key).</div>'}
        <label class="config-label">ZIP CODE <span class="rr-hint">searches your county and state</span>
          <input class="config-input rr-zip" inputmode="numeric" maxlength="5" placeholder="85001" value="${esc(rrInfo.zip)}"></label>
        <label class="config-label">OR RADIOREFERENCE LINK / SYSTEM ID
          <input class="config-input rr-sid" placeholder="radioreference.com/db/sid/…" autocapitalize="off" spellcheck="false"></label>
        <button class="rr-fetch-btn" data-act="rr-check">Check</button>
        <div class="config-hint rr-msg"></div>
      </div>
    </div>`;
    return out;
  }

  async function renderSystems() {
    let systems = [];
    try { systems = await api('GET', '/api/learned/systems'); } catch (_) { return; }
    try { rrInfo = await api('GET', '/api/learned/rr'); } catch (_) {}
    $('learn-systems').innerHTML = systems.length ? systems.map(s => `
      <div class="svc-card learn-sys" data-id="${s.id}" data-saved="${s.system_id ?? ''}">
        <div class="learn-sys-head">
          <div class="call-info">
            <span class="call-tg">${esc(s.saved_name || s.rr_name || `System ${hex(s.wacn)}-${hex(s.sysid)}`)}</span>
            <span class="call-bits">WACN ${hex(s.wacn)} · System ${hex(s.sysid)} · NAC ${hex(s.nac)} ·
              ${s.site_count} site${s.site_count === 1 ? '' : 's'} · ${s.talkgroup_count} talkgroup${s.talkgroup_count === 1 ? '' : 's'} ·
              ${s.unit_count} unit${s.unit_count === 1 ? '' : 's'}</span>
            <span class="call-bits">${s.saved_name ? 'Saved system' : 'Not saved yet'} · ${s.source === 'learn' ? 'found by learn mode' : 'heard while scanning'}</span>
          </div>
          ${s.saved_name ? '' : `<button class="rr-fetch-btn learn-save" data-act="save">Save as system</button>`}
        </div>
        ${rrHtml(s)}
      </div>`).join('') : '<div class="config-hint learn-empty">Nothing heard yet.</div>';
  }

  function render() {
    banner();
    if (!st) return;
    $('learn-setup').hidden = st.active;
    $('learn-progress').hidden = !st.active;
    $('learn-lastrun').hidden = true;
    if (st.active) renderRun(); else { renderSetup(); renderLastRun(); }
  }

  window.onLearnStatus = s => {
    const wasActive = st?.active;
    st = s;
    render();
    if (pageOpen && wasActive && !s.active) renderSystems();
    clearInterval(tick);
    if (s.active) tick = setInterval(() => { banner(); if (pageOpen) $('learn-left').textContent = `${mins(secondsLeft())} left`; }, 15000);
  };

  async function refresh() {
    try { window.onLearnStatus(await api('GET', '/api/learn')); } catch (_) {}
  }

  async function stop(btn) {
    btn.disabled = true;
    try { window.onLearnStatus(await api('POST', '/api/learn/stop')); }
    catch (e) { $('learn-message').textContent = e.message; }
    finally { btn.disabled = false; }
  }

  $('learn-start').addEventListener('click', async () => {
    const bands = [...document.querySelectorAll('#learn-bands input:checked')].map(i => i.value);
    const btn = $('learn-start');
    btn.disabled = true;
    $('learn-note').textContent = 'Stopping OP25…';
    try {
      window.onLearnStatus(await api('POST', '/api/learn/start', { bands, minutes: Number($('learn-minutes').value) }));
    } catch (e) {
      $('learn-note').textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  });
  $('learn-stop').addEventListener('click', e => stop(e.target));

  // Save a learned system as a saved one, then offer to switch to it.
  $('learn-systems').addEventListener('click', async e => {
    const btn = e.target.closest('button');
    const card = e.target.closest('.learn-sys');
    if (!btn || !card) return;
    const id = card.dataset.id;
    if (btn.dataset.act === 'rr-toggle') {
      const form = card.querySelector('.rr-form');
      form.hidden = !form.hidden;
      if (form.hidden) rrOpen.delete(id); else rrOpen.add(id);
      return;
    }
    if (btn.dataset.act === 'rr-check') {
      const msg = card.querySelector('.rr-msg');
      btn.disabled = true;
      msg.textContent = 'Asking RadioReference… a zip search can take a minute.';
      try {
        const res = await api('POST', `/api/learned/systems/${id}/rr/check`, {
          zip: card.querySelector('.rr-zip').value.trim(),
          system: card.querySelector('.rr-sid').value.trim(),
        });
        if (!res.best) { msg.textContent = res.message; btn.disabled = false; return; }
        rrOpen.delete(id);
        await renderSystems();
      } catch (err) {
        msg.textContent = err.message;
        btn.disabled = false;
      }
      return;
    }
    btn.disabled = true;
    try {
      if (btn.dataset.act === 'rr-import') {
        const sys = await api('POST', `/api/learned/systems/${id}/rr/import`, { rr_sid: Number(btn.dataset.sid) });
        await renderSystems();
        const again = document.querySelector(`.learn-sys[data-id="${id}"] .rr-actions`);
        if (again) {
          again.innerHTML = `<button class="rr-fetch-btn" data-act="use" data-system="${sys.id}">Use ${esc(sys.name)} now</button>`;
        }
        return;
      } else if (btn.dataset.act === 'save') {
        const sys = await api('POST', `/api/learned/systems/${card.dataset.id}/save`, {});
        btn.textContent = `Use ${sys.name} now`;
        btn.dataset.act = 'use';
        btn.dataset.system = sys.id;
      } else if (btn.dataset.act === 'use') {
        await api('POST', `/api/systems/${btn.dataset.system}/activate`, {});
        await api('POST', '/api/services/op25/restart').catch(() => {});
        btn.textContent = 'In use. OP25 restarted on it.';
        return;
      }
    } catch (err) {
      btn.textContent = err.message;
    }
    btn.disabled = false;
  });

  // Carriers that aren't P25 may still be worth a listen in analog.
  document.addEventListener('click', async e => {
    const btn = e.target.closest('.learn-analog');
    if (!btn) return;
    btn.disabled = true;
    try {
      await api('POST', '/api/analog/tune', { freq_mhz: Number(btn.dataset.freq), mode: 'nbfm' });
      document.querySelector('.nav-tab[data-page="analog"]')?.click();
    } catch (err) {
      btn.textContent = err.message.slice(0, 40);
    }
    btn.disabled = false;
  });
  $('learn-banner-stop').addEventListener('click', e => stop(e.target));

  document.querySelectorAll('.nav-tab').forEach(tab => {
    tab.addEventListener('click', () => {
      pageOpen = tab.dataset.page === 'learn';
      if (pageOpen) { refresh(); renderSystems(); }
    });
  });
  refresh();
})();
