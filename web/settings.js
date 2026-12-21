'use strict';

// ── Settings page (⚙): sections, plus the Calls and Claude settings ──────────
// The System, Alerts, Units and Backup sections are driven by app.js (their
// element ids did not change when they moved here from the old sheet).
(() => {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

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

  // ── Sections ──
  const tabs = [...document.querySelectorAll('#set-tabs .set-tab')];
  const secs = [...document.querySelectorAll('#page-settings .set-sec')];
  let section = 'system';
  try { section = localStorage.getItem('squelch.settingsSection') || 'system'; } catch (_) {}
  if (!tabs.some(t => t.dataset.sec === section)) section = 'system';

  function showSection(sec) {
    section = sec;
    try { localStorage.setItem('squelch.settingsSection', sec); } catch (_) {}
    tabs.forEach(t => {
      const on = t.dataset.sec === sec;
      t.classList.toggle('active', on);
      t.setAttribute('aria-selected', String(on));
    });
    secs.forEach(s => s.classList.toggle('active', s.dataset.sec === sec));
    $('page-settings').querySelector('.set-body').scrollTop = 0;
    tabs.find(t => t.dataset.sec === sec)?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    if (sec === 'calls') { loadCalls(); loadTranscribe(); }
    if (sec === 'claude') { loadAi(); loadAiSystems().then(loadAiTalkgroups); }
    if (sec === 'nodes') loadNodes();
  }
  window.showSettingsSection = showSection;
  tabs.forEach(t => t.addEventListener('click', () => showSection(t.dataset.sec)));
  window.onPageShown = window.onPageShown || {};
  window.onPageShown.settings = () => showSection(section);

  // ── Calls: recording and how long to keep things ──
  const el = {
    saveAudio: $('calls-save-audio'), usage: $('calls-usage'),
    keepDays: $('keep-days'), keepMb: $('keep-mb'), incDays: $('inc-keep-days'), keepStatus: $('keep-status'),
    archiveRow: $('archive-row'), archiveDays: $('archive-days'), archiveNote: $('archive-note'),
    transcribe: $('calls-transcribe'), transcribeNote: $('calls-transcribe-note'),
  };
  let callSettings = null;

  const fmtMb = mb => mb >= 1000 ? `${(mb / 1000).toFixed(mb % 1000 ? 1 : 0)} GB` : `${Math.round(mb)} MB`;
  const fmtDays = d => d === 0 ? 'no limit' : d === 1 ? '1 day' : d % 365 === 0 ? `${d / 365} year${d > 365 ? 's' : ''}` : `${d} days`;

  // A value set in squelch.env may not be one of the choices: show it anyway.
  function pick(select, value, label) {
    const v = String(value);
    if (![...select.options].some(o => o.value === v)) {
      select.insertAdjacentHTML('beforeend', `<option value="${esc(v)}">${esc(label)}</option>`);
    }
    select.value = v;
  }

  async function loadCalls() {
    let s;
    try { s = await api('GET', '/api/calls/settings'); } catch (_) { return; }
    callSettings = s;
    el.saveAudio.checked = s.save_audio;
    el.saveAudio.disabled = !s.enabled;
    pick(el.keepDays, s.keep_days, fmtDays(s.keep_days));
    pick(el.keepMb, s.keep_mb, fmtMb(s.keep_mb));
    pick(el.incDays, s.incidents_keep_days, s.incidents_keep_days ? fmtDays(s.incidents_keep_days) : 'Until I delete them');
    // The archive folder (SQUELCH_ARCHIVE_DIR) is set on the server, if at all.
    el.archiveRow.hidden = el.archiveNote.hidden = !s.archive_dir;
    if (s.archive_dir) {
      pick(el.archiveDays, s.archive_days, s.archive_days ? fmtDays(s.archive_days) : 'Never');
      el.archiveNote.textContent = s.archive_error
        ? `Archive: ${s.archive_error}. Nothing is moved or deleted until it's back.`
        : s.archive_warning
          ? s.archive_warning
          : `Archive folder: ${s.archive_dir}. Archived audio still plays and doesn't count toward the space limit.`;
      el.archiveNote.classList.toggle('error-text', !!(s.archive_error || s.archive_warning));
    }
    const free = s.disk_free_mb != null ? ` ${fmtMb(s.disk_free_mb)} free on the disk.` : '';
    const lost = s.audio_lost
      ? ` ${s.audio_lost} call${s.audio_lost === 1 ? ' was' : 's were'} logged without audio because the disk was full.` : '';
    el.usage.textContent = s.enabled
      ? `Call audio uses ${fmtMb(s.audio_mb)} of ${fmtMb(s.keep_mb)}.${free}${lost}`
      : 'The call log is turned off on the server (SQUELCH_CALL_LOG=0).';
  }

  async function saveKeep(field, select, describe) {
    const v = Number(select.value);
    const was = callSettings?.[field];
    // Shorter than before deletes things now: say so first.
    const shorter = was !== undefined && (field === 'keep_mb'
      ? v < was : (v !== 0 && (was === 0 || v < was)));
    if (shorter && !confirm(describe(v))) {
      if (was !== undefined) select.value = String(was);
      return;
    }
    el.keepStatus.className = 'rr-status';
    el.keepStatus.textContent = 'Saving…';
    try {
      await api('PUT', '/api/calls/settings', { [field]: v });
      el.keepStatus.className = 'rr-status success';
      el.keepStatus.textContent = 'Saved.';
      setTimeout(() => { if (el.keepStatus.textContent === 'Saved.') el.keepStatus.textContent = ''; }, 2500);
    } catch (e) {
      el.keepStatus.className = 'rr-status error';
      el.keepStatus.textContent = e.message;
    }
    loadCalls();
  }

  el.keepDays.addEventListener('change', () => saveKeep('keep_days', el.keepDays,
    v => `Delete calls older than ${fmtDays(v)} now? Starred calls and calls in saved incidents stay.`));
  el.keepMb.addEventListener('change', () => saveKeep('keep_mb', el.keepMb,
    v => `Keep at most ${fmtMb(v)} of call audio? The oldest audio past that is deleted now (the call list stays).`));
  el.incDays.addEventListener('change', () => saveKeep('incidents_keep_days', el.incDays,
    v => `Delete incidents older than ${fmtDays(v)} now? Saved incidents stay.`));

  el.archiveDays.addEventListener('change', async () => {
    el.keepStatus.className = 'rr-status';
    el.keepStatus.textContent = 'Saving…';
    try {
      await api('PUT', '/api/calls/settings', { archive_days: Number(el.archiveDays.value) });
      el.keepStatus.className = 'rr-status success';
      el.keepStatus.textContent = 'Saved.';
    } catch (e) {
      el.keepStatus.className = 'rr-status error';
      el.keepStatus.textContent = e.message;
    }
    loadCalls();
  });

  el.saveAudio.addEventListener('change', async () => {
    try {
      await api('PUT', '/api/calls/settings', { save_audio: el.saveAudio.checked });
    } catch (e) {
      el.saveAudio.checked = !el.saveAudio.checked;
    }
    loadCalls();
  });

  // ── Transcripts (Whisper on the box) ──
  async function loadTranscribe() {
    let s;
    try { s = await api('GET', '/api/transcripts'); } catch (_) { return; }
    el.transcribe.checked = s.enabled;
    el.transcribe.disabled = !s.allowed || !s.installed;
    let note;
    if (!s.allowed) note = 'Off on this box. To use it, add SQUELCH_TRANSCRIBE=1 to squelch.env and run ./update.sh.';
    else if (!s.installed) note = 'Whisper (faster-whisper) isn’t installed yet: run ./update.sh.';
    else {
      const bits = [`Whisper ${s.model}, on this box; nothing leaves it.`,
                    `${s.done.toLocaleString()} transcribed`];
      if (s.waiting) bits.push(`${s.waiting.toLocaleString()} waiting`);
      if (s.errors) bits.push(`${s.errors} failed`);
      if (s.speed) bits.push(`last call took ${s.last_took}s (${s.speed}× real time)`);
      if (s.waiting_for_memory) bits.push('paused: the box is short of memory');
      if (s.last_error) bits.push(`last problem: ${s.last_error}`);
      note = bits.join(' · ') + '.';
    }
    el.transcribeNote.textContent = note;
  }

  el.transcribe.addEventListener('change', async () => {
    try {
      await api('PUT', '/api/transcripts', { enabled: el.transcribe.checked });
    } catch (e) {
      el.transcribe.checked = !el.transcribe.checked;
      el.transcribeNote.textContent = e.message;
      return;
    }
    loadTranscribe();
    window.onTranscribeChanged?.();
  });

  // ── Claude summaries ──
  const ai = { on: $('calls-ai-on'), note: $('calls-ai-note'), state: $('calls-ai-state'),
               cap: $('calls-ai-cap'), tgs: $('calls-ai-tgs'), system: $('ai-system'),
               search: $('ai-tg-search'), count: $('ai-tg-count') };
  const money = v => `$${v < 0.01 && v > 0 ? v.toFixed(4) : v.toFixed(2)}`;
  let aiSystem = '@active';
  let aiRows = [];

  async function loadAi() {
    let s;
    try { s = await api('GET', '/api/ai'); } catch (_) { return; }
    ai.on.checked = s.enabled;
    ai.on.disabled = !s.key_set;
    if (document.activeElement !== ai.cap) ai.cap.value = s.cap_usd;
    ai.state.textContent = !s.key_set ? '· no API key' : s.enabled
      ? `· on, ${money(s.month_usd)} of ${money(s.cap_usd)} this month` : '· off';
    let note;
    if (!s.key_set) note = 'Add ANTHROPIC_API_KEY=… to squelch.env and restart op25-web (sudo systemctl restart op25-web). The key stays on the box.';
    else {
      const bits = [`${s.model}: only transcript text of the talkgroups ticked below goes to Anthropic, never audio.`,
                    `This month ${money(s.month_usd)} (${s.month_requests} request${s.month_requests === 1 ? '' : 's'}), today ${money(s.today_usd)}.`];
      if (s.paused === 'cap') bits.push('Paused: the monthly cap is reached. It starts again on the 1st, or raise the cap.');
      if (s.paused === 'error' || s.last_error) bits.push(`Last problem: ${s.last_error}`);
      note = bits.join(' ');
    }
    ai.note.textContent = note;
    window.onAiChanged?.(s);
  }

  async function loadAiSystems() {
    let res;
    try { res = await api('GET', '/api/calls/systems'); } catch (_) { return; }
    const others = res.systems.filter(x => x.system !== res.active && x.system);
    ai.system.innerHTML = [
      `<option value="@active">${esc(res.active ? `${res.active} (in use)` : 'System in use')}</option>`,
      ...others.map(x => `<option value="${esc(x.system)}">${esc(x.system)}</option>`),
    ].join('');
    if (![...ai.system.options].some(o => o.value === aiSystem)) aiSystem = '@active';
    ai.system.value = aiSystem;
  }

  async function loadAiTalkgroups() {
    try { aiRows = await api('GET', `/api/ai/talkgroups?${new URLSearchParams({ system: aiSystem })}`); }
    catch (_) { return; }
    renderAiTalkgroups();
  }

  function renderAiTalkgroups() {
    const q = ai.search.value.trim().toLowerCase();
    const rows = q ? aiRows.filter(t => `${t.tag || ''} ${t.tgid}`.toLowerCase().includes(q)) : aiRows;
    const sent = aiRows.filter(t => t.send).length;
    ai.count.textContent = aiRows.length
      ? `${sent} of ${aiRows.length} talkgroups sent. Default: priority 1–2 talkgroups.`
      : 'Default: priority 1–2 talkgroups.';
    if (!rows.length) {
      ai.tgs.innerHTML = `<li class="config-hint">${aiRows.length ? 'No talkgroup matches.' : 'No talkgroups heard yet.'}</li>`;
      return;
    }
    ai.tgs.innerHTML = rows.map(t => `<li data-sys="${esc(t.system)}" data-tgid="${t.tgid}">
        <input type="checkbox" ${t.send ? 'checked' : ''} aria-label="Send ${esc(t.tag || t.tgid)}" />
        <span>${esc(t.tag || `TG ${t.tgid}`)} <span class="tg-def">TG ${t.tgid} · ${t.calls} call${t.calls === 1 ? '' : 's'}${t.default ? ' · priority' : ''}</span></span>
        ${t.chosen !== null && t.chosen !== undefined ? '<button data-reset title="Back to the default (priority talkgroups)">reset</button>' : ''}
      </li>`).join('');
  }

  ai.system.addEventListener('change', () => { aiSystem = ai.system.value; loadAiTalkgroups(); });
  ai.search.addEventListener('input', renderAiTalkgroups);
  ai.tgs.addEventListener('change', async e => {
    const li = e.target.closest('li');
    if (!li) return;
    try {
      await api('PUT', '/api/ai/talkgroups', { system: li.dataset.sys, tgid: Number(li.dataset.tgid), send: e.target.checked });
    } catch (_) { e.target.checked = !e.target.checked; }
    loadAiTalkgroups();
  });
  ai.tgs.addEventListener('click', async e => {
    if (!e.target.closest('[data-reset]')) return;
    const li = e.target.closest('li');
    await api('PUT', '/api/ai/talkgroups', { system: li.dataset.sys, tgid: Number(li.dataset.tgid), send: null }).catch(() => {});
    loadAiTalkgroups();
  });
  ai.on.addEventListener('change', async () => {
    try { await api('PUT', '/api/ai', { enabled: ai.on.checked }); }
    catch (e) { ai.on.checked = !ai.on.checked; ai.note.textContent = e.message; return; }
    loadAi();
  });
  ai.cap.addEventListener('change', async () => {
    const v = Number(ai.cap.value);
    try { await api('PUT', '/api/ai', { cap_usd: v }); } catch (e) { ai.note.textContent = e.message; }
    loadAi();
  });


  // ── Nodes: Central (nodes paired here) or this node's link to Central ──
  const nd = {
    title: $('nodes-title'), central: $('nodes-central'), list: $('node-list'), add: $('node-add'),
    code: $('node-code'), codeValue: $('node-code-value'), codeHelp: $('node-code-help'), codeCmd: $('node-code-cmd'),
    status: $('nodes-status'),
    uplink: $('nodes-uplink'), upState: $('uplink-state'), upForm: $('uplink-form'),
    upCentral: $('uplink-central'), upCode: $('uplink-code'), upName: $('uplink-name'),
    upPaired: $('uplink-paired-actions'), upUnpair: $('uplink-unpair'), upStatus: $('uplink-status'),
  };
  window.nodeNames = new Map();
  let codeTimer = null;

  const ago = t => {
    if (!t) return 'never';
    const s = Math.max(0, Date.now() / 1000 - t);
    if (s < 90) return 'just now';
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    if (s < 86400 * 2) return `${Math.round(s / 3600)} h ago`;
    return `${Math.round(s / 86400)} days ago`;
  };

  function nodeHtml(n) {
    const playing = n.live?.status?.tgid ? ` · on ${esc(n.live.status.tgid_tag || `TG ${n.live.status.tgid}`)}` : '';
    const state = n.revoked ? '<span class="node-dot off"></span>Removed'
      : n.live ? `<span class="node-dot on"></span>Connected${playing}`
      : n.online ? '<span class="node-dot on"></span>Online'
      : `<span class="node-dot"></span>Offline · last seen ${esc(ago(n.last_seen))}`;
    const bits = [
      `${n.calls.toLocaleString()} call${n.calls === 1 ? '' : 's'} here`,
      n.backlog ? `${n.backlog.toLocaleString()} waiting to send` : '',
      n.clock_offset != null && Math.abs(n.clock_offset) > 5 ? `clock off by ${Math.round(n.clock_offset)} s` : '',
      n.version ? `v${esc(n.version)}` : '',
      n.url ? esc(n.url.replace(/^https?:\/\//, '')) : 'no address for live audio (set SQUELCH_NODE_URL on the node)',
    ].filter(Boolean).join(' · ');
    return `<li class="node-row ${n.revoked ? 'is-revoked' : ''}" data-id="${esc(n.id)}">
      <div class="node-main">
        <div class="node-name">${esc(n.name)}</div>
        <div class="node-sub">${state}</div>
        <div class="node-sub">${bits}</div>
      </div>
      <div class="node-actions">
        ${n.revoked ? '<button class="muted-clear-btn" data-act="restore">Restore</button>'
          : `<button class="muted-clear-btn" data-act="rename">Rename</button>${n.live
              ? '<button class="muted-clear-btn" data-act="rekey" title="Give the node a new secret">New key</button>' : ''}<button class="muted-clear-btn" data-act="remove">Remove</button>`}
      </div>
    </li>`;
  }

  async function loadNodes() {
    let d;
    try { d = await api('GET', '/api/nodes'); } catch (_) { return; }
    window.nodeNames = new Map(d.nodes.map(n => [n.id, n.name]));
    const isNode = d.role === 'node';
    nd.central.hidden = isNode;
    nd.uplink.hidden = !isNode;
    nd.title.textContent = isNode ? 'Central' : 'Nodes';
    if (isNode) return loadUplink();
    nd.list.innerHTML = d.nodes.length ? d.nodes.map(nodeHtml).join('')
      : '<li class="call-item-empty">No nodes yet. Press Add node, then enter the code on the node.</li>';
  }

  async function loadUplink() {
    let u;
    try { u = await api('GET', '/api/uplink'); } catch (_) { return; }
    nd.upForm.hidden = u.paired;
    nd.upPaired.hidden = !u.paired;
    if (!u.paired) {
      nd.upState.innerHTML = '<div class="config-hint">Not paired yet. On Central, open Settings → Nodes → Add node, then enter its address and the code here.</div>';
      if (!nd.upName.value) nd.upName.value = '';
      return;
    }
    const state = u.refused ? '<span class="node-dot off"></span>Central refused this node. Pair it again.'
      : u.online ? `<span class="node-dot on"></span>Connected${u.control ? ' · live link up (Central can follow this box on Monitor)' : ''}`
      : `<span class="node-dot"></span>Can't reach Central${u.last_error ? `: ${esc(u.last_error)}` : ''}. Calls are kept here until it's back.`;
    nd.upState.innerHTML = `
      <div class="node-name">${esc(u.name || 'This node')} → ${esc(u.central_url)}</div>
      <div class="node-sub">${state}</div>
      <div class="node-sub">${waiting(u.unsent)} · last sent ${esc(ago(u.last_upload))}</div>
      ${u.audio_unreadable ? `<div class="node-sub error-text">${u.audio_unreadable.toLocaleString()} recording${u.audio_unreadable === 1 ? '' : 's'} can't be read from disk; Squelch keeps trying.</div>` : ''}`;
  }

  // What the node still owes Central: whole calls, and audio Central lacks.
  function waiting(n) {
    if (!n || (!n.calls && !n.audio)) return 'Every call is on Central';
    const parts = [];
    if (n.calls) parts.push(`${n.calls.toLocaleString()} call${n.calls === 1 ? '' : 's'}`);
    if (n.audio) parts.push(`audio for ${n.audio.toLocaleString()} more`);
    return `${parts.join(' and ')} waiting to send (${fmtMb(n.bytes / 1048576)})`;
  }

  nd.add.addEventListener('click', async () => {
    nd.status.textContent = '';
    let c;
    try { c = await api('POST', '/api/nodes/pairing-code'); }
    catch (e) { nd.status.textContent = e.message; nd.status.className = 'rr-status error'; return; }
    nd.code.hidden = false;
    nd.codeValue.textContent = c.code;
    nd.codeCmd.textContent = `./venv/bin/python -m server.uplink pair ${location.origin} ${c.code} --name "Car"`;
    const until = Date.now() + c.ttl * 1000;
    clearInterval(codeTimer);
    const tick = () => {
      const left = Math.round((until - Date.now()) / 1000);
      if (left <= 0) {
        clearInterval(codeTimer);
        nd.codeHelp.textContent = 'This code has expired. Press Add node for a new one.';
        nd.codeValue.classList.add('expired');
        return;
      }
      nd.codeValue.classList.remove('expired');
      nd.codeHelp.textContent = `On the node, open Settings → Central and enter ${location.origin} and this code, `
        + `or run the command below in its Squelch folder. Works once, for ${Math.ceil(left / 60)} more min.`;
    };
    tick();
    codeTimer = setInterval(() => { tick(); loadNodes(); }, 5000);
  });

  nd.list.addEventListener('click', async e => {
    const btn = e.target.closest('button[data-act]');
    if (!btn) return;
    const li = btn.closest('li');
    const id = li.dataset.id;
    const name = li.querySelector('.node-name').textContent;
    try {
      if (btn.dataset.act === 'rename') {
        const v = prompt('Name for this node', name);
        if (!v || !v.trim() || v.trim() === name) return;
        await api('PUT', `/api/nodes/${encodeURIComponent(id)}`, { name: v.trim() });
      } else if (btn.dataset.act === 'remove') {
        if (!confirm(`Remove ${name}? It can't send calls any more until it pairs again. Its calls stay here.`)) return;
        await api('PUT', `/api/nodes/${encodeURIComponent(id)}`, { revoked: true });
      } else if (btn.dataset.act === 'rekey') {
        if (!confirm(`Give ${name} a new secret? Its old one stops working once it has saved the new one.`)) return;
        await api('POST', `/api/nodes/${encodeURIComponent(id)}/rekey`);
        nd.status.textContent = `${name} has a new secret.`;
        nd.status.className = 'rr-status success';
      } else if (btn.dataset.act === 'restore') {
        await api('PUT', `/api/nodes/${encodeURIComponent(id)}`, { revoked: false });
      }
    } catch (err) { nd.status.textContent = err.message; nd.status.className = 'rr-status error'; }
    loadNodes();
  });

  nd.upForm.addEventListener('submit', async e => {
    e.preventDefault();
    nd.upStatus.textContent = 'Pairing…';
    nd.upStatus.className = 'rr-status';
    try {
      await api('POST', '/api/uplink/pair', {
        central_url: nd.upCentral.value.trim(), code: nd.upCode.value.trim(), name: nd.upName.value.trim(),
      });
      nd.upStatus.textContent = 'Paired. Calls on this box are on their way to Central.';
      nd.upStatus.className = 'rr-status success';
      nd.upCode.value = '';
    } catch (err) { nd.upStatus.textContent = err.message; nd.upStatus.className = 'rr-status error'; }
    loadUplink();
  });

  nd.upUnpair.addEventListener('click', async () => {
    if (!confirm('Unpair from Central? Calls stop going up until you pair again. Central keeps what it has.')) return;
    await api('POST', '/api/uplink/unpair').catch(() => {});
    nd.upStatus.textContent = '';
    loadUplink();
  });

  // Keep the list fresh while it's on screen.
  setInterval(() => {
    if (section === 'nodes' && !document.hidden && $('page-settings').classList.contains('active')) loadNodes();
  }, 15000);
  // Node names for the Calls tab.
  loadNodes();

  // The Incidents tab shows once Claude is on or has made incidents.
  loadAi();
})();
