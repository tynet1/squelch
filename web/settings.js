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
  }
  window.showSettingsSection = showSection;
  tabs.forEach(t => t.addEventListener('click', () => showSection(t.dataset.sec)));
  window.onPageShown = window.onPageShown || {};
  window.onPageShown.settings = () => showSection(section);

  // ── Calls: recording and how long to keep things ──
  const el = {
    saveAudio: $('calls-save-audio'), usage: $('calls-usage'),
    keepDays: $('keep-days'), keepMb: $('keep-mb'), incDays: $('inc-keep-days'), keepStatus: $('keep-status'),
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
    const free = s.disk_free_mb != null ? ` ${fmtMb(s.disk_free_mb)} free on the disk.` : '';
    el.usage.textContent = s.enabled
      ? `Call audio uses ${fmtMb(s.audio_mb)} of ${fmtMb(s.keep_mb)}.${free}`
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

  // The Incidents tab shows once Claude is on or has made incidents.
  loadAi();
})();
