'use strict';

// ── Analog tab: tune conventional (NBFM/AM/WFM) frequencies via rtl_fm ───────
(() => {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const el = {
    badge: $('an-badge'), freq: $('an-freq'), modeLabel: $('an-mode-label'),
    level: $('an-level'), msg: $('an-msg'),
    play: $('an-play-btn'), iconPlay: $('an-icon-play'), iconPause: $('an-icon-pause'),
    audioStatus: $('an-audio-status'), bars: $('an-audio-bars'), audio: $('an-audio'),
    freqIn: $('an-freq-input'), mode: $('an-mode'), squelch: $('an-squelch'),
    squelchVal: $('an-squelch-val'), gain: $('an-gain'),
    tune: $('an-tune-btn'), stop: $('an-stop-btn'), save: $('an-save-btn'),
    saveForm: $('an-save-form'), presetName: $('an-preset-name'),
    presetGroup: $('an-preset-group'), presetSave: $('an-preset-save'),
    status: $('an-status'), presets: $('an-presets'),
    settings: $('an-settings'), device: $('an-device'), deviceList: $('an-device-list'),
    share: $('an-share'), ppm: $('an-ppm'),
    settingsSave: $('an-settings-save'), settingsStatus: $('an-settings-status'),
  };

  const MODE_NAMES = { nbfm: 'NBFM', am: 'AM', wfm: 'WFM', usb: 'USB', lsb: 'LSB' };
  let playing = false;
  let pollTimer = null;
  let presets = [];
  let last = null;     // last status from server

  function flash(target, text, kind = '') {
    target.className = `save-status ${kind}`;
    target.textContent = text;
  }

  async function api(method, url, body) {
    const r = await fetch(url, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await r.json(); } catch (_) {}
    if (!r.ok) {
      const d = data?.detail;
      const msg = Array.isArray(d) ? d.map(x => x.msg.replace(/^Value error, /, '')).join('; ')
                                   : (d || `Request failed (${r.status})`);
      throw new Error(msg);
    }
    return data;
  }

  // ── Form <-> request ────────────────────────────────────────────────────────
  function readForm() {
    const freq = parseFloat(el.freqIn.value.replace(',', '.'));
    if (!isFinite(freq)) throw new Error('Enter a frequency in MHz');
    const gainTxt = el.gain.value.trim().toLowerCase();
    const gain = gainTxt === '' || gainTxt === 'auto' ? null : parseFloat(gainTxt);
    if (gain !== null && !isFinite(gain)) throw new Error('Gain must be a number or blank for auto');
    return { freq_mhz: freq, mode: el.mode.value, squelch: Number(el.squelch.value), gain };
  }

  function fillForm(p) {
    el.freqIn.value = Number(p.freq_mhz).toFixed(4);
    el.mode.value = p.mode;
    el.squelch.value = p.squelch || 0;
    el.gain.value = p.gain ?? '';
    showSquelch();
  }

  function showSquelch() {
    const v = Number(el.squelch.value);
    el.squelchVal.textContent = v ? v : 'off';
  }
  el.squelch.addEventListener('input', showSquelch);

  // ── Tune / stop ─────────────────────────────────────────────────────────────
  async function tune(req) {
    // Start playback inside the tap (iOS); the stream waits for the tuner.
    if (!playing) startAudio();
    window.setNowPlaying?.(`${req.freq_mhz.toFixed(4)} MHz`, `Analog ${req.mode.toUpperCase()}`);
    el.tune.disabled = true;
    flash(el.status, `Tuning ${req.freq_mhz.toFixed(4)} MHz…`);
    try {
      applyStatus(await api('POST', '/api/analog/tune', req));
      flash(el.status, '');
    } catch (e) {
      flash(el.status, e.message, 'error');
      stopAudio();
      refresh();
    } finally {
      el.tune.disabled = false;
    }
  }

  el.tune.addEventListener('click', () => {
    let req;
    try { req = readForm(); } catch (e) { return flash(el.status, e.message, 'error'); }
    tune(req);
  });
  el.freqIn.addEventListener('keydown', e => { if (e.key === 'Enter') el.tune.click(); });

  el.stop.addEventListener('click', async () => {
    stopAudio();
    const wasPaused = !!last?.op25_paused;
    try {
      applyStatus(await api('POST', '/api/analog/stop'));
      flash(el.status, wasPaused ? 'Stopped. P25 is starting back up.' : 'Stopped');
    } catch (e) { flash(el.status, e.message, 'error'); }
  });

  // ── Audio ───────────────────────────────────────────────────────────────────
  function startAudio() {
    // Only one stream at a time: stop P25 audio (app.js) if it is playing.
    if (typeof isPlaying !== 'undefined' && isPlaying && typeof stopAudio === 'function') {
      window.stopAudio();
    }
    const f = Number(el.freqIn.value);
    window.setNowPlaying?.(f ? `${f.toFixed(4)} MHz` : 'Analog', `Analog ${el.mode.value.toUpperCase()}`);
    window.stopCallReplay?.();
    window.setMediaTarget?.({ play: startAudio, pause: stopAudio });
    el.audio.src = `/stream/analog?t=${Date.now()}`;
    el.audio.load();
    const p = el.audio.play();
    setPlaying(true);
    if (p) p.catch(() => { el.audioStatus.textContent = 'Playback blocked — tap play'; setPlaying(false); });
  }

  function stopAudio() {
    el.audio.pause();
    el.audio.removeAttribute('src');
    el.audio.load();
    setPlaying(false);
  }
  window.stopAnalogAudio = stopAudio;

  function setPlaying(on) {
    playing = on;
    el.play.classList.toggle('playing', on);
    el.iconPlay.style.display = on ? 'none' : '';
    el.iconPause.style.display = on ? '' : 'none';
    el.bars.classList.toggle('active', on);
    el.audioStatus.textContent = on ? 'Streaming analog audio'
      : (last?.running ? 'Tap to listen' : 'Tune a frequency to listen');
  }

  el.play.addEventListener('click', () => {
    if (playing) return stopAudio();
    if (!last?.running) {
      // Not tuned yet: tune whatever is in the form.
      try { return tune(readForm()); } catch (e) { return flash(el.status, e.message, 'error'); }
    }
    startAudio();
  });
  el.audio.addEventListener('error', () => {
    if (!playing) return;
    setPlaying(false);
    el.audioStatus.textContent = 'Stream ended — tap to retry';
  });
  el.audio.addEventListener('ended', () => setPlaying(false));

  // ── Status ──────────────────────────────────────────────────────────────────
  function applyStatus(s) {
    last = s;
    if (s.running && !el.freqIn.value) fillForm(s);   // opened mid-session
    if (s.running) {
      el.freq.textContent = Number(s.freq_mhz).toFixed(4);
      el.modeLabel.textContent = MODE_NAMES[s.mode] || '';
      el.badge.textContent = s.signal ? 'SIGNAL' : 'TUNED';
      el.badge.className = s.signal ? 'call-badge active' : 'call-badge';
      el.level.style.width = `${Math.round(Math.min(1, s.level * 1.5) * 100)}%`;
      const bits = [`Squelch ${s.squelch || 'off'}`, `gain ${s.gain ?? 'auto'}`, `dongle ${s.device}`];
      if (s.op25_paused) bits.push('P25 paused');
      el.msg.textContent = bits.join(' · ');
      el.msg.classList.remove('an-error');
    } else {
      el.freq.textContent = '—';
      el.modeLabel.textContent = '';
      el.badge.textContent = s.error ? 'ERROR' : 'OFF';
      el.badge.className = s.error ? 'call-badge muted' : 'call-badge';
      el.level.style.width = '0%';
      el.msg.textContent = s.error ||
        (s.stopped_idle ? `Stopped: nobody listened for ${Math.round(s.idle_timeout)} s, so P25 got the dongle back` : 'Not tuned');
      el.msg.classList.toggle('an-error', !!s.error);
      if (playing) stopAudio();
    }
    if (!playing) setPlaying(false);
    highlightPreset();
  }

  async function refresh() {
    try { applyStatus(await api('GET', '/api/analog/status')); } catch (_) {}
  }

  // ── Presets ─────────────────────────────────────────────────────────────────
  async function loadPresets() {
    try { presets = await api('GET', '/api/analog/presets'); } catch (_) { presets = []; }
    renderPresets();
  }

  function renderPresets() {
    if (!presets.length) {
      el.presets.innerHTML = '<li class="call-item-empty">No saved frequencies. Tune one and tap Save.</li>';
      return;
    }
    const sorted = [...presets].sort((a, b) =>
      (a.group || '').localeCompare(b.group || '') || a.freq_mhz - b.freq_mhz);
    let html = '';
    let group = null;
    for (const p of sorted) {
      if ((p.group || '') !== group) {
        group = p.group || '';
        if (group) html += `<li class="an-group">${esc(group)}</li>`;
      }
      html += `
        <li class="call-item an-preset" data-id="${esc(p.id)}">
          <span class="call-dot"></span>
          <span class="call-tgid">${Number(p.freq_mhz).toFixed(4)}</span>
          <span class="call-name">${esc(p.name)}</span>
          <span class="call-time">${MODE_NAMES[p.mode] || ''}</span>
          <button class="call-mute-btn an-del" data-id="${esc(p.id)}" title="Delete">✕</button>
        </li>`;
    }
    el.presets.innerHTML = html;
    highlightPreset();
  }

  function highlightPreset() {
    el.presets.querySelectorAll('.an-preset').forEach(li => {
      const p = presets.find(x => x.id === li.dataset.id);
      const on = !!(p && last?.running && Math.abs(p.freq_mhz - last.freq_mhz) < 1e-6 && p.mode === last.mode);
      li.querySelector('.call-dot').classList.toggle('active-call', on);
    });
  }

  el.presets.addEventListener('click', async e => {
    const del = e.target.closest('.an-del');
    if (del) {
      e.stopPropagation();
      const p = presets.find(x => x.id === del.dataset.id);
      if (!confirm(`Delete ${p ? p.name : 'preset'}?`)) return;
      try { await api('DELETE', `/api/analog/presets/${encodeURIComponent(del.dataset.id)}`); }
      catch (err) { flash(el.status, err.message, 'error'); }
      return loadPresets();
    }
    const li = e.target.closest('.an-preset');
    if (!li) return;
    const p = presets.find(x => x.id === li.dataset.id);
    if (!p) return;
    fillForm(p);
    tune({ freq_mhz: p.freq_mhz, mode: p.mode, squelch: p.squelch || 0, gain: p.gain ?? null });
  });

  el.save.addEventListener('click', () => {
    el.saveForm.hidden = !el.saveForm.hidden;
    if (!el.saveForm.hidden) el.presetName.focus();
  });

  el.presetSave.addEventListener('click', async () => {
    let req;
    try { req = readForm(); } catch (e) { return flash(el.status, e.message, 'error'); }
    const name = el.presetName.value.trim();
    if (!name) return flash(el.status, 'Give the preset a name', 'error');
    try {
      await api('POST', '/api/analog/presets', { ...req, name, group: el.presetGroup.value.trim() });
      el.presetName.value = '';
      el.saveForm.hidden = true;
      flash(el.status, `✓ Saved ${name}`, 'success');
      loadPresets();
    } catch (e) { flash(el.status, e.message, 'error'); }
  });

  // ── Receiver settings ───────────────────────────────────────────────────────
  async function loadSettings() {
    try {
      const s = await api('GET', '/api/analog/settings');
      el.device.value = s.device;
      el.share.checked = !!s.share_with_op25;
      el.ppm.value = s.ppm || '';
      warnCollision(s);
    } catch (_) {}
    try {
      const devs = await api('GET', '/api/analog/devices');
      el.deviceList.innerHTML = devs.map(d =>
        `<option value="${esc(d.serial)}">#${esc(d.index)} ${esc(d.product)}</option>`).join('');
    } catch (_) {}
  }

  function warnCollision(s) {
    if (s.collides_with_op25 && !s.share_with_op25) {
      flash(el.settingsStatus, 'This dongle is assigned to OP25. Turn on "Pause P25 while listening" or pick another.', 'error');
    }
  }

  el.settingsSave.addEventListener('click', async () => {
    const ppm = parseInt(el.ppm.value || '0', 10);
    try {
      const s = await api('PUT', '/api/analog/settings', {
        device: el.device.value.trim() || '0',
        share_with_op25: el.share.checked,
        ppm: isFinite(ppm) ? ppm : 0,
      });
      flash(el.settingsStatus, '✓ Saved. Applies on the next tune.', 'success');
      warnCollision(s);
    } catch (e) { flash(el.settingsStatus, e.message, 'error'); }
  });

  // ── Tab lifecycle ───────────────────────────────────────────────────────────
  document.querySelectorAll('.nav-tab').forEach(tab => {
    tab.addEventListener('click', () => {
      clearInterval(pollTimer);
      if (tab.dataset.page === 'analog') {
        refresh();
        loadPresets();
        loadSettings();
        pollTimer = setInterval(refresh, 1000);
      }
    });
  });

  // P25 play button in app.js should stop analog audio first.
  $('play-btn').addEventListener('click', () => { if (playing) stopAudio(); }, { capture: true });

  showSquelch();
})();
