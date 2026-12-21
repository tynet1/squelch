// System editor: every part of a saved system — name, type, IDs, sites and
// their frequencies, talkgroups — plus what Squelch heard over the air.
// Opens over everything from ⚙ → Saved systems → Edit (or + New system).
// Uses api(), escHtml, loadSystems, setListEntry and the mute/alert lists
// from app.js.
(() => {
  const $ = id => document.getElementById(id);
  const root = $('sys-editor');
  const PAGE = 200;            // talkgroup rows drawn at a time
  const USE = { d: 'Control', a: 'Alt control', '': 'Voice' };
  const ENC = ['Clear', 'Partly encrypted', 'Encrypted'];

  let sys = null;              // the system as the server last sent it
  let tgs = [];                // its talkgroups
  let heard = [];              // heard over the air, not in the system
  let shown = PAGE;
  let openTg = null;           // tgid whose details are open
  let newSite = false;         // an unsaved "Add site" card is open
  let lastFocus = null;
  let toastTimer = 0;

  // ── helpers ──
  const mhz = f => Number(f).toFixed(6).replace(/0+$/, '').replace(/\.$/, '.0');
  const siteName = s => {
    const num = [s.rfss, s.site_number].filter(Boolean).join('-');
    return [num && `Site ${num}`, s.description].filter(Boolean).join(' · ') || 'Site';
  };
  function toast(text, error = false) {
    const el = $('ed-toast');
    el.textContent = text;
    el.className = 'ed-toast show' + (error ? ' error' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = 'ed-toast'; }, error ? 5000 : 2200);
  }
  // What an edit did to OP25, from the server's "result".
  function showResult(result, what = 'Saved') {
    if (!result || !result.in_use) return toast(what);
    if (result.restart_needed) {
      $('ed-banner-text').textContent =
        'This system is in use. Control channels, NAC, name or modulation changed: restart OP25 to use them.';
      $('ed-banner').hidden = false;
      return toast(what);
    }
    toast(result.applied ? `${what} · OP25 updated` : `${what} · OP25 picks it up when it starts`);
  }
  async function call(method, url, body, what) {
    try {
      const r = await api(method, url, body);
      return r;
    } catch (e) {
      toast(e.message, true);
      throw e;
    }
  }
  function twoTap(btn, label, armedLabel, fn) {
    btn.addEventListener('click', ev => {
      ev.preventDefault();
      if (btn.dataset.armed !== '1') {
        btn.dataset.armed = '1';
        btn.textContent = armedLabel;
        setTimeout(() => { btn.dataset.armed = ''; btn.textContent = label; }, 3000);
        return;
      }
      btn.dataset.armed = '';
      btn.textContent = label;
      fn();
    });
  }

  // ── open / close ──
  async function open(id, section = 'general') {
    lastFocus = document.activeElement;
    try {
      const [s, t, h] = await Promise.all([
        api('GET', `/api/systems/${id}`),
        api('GET', `/api/systems/${id}/talkgroups`),
        api('GET', `/api/systems/${id}/heard`).catch(() => []),
      ]);
      sys = s; tgs = t; heard = h;
    } catch (e) {
      alert(e.message);
      return;
    }
    shown = PAGE; openTg = null; newSite = false;
    $('ed-banner').hidden = true;
    $('ed-tg-search').value = '';
    $('ed-tg-filter').value = '';
    root.hidden = false;
    document.body.classList.add('editor-open');
    showSection(section);
    renderAll();
    $('ed-done').focus();
  }

  function dirty() {
    return !$('ed-general-save').disabled || !!root.querySelector('.ed-site.dirty');
  }

  function close() {
    root.hidden = true;
    document.body.classList.remove('editor-open');
    sys = null;
    if (typeof loadSystems === 'function') loadSystems();
    if (typeof refreshTgList === 'function') refreshTgList();
    lastFocus?.focus?.();
  }

  const doneBtn = $('ed-done');
  doneBtn.addEventListener('click', () => {
    // Two taps to leave unsaved changes (confirm() blocks home-screen apps on iPad).
    if (dirty() && doneBtn.dataset.armed !== '1') {
      doneBtn.dataset.armed = '1';
      doneBtn.textContent = 'Discard changes?';
      setTimeout(() => { doneBtn.dataset.armed = ''; doneBtn.textContent = 'Done'; }, 3000);
      return;
    }
    doneBtn.dataset.armed = '';
    doneBtn.textContent = 'Done';
    close();
  });
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Escape' && !root.hidden) doneBtn.click();
  });

  function showSection(sec) {
    root.querySelectorAll('.ed-tab').forEach(b => b.classList.toggle('active', b.dataset.sec === sec));
    root.querySelectorAll('.ed-sec').forEach(s => s.classList.toggle('active', s.dataset.sec === sec));
    root.querySelector('.ed-body').scrollTop = 0;
  }
  $('ed-tabs').addEventListener('click', ev => {
    const b = ev.target.closest('.ed-tab');
    if (b) showSection(b.dataset.sec);
  });

  // Replace the system with what the server sent back after an edit.
  function took(s) {
    const result = s.result;
    delete s.result;
    sys = s;
    renderHeader();
    renderGeneral();
    renderSites();
    return result;
  }

  function renderAll() {
    $('ed-tg-filter').querySelector('[value=edited]').hidden = !sys.rr_sid;
    renderHeader();
    renderGeneral();
    renderSites();
    renderHeard();
    renderTgs();
  }

  function renderHeader() {
    $('ed-title').textContent = sys.name;
    const bits = [sys.system_type, sys.location].filter(Boolean);
    $('ed-sub').textContent = bits.join(' · ') || (sys.source === 'radioreference' ? 'RadioReference' : 'Entered by hand');
    $('ed-inuse').hidden = !sys.active;
    $('ed-count-sites').textContent = sys.sites.length || '';
    $('ed-count-tgs').textContent = tgs.length || '';
  }

  // ── General ──
  const form = $('ed-general');
  const SOURCE = { radioreference: 'From RadioReference', manual: 'Entered by hand', learned: 'Learned over the air' };
  const FIELD_NAMES = { name: 'name', system_type: 'type', flavor: 'flavor', location: 'location',
                        wacn: 'WACN', sysid: 'system ID' };

  function renderGeneral() {
    for (const k of ['name', 'system_type', 'flavor', 'location', 'wacn', 'sysid', 'modulation', 'notes']) {
      form.elements[k].value = sys[k] ?? '';
    }
    $('ed-general-save').disabled = true;
    const when = new Date(sys.updated_at * 1000).toLocaleString();
    let src = SOURCE[sys.source] || sys.source;
    if (sys.rr_sid) src += ` (RR system ${sys.rr_sid})`;
    src += ` · changed ${when}`;
    const edited = (sys.edited || '').split(',').filter(Boolean).map(f => FIELD_NAMES[f] || f);
    if (edited.length) src += ` · your ${edited.join(', ')} kept on refresh`;
    $('ed-source').textContent = src;

    $('ed-use-site').innerHTML = sys.sites.map(s => {
      const cc = s.freqs.find(f => f.use === 'd') || s.freqs.find(f => f.use === 'a');
      return `<option value="${s.id}" ${s.id === sys.active_site_id ? 'selected' : ''}>${
        escHtml(siteName(s))}${cc ? ` (${mhz(cc.freq_mhz)})` : ' (no control channel)'}</option>`;
    }).join('') || '<option value="">No sites yet</option>';
    $('ed-use').textContent = sys.active ? 'Switch site' : 'Use this system';
    $('ed-use').disabled = !sys.sites.length;
    $('ed-rr').hidden = !sys.rr_sid;
  }
  form.addEventListener('input', () => { $('ed-general-save').disabled = false; });
  form.addEventListener('change', () => { $('ed-general-save').disabled = false; });
  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    const body = {};
    for (const k of ['name', 'system_type', 'flavor', 'location', 'wacn', 'sysid', 'modulation', 'notes']) {
      body[k] = form.elements[k].value;
    }
    $('ed-general-save').disabled = true;
    try {
      showResult(took(await call('PATCH', `/api/systems/${sys.id}`, body)));
    } catch (_) {
      $('ed-general-save').disabled = false;
    }
  });

  api('GET', '/api/system-types').then(types => {
    $('ed-types').innerHTML = types.map(t => `<option value="${escHtml(t)}"></option>`).join('');
  }).catch(() => {});

  $('ed-use').addEventListener('click', async () => {
    try {
      await call('POST', `/api/systems/${sys.id}/activate`, { site_id: Number($('ed-use-site').value) || null });
      took(await api('GET', `/api/systems/${sys.id}`));
      $('ed-banner-text').textContent = 'Written for OP25. Restart OP25 to listen to it.';
      $('ed-banner').hidden = false;
      toast('In use');
    } catch (_) {}
  });

  $('ed-rr-refresh').addEventListener('click', async ev => {
    const discard = $('ed-rr-discard').checked;
    ev.target.disabled = true;
    ev.target.textContent = 'Refreshing…';
    try {
      const s = await call('POST', '/api/rr/import', { system: String(sys.rr_sid), discard_edits: discard });
      s.learned_sites = sys.learned_sites;
      const result = took(s);
      tgs = await api('GET', `/api/systems/${sys.id}/talkgroups`);
      renderTgs();
      $('ed-rr-discard').checked = false;
      showResult(result, discard ? 'Refreshed, your edits dropped' : 'Refreshed, your edits kept');
    } catch (_) {
    } finally {
      ev.target.disabled = false;
      ev.target.textContent = 'Refresh from RadioReference';
    }
  });

  twoTap($('ed-delete'), 'Delete system', 'Tap again to delete', async () => {
    try {
      await call('DELETE', `/api/systems/${sys.id}`);
      close();
    } catch (_) {}
  });

  // ── Sites ──
  function freqRow(f = { freq_mhz: '', use: '', lcn: null }) {
    return `<div class="ed-freq">
      <input class="config-input ed-mono" data-k="freq" inputmode="decimal" placeholder="MHz" aria-label="Frequency, MHz"
        value="${f.freq_mhz === '' ? '' : mhz(f.freq_mhz)}" />
      <select class="config-input" data-k="use" aria-label="Use">
        ${Object.entries(USE).map(([v, t]) => `<option value="${v}" ${f.use === v ? 'selected' : ''}>${t}</option>`).join('')}
      </select>
      <input class="config-input ed-mono" data-k="lcn" inputmode="numeric" placeholder="LCN" aria-label="Logical channel number"
        value="${f.lcn ?? ''}" />
      <button class="ed-x" type="button" aria-label="Remove frequency">✕</button>
    </div>`;
  }

  function siteCard(s) {
    const isNew = !s.id;
    const ccs = s.freqs.filter(f => f.use === 'd' || f.use === 'a').map(f => mhz(f.freq_mhz));
    const voice = s.freqs.length - ccs.length;
    const badges = [
      s.id && s.id === sys.active_site_id && sys.active ? '<span class="system-badge">IN USE</span>' : '',
      s.edited && sys.rr_sid ? `<span class="ed-badge">${s.rr_site_id ? 'Edited' : 'Added'}</span>` : '',
    ].join('');
    const el = document.createElement('details');
    el.className = 'ed-site';
    el.open = isNew;
    if (s.id) el.dataset.id = s.id;
    el.innerHTML = `
      <summary>
        <span class="ed-site-name">${escHtml(isNew ? 'New site' : siteName(s))}</span>${badges}
        <span class="ed-site-meta">${ccs.length ? `CC ${escHtml(ccs.join(', '))}` : 'no control channel'}${
          voice ? ` · ${voice} voice` : ''}${s.nac ? ` · NAC ${escHtml(s.nac)}` : ''}</span>
      </summary>
      <form class="ed-form" autocomplete="off">
        <label class="ed-field"><span>RFSS</span><input name="rfss" class="config-input ed-mono" maxlength="10" value="${escHtml(s.rfss || '')}" /></label>
        <label class="ed-field"><span>Site number</span><input name="site_number" class="config-input ed-mono" maxlength="10" value="${escHtml(s.site_number || '')}" /></label>
        <label class="ed-field"><span>NAC (hex)</span><input name="nac" class="config-input ed-mono" maxlength="5" autocapitalize="characters" spellcheck="false" value="${escHtml(s.nac || '')}" /></label>
        <label class="ed-field ed-wide"><span>Description</span><input name="description" class="config-input" maxlength="100" value="${escHtml(s.description || '')}" /></label>
        <label class="ed-field"><span>Latitude</span><input name="lat" class="config-input ed-mono" inputmode="decimal" value="${s.lat ?? ''}" /></label>
        <label class="ed-field"><span>Longitude</span><input name="lon" class="config-input ed-mono" inputmode="decimal" value="${s.lon ?? ''}" /></label>
        <label class="ed-field"><span>Range (mi)</span><input name="range_mi" class="config-input ed-mono" inputmode="decimal" value="${s.range_mi ?? ''}" /></label>
        <label class="ed-check ed-wide"><input type="checkbox" name="tdma_cc" ${s.tdma_cc ? 'checked' : ''} /> TDMA control channel (Phase II)</label>
        <div class="ed-wide">
          <div class="ed-freq-head"><span>Frequency</span><span>Use</span><span>LCN</span><span></span></div>
          <div class="ed-freqs">${s.freqs.map(freqRow).join('')}</div>
          <div class="ed-row">
            <button class="ed-chip ed-add-freq" type="button">+ Frequency</button>
            <button class="ed-chip ed-paste-toggle" type="button">Paste several…</button>
          </div>
          <div class="ed-paste" hidden>
            <textarea class="config-textarea" rows="4" placeholder="One per line, MHz. The first is the control channel if the site has none."></textarea>
            <button class="ed-chip ed-paste-add" type="button">Add these as voice</button>
            <button class="ed-chip ed-paste-cc" type="button">Add as control</button>
          </div>
        </div>
        <div class="ed-row ed-wide">
          <button class="rr-fetch-btn ed-site-save" type="submit">${isNew ? 'Add site' : 'Save site'}</button>
          ${isNew ? '<button class="muted-clear-btn ed-site-cancel" type="button">Cancel</button>'
                  : '<button class="muted-clear-btn ed-site-delete" type="button">Delete site</button>'}
        </div>
      </form>`;

    const f = el.querySelector('form');
    const freqs = el.querySelector('.ed-freqs');
    const markDirty = () => el.classList.add('dirty');
    f.addEventListener('input', markDirty);
    f.addEventListener('change', markDirty);
    freqs.addEventListener('click', ev => {
      if (ev.target.closest('.ed-x')) { ev.target.closest('.ed-freq').remove(); markDirty(); }
    });
    el.querySelector('.ed-add-freq').addEventListener('click', () => {
      freqs.insertAdjacentHTML('beforeend', freqRow({ freq_mhz: '', use: freqs.children.length ? '' : 'd', lcn: null }));
      freqs.lastElementChild.querySelector('input').focus();
      markDirty();
    });
    el.querySelector('.ed-paste-toggle').addEventListener('click', () => {
      const p = el.querySelector('.ed-paste');
      p.hidden = !p.hidden;
      if (!p.hidden) p.querySelector('textarea').focus();
    });
    const pasteAdd = use => {
      const ta = el.querySelector('.ed-paste textarea');
      const nums = ta.value.split(/[\s,;]+/).map(Number).filter(n => n > 25 && n < 1300);
      if (!nums.length) return toast('No frequencies in MHz found', true);
      const hasCC = [...freqs.querySelectorAll('[data-k=use]')].some(x => x.value === 'd');
      nums.forEach((n, i) => freqs.insertAdjacentHTML('beforeend', freqRow({
        freq_mhz: n, lcn: null, use: use === 'cc' ? (i === 0 && !hasCC ? 'd' : 'a') : (i === 0 && !hasCC && !freqs.children.length ? 'd' : '') })));
      ta.value = '';
      el.querySelector('.ed-paste').hidden = true;
      markDirty();
    };
    el.querySelector('.ed-paste-add').addEventListener('click', () => pasteAdd('voice'));
    el.querySelector('.ed-paste-cc').addEventListener('click', () => pasteAdd('cc'));

    f.addEventListener('submit', async ev => {
      ev.preventDefault();
      const num = name => {
        const v = f.elements[name].value.trim();
        return v === '' ? null : Number(v);
      };
      const body = {
        rfss: f.elements.rfss.value, site_number: f.elements.site_number.value,
        nac: f.elements.nac.value, description: f.elements.description.value,
        lat: num('lat'), lon: num('lon'), range_mi: num('range_mi'), tdma_cc: f.elements.tdma_cc.checked,
        freqs: [],
      };
      for (const k of ['lat', 'lon', 'range_mi']) {
        if (Number.isNaN(body[k])) return toast(`${f.elements[k].closest('label').textContent.trim()} isn't a number`, true);
      }
      for (const row of freqs.querySelectorAll('.ed-freq')) {
        const v = row.querySelector('[data-k=freq]').value.trim();
        if (!v) continue;
        const freq = Number(v);
        if (!(freq > 0)) return toast(`${v} isn't a frequency in MHz`, true);
        const lcn = row.querySelector('[data-k=lcn]').value.trim();
        body.freqs.push({ freq_mhz: freq, use: row.querySelector('[data-k=use]').value, lcn: lcn === '' ? null : Number(lcn) });
      }
      if (!body.freqs.some(x => x.use === 'd' || x.use === 'a')) {
        toast('Saved without a control channel: OP25 can\'t use this site until it has one.', true);
      }
      try {
        const r = isNew
          ? await call('POST', `/api/systems/${sys.id}/sites`, body)
          : await call('PUT', `/api/systems/${sys.id}/sites/${s.id}`, body);
        if (isNew) newSite = false;
        showResult(took(r), isNew ? 'Site added' : 'Site saved');
      } catch (_) {}
    });
    el.querySelector('.ed-site-cancel')?.addEventListener('click', () => { newSite = false; renderSites(); });
    const del = el.querySelector('.ed-site-delete');
    if (del) twoTap(del, 'Delete site', 'Tap again to delete', async () => {
      try { showResult(took(await call('DELETE', `/api/systems/${sys.id}/sites/${s.id}`)), 'Site deleted'); } catch (_) {}
    });
    return el;
  }

  function renderSites() {
    const box = $('ed-sites');
    const openIds = new Set([...box.querySelectorAll('.ed-site[open]')].map(e => e.dataset.id).filter(Boolean));
    box.innerHTML = '';
    if (newSite) box.appendChild(siteCard({ freqs: [], edited: 1 }));
    sys.sites.forEach(s => {
      const card = siteCard(s);
      if (openIds.has(String(s.id))) card.open = true;
      box.appendChild(card);
    });
    if (!sys.sites.length && !newSite) {
      box.innerHTML = '<div class="ed-empty">No sites yet. Add one with its control channel so OP25 can use this system.</div>';
    }
    renderHeardSites();
  }
  $('ed-add-site').addEventListener('click', () => {
    newSite = true;
    renderSites();
    $('ed-sites').querySelector('.ed-site input')?.focus();
  });

  // Sites heard over the air (learn mode, or neighbours a control channel
  // announced) that the system doesn't list yet.
  function renderHeardSites() {
    const have = new Set(sys.sites.map(s => `${Number(s.rfss)}-${Number(s.site_number)}`));
    const rows = (sys.learned_sites || []).filter(x => x.cc_mhz && !have.has(`${x.rfss}-${x.site}`));
    const box = $('ed-heard-sites');
    if (!rows.length) { box.innerHTML = ''; return; }
    box.innerHTML = `<div class="ed-sec-title ed-sub-title">Heard over the air, not listed</div>
      <ul class="ed-heard-list">${rows.map(x => `<li>
        <span><b>Site ${escHtml(x.rfss)}-${escHtml(x.site)}</b> · ${escHtml([x.cc_mhz, ...(x.alt_cc ? x.alt_cc.split(',') : [])].join(', '))}${x.nac ? ` · NAC ${x.nac.toString(16).toUpperCase()}` : ''}
          <span class="ed-dim">${x.source === 'decoded' ? 'decoded' : 'announced by a neighbour'}</span></span>
        <button class="ed-chip" data-learned="${x.id}">Add</button></li>`).join('')}</ul>`;
    box.querySelectorAll('[data-learned]').forEach(b => b.addEventListener('click', async () => {
      b.disabled = true;
      try { showResult(took(await call('POST', `/api/systems/${sys.id}/sites/learned/${b.dataset.learned}`)), 'Site added'); }
      catch (_) { b.disabled = false; }
    }));
  }

  // ── Talkgroups ──
  const list = $('ed-tg-list');

  function filtered() {
    const q = $('ed-tg-search').value.trim().toLowerCase();
    const f = $('ed-tg-filter').value;
    return tgs.filter(t => {
      if (f === 'locked' && !t.lockout && !t.global_lock) return false;
      if (f === 'prio' && t.priority > 2) return false;
      if (f === 'edited' && !t.edited && !t.local) return false;
      if (f === 'enc' && !t.encrypted) return false;
      if (f === 'noname' && (t.alpha || t.description)) return false;
      if (!q) return true;
      return String(t.tgid).includes(q) || (t.alpha || '').toLowerCase().includes(q)
        || (t.description || '').toLowerCase().includes(q) || (t.category || '').toLowerCase().includes(q);
    });
  }

  function tgRow(t) {
    const muted = typeof muteList !== 'undefined' && muteList.has(t.tgid);
    const alerting = typeof alertList !== 'undefined' && alertList.has(t.tgid);
    // Only an RR system has anything to tell apart from your own changes.
    const changed = !sys.rr_sid ? '' : t.local ? 'Added by you' : t.edited ? 'Changed by you' : '';
    const prio = [1, 2, 3, 4, 5, 6, 7, 8, 9].map(p => `<option value="${p}" ${t.priority === p ? 'selected' : ''}>P${p}</option>`).join('');
    const open = openTg === t.tgid;
    const locked = t.lockout || t.global_lock;
    return `<li class="ed-tg${locked ? ' locked' : ''}${open ? ' open' : ''}" data-tgid="${t.tgid}">
      <div class="ed-tg-main">
        <span class="ed-tg-id">${t.tgid}${changed ? `<i class="ed-dot" title="${changed}"></i>` : ''}</span>
        <input class="config-input ed-tg-name" data-k="alpha" value="${escHtml(t.alpha)}" placeholder="${escHtml(t.description || 'No name')}"
          maxlength="64" aria-label="Name of talkgroup ${t.tgid}" />
        <select class="config-input ed-tg-prio" data-k="priority" aria-label="Priority">${prio}</select>
        <button class="ed-lock${locked ? ' on' : ''}" data-act="lock" aria-pressed="${!!locked}"
          title="${t.global_lock ? 'On the Lockout list for every system: tap to unlock'
                 : locked ? 'Locked out: tap to unlock' : 'Lock out'}">${locked ? 'Locked' : 'Lock'}</button>
        <button class="ed-more-btn" data-act="more" aria-expanded="${open}" aria-label="More for talkgroup ${t.tgid}">⋯</button>
      </div>
      ${open ? `<div class="ed-tg-more">
        <label class="ed-field ed-wide"><span>Description</span>
          <input class="config-input" data-k="description" value="${escHtml(t.description)}" maxlength="200" /></label>
        <label class="ed-field"><span>Category</span>
          <input class="config-input" data-k="category" value="${escHtml(t.category)}" maxlength="64" /></label>
        <label class="ed-field"><span>Mode</span>
          <input class="config-input ed-mono" data-k="mode" value="${escHtml(t.mode)}" maxlength="8" placeholder="D, DE, T…" /></label>
        <label class="ed-field"><span>Encryption</span>
          <select class="config-input" data-k="encrypted">${ENC.map((e, i) => `<option value="${i}" ${t.encrypted === i ? 'selected' : ''}>${e}</option>`).join('')}</select></label>
        <div class="ed-row ed-wide">
          <button class="ed-chip${muted ? ' on' : ''}" data-act="mute">${muted ? 'Muted' : 'Mute'}</button>
          <button class="ed-chip${alerting ? ' on' : ''}" data-act="alert">${alerting ? 'Alerting' : 'Alert me'}</button>
          <span class="ed-dim">${changed}</span>
          <button class="muted-clear-btn" data-act="delete">Delete</button>
        </div>
        <div class="ed-hint ed-wide">Mute and alerts follow the talkgroup number on every system.</div>
      </div>` : ''}
    </li>`;
  }

  function renderTgs() {
    const rows = filtered();
    const total = tgs.length;
    $('ed-tg-count').textContent = rows.length === total
      ? `${total} talkgroup${total === 1 ? '' : 's'}`
      : `${rows.length} of ${total} shown`;
    $('ed-bulk').querySelectorAll('button, select').forEach(b => { b.disabled = !rows.length; });
    list.innerHTML = rows.length
      ? rows.slice(0, shown).map(tgRow).join('')
      : `<li class="ed-empty">${total ? 'No matches' : 'No talkgroups yet. Add them above, import from RadioReference, or add ones Squelch heard.'}</li>`;
    $('ed-tg-more').hidden = rows.length <= shown;
    $('ed-tg-more').textContent = `Show more (${rows.length - shown} left)`;
    $('ed-count-tgs').textContent = total || '';
  }

  function redrawRow(tgid) {
    const t = tgs.find(x => x.tgid === tgid);
    const li = list.querySelector(`.ed-tg[data-tgid="${tgid}"]`);
    if (!t || !li) return;
    li.outerHTML = tgRow(t);
  }

  async function patchTg(tgid, body, what = 'Saved') {
    try {
      const r = await call('PATCH', `/api/systems/${sys.id}/talkgroups/${tgid}`, body);
      const i = tgs.findIndex(x => x.tgid === tgid);
      if (i >= 0) tgs[i] = r.talkgroup;
      showResult(r.result, what);
    } catch (_) {}
    redrawRow(tgid);
  }

  let searchTimer = 0;
  $('ed-tg-search').addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { shown = PAGE; renderTgs(); }, 150);
  });
  $('ed-tg-filter').addEventListener('change', () => { shown = PAGE; renderTgs(); });
  $('ed-tg-more').addEventListener('click', () => { shown += PAGE; renderTgs(); });

  list.addEventListener('change', ev => {
    const el = ev.target.closest('[data-k]');
    const li = ev.target.closest('.ed-tg');
    if (!el || !li) return;
    const k = el.dataset.k;
    const v = (k === 'priority' || k === 'encrypted') ? Number(el.value) : el.value;
    patchTg(Number(li.dataset.tgid), { [k]: v });
  });
  // Enter in a name box saves it (blur fires "change").
  list.addEventListener('keydown', ev => {
    if (ev.key === 'Enter' && ev.target.matches('input[data-k]')) { ev.preventDefault(); ev.target.blur(); }
  });
  list.addEventListener('click', async ev => {
    const btn = ev.target.closest('[data-act]');
    const li = ev.target.closest('.ed-tg');
    if (!btn || !li) return;
    const tgid = Number(li.dataset.tgid);
    const t = tgs.find(x => x.tgid === tgid);
    const tag = t.alpha || t.description || String(tgid);
    switch (btn.dataset.act) {
      case 'more':
        openTg = openTg === tgid ? null : tgid;
        renderTgs();
        break;
      case 'lock': {
        const locked = t.lockout || t.global_lock;
        await patchTg(tgid, { lockout: !locked }, locked ? 'Unlocked' : 'Locked out');
        break;
      }
      case 'mute':
        await setListEntry('mute', tgid, tag, !muteList.has(tgid));
        redrawRow(tgid);
        break;
      case 'alert':
        await setListEntry('alert', tgid, tag, !alertList.has(tgid));
        redrawRow(tgid);
        break;
      case 'delete':
        if (btn.dataset.armed !== '1') {
          btn.dataset.armed = '1';
          btn.textContent = 'Tap again to delete';
          setTimeout(() => { if (btn.isConnected) { btn.dataset.armed = ''; btn.textContent = 'Delete'; } }, 3000);
          return;
        }
        try {
          const r = await call('DELETE', `/api/systems/${sys.id}/talkgroups/${tgid}`);
          tgs = tgs.filter(x => x.tgid !== tgid);
          openTg = null;
          renderTgs();
          showResult(r.result, `Talkgroup ${tgid} deleted`);
        } catch (_) {}
        break;
    }
  });

  $('ed-tg-add').addEventListener('submit', async ev => {
    ev.preventDefault();
    const f = ev.target;
    const tgid = Number(f.elements.tgid.value.trim());
    if (!Number.isInteger(tgid) || tgid < 1) return toast('Talkgroup number must be a whole number', true);
    try {
      const r = await call('POST', `/api/systems/${sys.id}/talkgroups`, { tgid, alpha: f.elements.alpha.value });
      tgs.push(r.talkgroup);
      tgs.sort((a, b) => a.tgid - b.tgid);
      heard = heard.filter(h => h.tgid !== tgid);
      f.reset();
      $('ed-tg-search').value = String(tgid);
      $('ed-tg-filter').value = '';
      renderTgs();
      renderHeard();
      showResult(r.result, `Talkgroup ${tgid} added`);
      f.elements.tgid.focus();
    } catch (_) {}
  });

  $('ed-bulk').addEventListener('click', async ev => {
    const b = ev.target.closest('button[data-bulk]');
    if (b) await bulk({ lockout: b.dataset.bulk === 'lock' });
  });
  $('ed-bulk-prio').addEventListener('change', async ev => {
    const p = Number(ev.target.value);
    ev.target.value = '';
    if (p) await bulk({ priority: p });
  });
  async function bulk(change) {
    const ids = filtered().map(t => t.tgid);
    if (!ids.length) return;
    try {
      const r = await call('POST', `/api/systems/${sys.id}/talkgroups/bulk`, { tgids: ids, ...change });
      const set = new Set(ids);
      tgs.forEach(t => {
        if (!set.has(t.tgid)) return;
        if (change.lockout !== undefined) t.lockout = change.lockout ? 1 : 0;
        if (change.lockout === false) t.global_lock = false;
        if (change.priority !== undefined) t.priority = change.priority;
      });
      renderTgs();
      const what = change.priority ? `Priority ${change.priority}` : change.lockout ? 'Locked out' : 'Unlocked';
      showResult(r.result, `${what}: ${r.changed} talkgroup${r.changed === 1 ? '' : 's'}`);
    } catch (_) {}
  }

  // Talkgroups heard over the air on this system that it doesn't list.
  function renderHeard() {
    const box = $('ed-heard');
    if (!heard.length) { box.innerHTML = ''; return; }
    const named = heard.filter(h => h.name).length;
    box.innerHTML = `<details class="ed-heard">
      <summary>${heard.length} talkgroup${heard.length === 1 ? '' : 's'} heard on this system ${heard.length === 1 ? "isn't" : "aren't"} listed${
        named ? ` (${named} you named)` : ''}</summary>
      <ul class="ed-heard-list">${heard.slice(0, 300).map(h => `<li>
        <span><b>${h.tgid}</b> ${escHtml(h.name || '')} <span class="ed-dim">${h.calls} call${h.calls === 1 ? '' : 's'}${
          h.enc_calls && !h.clear_calls ? ' · encrypted' : ''}</span></span>
        <button class="ed-chip" data-heard="${h.tgid}">Add</button></li>`).join('')}</ul>
      <button class="rr-fetch-btn ed-small" id="ed-heard-all">Add all ${heard.length}</button>
    </details>`;
    const add = async ids => {
      try {
        const r = await call('POST', `/api/systems/${sys.id}/heard/add`, { tgids: ids });
        [tgs, heard] = await Promise.all([
          api('GET', `/api/systems/${sys.id}/talkgroups`),
          api('GET', `/api/systems/${sys.id}/heard`).catch(() => []),
        ]);
        renderTgs();
        renderHeard();
        showResult(r.result, `Added ${r.added} talkgroup${r.added === 1 ? '' : 's'}`);
      } catch (_) {}
    };
    box.querySelectorAll('[data-heard]').forEach(b => b.addEventListener('click', () => {
      b.disabled = true;
      add([Number(b.dataset.heard)]);
    }));
    $('ed-heard-all').addEventListener('click', () => add(null));
    if (box.dataset.open === '1') box.querySelector('details').open = true;
    box.querySelector('details').addEventListener('toggle', e => { box.dataset.open = e.target.open ? '1' : ''; });
  }

  $('ed-restart').addEventListener('click', async ev => {
    ev.target.disabled = true;
    try {
      // A failed restart is an error response: call() shows it, and the
      // banner (with this button) stays so it can be tried again.
      const r = await call('POST', '/api/services/op25/restart');
      if (r && r.ok === false) throw new Error(r.output || 'OP25 restart failed');
      $('ed-banner').hidden = true;
      toast('OP25 restarting');
    } catch (e) {
      if (e && e.message) toast(e.message, true);
    } finally {
      ev.target.disabled = false;
    }
  });

  // Lockouts changed elsewhere (Groups tab, another device): keep the flags
  // in step. Entries say where they live: "system" (the in-use system's own
  // flag) or "all" (the Lockout list for every system).
  window.onEditorListsChanged = lockout => {
    if (!sys || root.hidden) return;
    const mine = new Set(lockout.filter(e => e.scope === 'system').map(e => Number(e.tgid)));
    const all = new Set(lockout.filter(e => e.scope !== 'system').map(e => Number(e.tgid)));
    let changed = false;
    tgs.forEach(t => {
      const g = all.has(t.tgid);
      const l = sys.active ? (mine.has(t.tgid) ? 1 : 0) : t.lockout;
      if (t.global_lock !== g || t.lockout !== l) { t.global_lock = g; t.lockout = l; changed = true; }
    });
    // Don't redraw under someone typing a name.
    if (changed && !list.contains(document.activeElement)) renderTgs();
  };

  // ── entry points ──
  window.openSystemEditor = open;
  $('new-system-btn').addEventListener('click', async () => {
    try {
      const s = await api('POST', '/api/systems', { name: 'New system' });
      await open(s.id);
      form.elements.name.select();
    } catch (e) {
      alert(e.message);
    }
  });
})();
