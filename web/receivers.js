'use strict';

// ── Receivers (Status tab) ────────────────────────────────────────────────────
// Shows what each RTL-SDR dongle is doing (control channel / voice / idle)
// and edits config/sdr.json. Self-contained: polls only while the Status tab
// is visible.
(() => {
  const el = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const statusPage = el('page-status');
  const cards      = el('rx-cards');
  const sysLine    = el('rx-system');
  let sdrLoaded    = false;

  const ROLE_LABEL = { control: 'Control dongle', voice: 'Voice dongle', both: 'Dongle' };
  const ACT = {
    control: ['active',   'On control channel'],
    voice:   ['active',   'In call'],
    idle:    ['inactive', 'Idle, waiting for a call'],
    offline: ['failed',   'Not running'],
  };

  const mhz = hz => (hz ? (hz / 1e6).toFixed(5) + ' MHz' : '');

  async function refreshReceivers() {
    let data;
    try {
      const r = await fetch('/api/receivers');
      if (!r.ok) throw new Error(r.status);
      data = await r.json();
    } catch (e) {
      cards.innerHTML = '<div class="call-item-empty">Receiver status unavailable</div>';
      return;
    }

    const s = data.system;
    if (!data.op25_reachable) {
      sysLine.textContent = 'OP25 is not responding';
      sysLine.className = 'rx-system warn';
    } else if (s && s.last_tsbk_age != null && s.last_tsbk_age > 5) {
      sysLine.textContent = `No control channel data for ${Math.round(s.last_tsbk_age)}s`;
      sysLine.className = 'rx-system warn';
    } else if (s) {
      sysLine.textContent = `${s.name || 'System'} · CC ${mhz(s.cc_freq)}`;
      sysLine.className = 'rx-system';
    } else {
      sysLine.textContent = '';
    }

    cards.innerHTML = data.receivers.map(rx => {
      let [dot, label] = ACT[rx.activity] || ACT.offline;
      if (!rx.present) { dot = 'failed'; label = 'Dongle not plugged in'; }
      let detail = '';
      if (rx.activity === 'voice') {
        detail = `TG ${esc(rx.tgid)}${rx.tag ? ' · ' + esc(rx.tag) : ''}` +
                 `${rx.encrypted ? ' · encrypted' : ''} · ${mhz(rx.freq)}`;
      } else if (rx.activity === 'control') {
        detail = mhz(rx.freq);
      }
      return `
        <div class="svc-card rx-card">
          <div class="svc-info">
            <span class="svc-dot ${dot}"></span>
            <div class="rx-text">
              <div><span class="svc-name">${esc(ROLE_LABEL[rx.role] || rx.name)}</span>
                   <span class="svc-state">${esc(rx.serial)}</span></div>
              <div class="rx-detail">${esc(label)}${detail ? ' · ' + detail : ''}</div>
            </div>
          </div>
        </div>`;
    }).join('');

    if (data.mode === 'single') {
      cards.insertAdjacentHTML('beforeend',
        '<div class="rx-hint">One dongle: while it is on a call, new call grants are missed. ' +
        'Add a second dongle under Dongle setup to lock one to the control channel.</div>');
    }
  }

  // ── Dongle setup form ───────────────────────────────────────────────────────
  function fillSerialSelect(sel, detected, current) {
    const opts = [{ v: '', t: 'First dongle found (rtl=0)' }];
    for (const d of detected) {
      if (!d.serial) continue;
      opts.push({ v: d.serial, t: `${d.serial} — ${[d.manufacturer, d.product].filter(Boolean).join(' ')}` });
    }
    if (current && !opts.some(o => o.v === current)) {
      opts.push({ v: current, t: `${current} (not plugged in)` });
    }
    sel.innerHTML = opts.map(o =>
      `<option value="${esc(o.v)}"${o.v === current ? ' selected' : ''}>${esc(o.t)}</option>`).join('');
  }

  function syncModeVisibility() {
    el('sdr-voice-section').style.display = el('sdr-mode').value === 'dual' ? '' : 'none';
  }

  async function loadSdr() {
    try {
      const r = await fetch('/api/sdr');
      const { config, detected } = await r.json();
      el('sdr-mode').value = config.mode;
      for (const role of ['control', 'voice']) {
        fillSerialSelect(el(`sdr-${role}-serial`), detected, config[role].serial);
        el(`sdr-${role}-gain`).value = config[role].gain;
        el(`sdr-${role}-ppm`).value  = config[role].ppm;
      }
      syncModeVisibility();
      sdrLoaded = true;
    } catch (e) {
      el('sdr-save-status').textContent = 'Could not load dongle settings';
      el('sdr-save-status').className = 'save-status error';
    }
  }

  async function saveSdr() {
    const status = el('sdr-save-status');
    const btn = el('sdr-save-btn');
    const body = { mode: el('sdr-mode').value };
    for (const role of ['control', 'voice']) {
      body[role] = {
        serial: el(`sdr-${role}-serial`).value,
        gain:   el(`sdr-${role}-gain`).value.trim() || 'LNA:39',
        ppm:    parseFloat(el(`sdr-${role}-ppm`).value) || 0,
      };
    }
    btn.disabled = true;
    status.className = 'save-status';
    status.textContent = 'Saving…';
    try {
      const r = await fetch('/api/sdr', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || r.status);
      if (data.op25_config_error) {
        status.textContent = `Saved, but OP25 config not built: ${data.op25_config_error}`;
        status.className = 'save-status error';
        return;
      }
      const rr = await fetch('/api/services/op25/restart', { method: 'POST' });
      if (!rr.ok) {
        const d = await rr.json().catch(() => ({}));
        throw new Error(`Saved, but ${d.detail || 'the OP25 restart failed'}`);
      }
      status.textContent = 'Saved. OP25 restarting…';
      status.className = 'save-status success';
      setTimeout(refreshReceivers, 4000);
    } catch (e) {
      status.textContent = `Error: ${e.message}`;
      status.className = 'save-status error';
    } finally {
      btn.disabled = false;
    }
  }

  el('sdr-mode').addEventListener('change', syncModeVisibility);
  el('sdr-save-btn').addEventListener('click', saveSdr);
  el('rx-setup').addEventListener('toggle', () => {
    if (el('rx-setup').open) loadSdr();
  });

  // Poll only while the Status page is showing
  let timer = null;
  const tick = () => {
    if (statusPage.classList.contains('active')) {
      if (!timer) { refreshReceivers(); timer = setInterval(refreshReceivers, 2000); }
    } else if (timer) {
      clearInterval(timer); timer = null;
    }
  };
  new MutationObserver(tick).observe(statusPage, { attributes: true, attributeFilter: ['class'] });
  tick();
})();
