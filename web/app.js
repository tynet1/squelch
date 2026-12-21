'use strict';

// ── LAN mode sign-in ──────────────────────────────────────────────────────────
// On the go box's own Wi-Fi (LAN mode) the server answers 401 with
// X-Squelch-Login once a sign-in expires; send the browser to the sign-in page.
function goToSignIn() {
  const next = location.pathname + location.search;
  location.href = '/login?next=' + encodeURIComponent(next);
}
const _fetch = window.fetch.bind(window);
window.fetch = async (...args) => {
  const r = await _fetch(...args);
  if (r.status === 401 && r.headers.get('X-Squelch-Login')) goToSignIn();
  return r;
};

// ── State ─────────────────────────────────────────────────────────────────────
const MAX_RECENT = 50;
const recentCalls = [];
let currentCall = null;
let clipNow = null;      // DMR call (SDRTrunk) playing in Monitor between P25 calls
let lastStatus = null;   // last OP25 status, to redraw when a clip starts/ends
let source = null;          // Monitor follows this node ({ id, name, url }), or null: this box
let sourceNodes = [];
let isPlaying = false;
let wsReconnectTimer = null;
let ws = null;

// Mute and lockout lists live on the server (config/lists.json) so every
// browser shares them and auto-lockout runs with no tab open. These Maps are
// a local mirror, refreshed by the server's "lists" WebSocket message.
// Map<tgid (number), tag (string)>
const muteList    = new Map();
const lockoutList = new Map();
const alertList   = new Map();   // push an ntfy alert when these go active
let listsMigrated = false;

// Lock screen / Control Center "now playing": the talkgroup on the air.
let p25NowPlaying = { title: 'Squelch', artist: 'Live scanner audio' };
let nowPlayingKey = '';
function setNowPlaying(title, artist) {
  if (!('mediaSession' in navigator) || typeof MediaMetadata === 'undefined') return;
  const key = `${title}\n${artist}`;
  if (key === nowPlayingKey) return;      // iOS redraws the lock screen on every set
  nowPlayingKey = key;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title, artist, album: 'Squelch',
      artwork: [
        { src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' },
        { src: '/icons/icon-512.png', sizes: '512x512', type: 'image/png' },
      ],
    });
  } catch (_) {}
}
window.setNowPlaying = setNowPlaying;

function isMuted(tgid)     { return muteList.has(Number(tgid)); }
function isLockedOut(tgid) { return lockoutList.has(Number(tgid)); }

function applyLists({ mute = [], lockout = [], alert = [] }) {
  muteList.clear();
  mute.forEach(({ tgid, tag }) => muteList.set(Number(tgid), tag));
  lockoutList.clear();
  lockout.forEach(({ tgid, tag }) => lockoutList.set(Number(tgid), tag));
  alertList.clear();
  alert.forEach(({ tgid, tag }) => alertList.set(Number(tgid), tag));
  onListsChanged();
  window.onEditorListsChanged?.(lockout);
  if (!listsMigrated) migrateLocalLists();
}

function onListsChanged() {
  applyCurrentMute();
  renderMutedGroups();
  if (recentCalls.length) renderCallList();
  renderTgList();
  if (currentCall) {
    const muted = isMuted(currentCall.tgid);
    const sos = !!lastEmergency?.live;
    callBadge.textContent = sos ? 'EMERGENCY' : muted ? 'MUTED' : 'ACTIVE';
    callBadge.className   = sos ? 'call-badge emergency' : muted ? 'call-badge muted' : 'call-badge active';
    updateMuteBtn(currentCall.tgid, currentCall.tag, muted);
  }
}

// One-time move of lists this browser kept in localStorage before they
// moved server-side. Merged, so it never overwrites what's already there.
function migrateLocalLists() {
  listsMigrated = true;
  let mute = [], lockout = [];
  try {
    mute    = JSON.parse(localStorage.getItem('op25_mute_list')    || '[]');
    lockout = JSON.parse(localStorage.getItem('op25_lockout_list') || '[]');
  } catch (_) { return; }
  if (!mute.length && !lockout.length) return;
  fetch('/api/lists/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mute, lockout }),
  }).then(r => {
    if (!r.ok) return;
    try {
      localStorage.removeItem('op25_mute_list');
      localStorage.removeItem('op25_lockout_list');
    } catch (_) {}
  }).catch(() => {});
}

async function setListEntry(kind, tgid, tag, on) {
  const list = { mute: muteList, lockout: lockoutList, alert: alertList }[kind];
  // Optimistic local update; the server's broadcast confirms it.
  if (on) list.set(tgid, tag || 'Unknown'); else list.delete(tgid);
  onListsChanged();
  try {
    const r = await fetch(`/api/lists/${kind}/${tgid}`, on
      ? { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ tag: tag || '' }) }
      : { method: 'DELETE' });
    if (r.ok) applyLists(await r.json());
    else throw new Error(r.status);
  } catch (e) {
    console.warn('List update failed', kind, tgid, e);
    // Roll back the optimistic change
    if (on) list.delete(tgid); else list.set(tgid, tag || 'Unknown');
    onListsChanged();
  }
}

function toggleMute(tgid, tag) {
  tgid = Number(tgid);
  setListEntry('mute', tgid, tag, !muteList.has(tgid));
}

// Priority 1 (highest) .. 9. With two dongles, OP25 leaves a call to take a
// waiting talkgroup with a lower number.
async function setPriority(tgid, current) {
  const v = prompt(`Priority for talkgroup ${tgid}: 1 = highest, 9 = lowest (default 3).\n` +
                   'With two dongles, Squelch jumps from a call to a waiting talkgroup with a lower number.', current);
  if (v === null) return;
  const priority = Number(v);
  if (!Number.isInteger(priority) || priority < 1 || priority > 9) return alert('Use a number from 1 to 9');
  try {
    const r = await api('PUT', `/api/talkgroups/${tgid}/priority`, { priority });
    if (!r.applied_now) groupsMeta.textContent = 'Saved. OP25 will use it after it restarts.';
  } catch (e) { alert(e.message); }
  refreshTgList();
}

function toggleAlert(tgid, tag) {
  tgid = Number(tgid);
  setListEntry('alert', tgid, tag, !alertList.has(tgid));
}

function toggleLockout(tgid, tag) {
  tgid = Number(tgid);
  // The server locks out the current call immediately if it matches.
  setListEntry('lockout', tgid, tag, !lockoutList.has(tgid));
}

// ── DOM refs ──────────────────────────────────────────────────────────────────
const $ = id => document.getElementById(id);
const statusDot   = $('status-dot');
const statusLabel = $('status-label');
const systemName  = $('system-name');
const callBadge   = $('call-badge');
const tgidEl      = $('tgid');
const tgNameEl    = $('tg-name');
const freqDisplay = $('freq-display');
const srcDisplay  = $('src-display');
const nacDisplay  = $('nac-display');
const sigMeter    = $('sig-meter');
const sigBar      = $('sig-bar');
const sigLabel    = $('sig-label');
const playBtn     = $('play-btn');
const iconPlay    = $('icon-play');
const iconPause   = $('icon-pause');
const audioStatus = $('audio-status');
const audioBars   = $('audio-bars');
const audioPlayer = $('audio-player');
const callList    = $('call-list');

// ── WebSocket ─────────────────────────────────────────────────────────────────
let _wsPingInterval = null;

function connectWS() {
  clearTimeout(wsReconnectTimer);
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(`${proto}://${location.host}/ws`);

  ws.onopen = () => {
    setConnectionState('live');
    // Keep-alive ping — store ID so we can clear it on close
    _wsPingInterval = setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) ws.send('ping');
    }, 20000);
  };

  ws.onmessage = ({ data }) => {
    try {
      const status = JSON.parse(data);
      if (status.type === 'watchdog') {
        renderWatchdog(status);
        return;
      }
      if (status.type === 'dmr_live') {
        window.onDmrLive?.(status.calls);
        return;
      }
      if (status.type === 'dmr_hold') {
        window.onDmrHold?.(status.hold);
        return;
      }
      if (status.type === 'radios') {
        renderRadios(status);
        return;
      }
      if (status.type === 'learn') {
        window.onLearnStatus?.(status);
        return;
      }
      if (status.type === 'call') {
        window.onCallLogged?.(status);
        return;
      }
      if (status.type === 'clip') {
        // A DMR call from SDRTrunk is playing in the stream (or just ended).
        // (This box's DMR, so not while Monitor follows a node.)
        clipNow = status.playing && !source ? status : null;
        if (lastStatus && !source) updateStatus(lastStatus);
        return;
      }
      if (status.type === 'transcript') {
        window.onTranscript?.(status);
        return;
      }
      if (status.type === 'summaries') {
        window.onSummaries?.(status);
        return;
      }
      if (status.type === 'node_status') {
        onNodeStatus(status);
        return;
      }
      if (status.type === 'lists') {
        applyLists(status);
      } else if (source) {
        // Monitor follows a node: this box's own status isn't shown.
      } else if (status.error) {
        setConnectionState('error');
        renderSignal(null);
      } else {
        setConnectionState('live');
        lastStatus = status;
        updateStatus(status);
      }
    } catch (_) {}
  };

  ws.onclose = ws.onerror = () => {
    clearInterval(_wsPingInterval);   // prevent interval stacking on reconnect
    _wsPingInterval = null;
    setConnectionState('disconnected');
    // A refused upgrade looks like any other drop; ask whether we're signed out.
    fetch('/login/status').catch(() => {});
    wsReconnectTimer = setTimeout(connectWS, 3000);
  };
}

function setConnectionState(state) {
  lastConnState = state;
  statusDot.className = 'status-dot';
  // A watchdog problem outranks the plain connection state in the header.
  const wd = wdState && wdState.state;
  if (state !== 'disconnected' && radiosState?.released) {
    statusDot.classList.add('warn');
    statusLabel.textContent = 'RADIOS OFF';
  } else if (state !== 'disconnected' && wd === 'replug_needed') {
    statusDot.classList.add('error');
    statusLabel.textContent = 'REPLUG SDR';
  } else if (state !== 'disconnected' && (wd === 'stalled' || wd === 'recovering')) {
    statusDot.classList.add('warn');
    statusLabel.textContent = 'RECOVERING';
  } else if (state === 'live') {
    statusDot.classList.add('live');
    statusLabel.textContent = 'LIVE';
  } else if (state === 'error') {
    statusDot.classList.add('error');
    statusLabel.textContent = 'OP25 DOWN';
  } else {
    statusLabel.textContent = 'CONNECTING';
  }
}

// ── Radios switch (release both dongles) ─────────────────────────────────────
let radiosState = null;

function renderRadios(r) {
  radiosState = r;
  setConnectionState(lastConnState);
  const off = !!r.released;
  $('radios-dot').className = 'svc-dot ' + (off ? 'warn' : 'active');
  $('radios-state').textContent = off ? 'Released' : 'On';
  const since = r.since ? new Date(r.since * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) : '';
  $('radios-detail').textContent = r.last_error ? `Problem: ${r.last_error}`
    : off ? `OP25 and SDRTrunk are stopped and the dongles are free${since ? ` (since ${since})` : ''}. They stay off after a reboot until you turn them on.`
    : 'OP25 (P25) and SDRTrunk (DMR) have their dongles.';
  const btn = $('radios-btn');
  btn.disabled = false;
  btn.textContent = off ? 'Turn radios on' : 'Release both radios';
}

$('radios-btn').addEventListener('click', async () => {
  const off = !!radiosState?.released;
  if (!off && !confirm('Stop OP25 and SDRTrunk (and learn mode / analog) so the dongles are free?')) return;
  const btn = $('radios-btn');
  btn.disabled = true;
  btn.textContent = off ? 'Starting…' : 'Releasing…';
  try {
    renderRadios(await api('POST', '/api/radios', { on: off }));
  } catch (e) {
    alert(e.message);
    btn.disabled = false;
  }
});

fetch('/api/radios').then(r => r.ok ? r.json() : null).then(r => r && renderRadios(r)).catch(() => {});

// ── Watchdog ──────────────────────────────────────────────────────────────────
let wdState = null;
let lastConnState = 'connecting';

const WD_LABELS = {
  ok: 'decoding',
  waiting: 'waiting for first decode',
  stalled: 'not decoding',
  recovering: 'recovering',
  replug_needed: 'replug needed',
  lost_control: 'no control channel',
  op25_stopped: 'OP25 stopped',
  paused: 'paused',
  disabled: 'disabled',
};

const WD_EVENTS = {
  restart: 'Restarted OP25',
  usb_reset: 'USB reset',
  usb_reset_skipped: 'Skipped USB reset',
  dongle_lost: 'Dongle unplugged',
  dongle_back: 'Dongle plugged back in',
  recovered: 'Decoding again',
  lost_control: 'Lost control channel (dongle OK)',
  fallback_cc: 'Trying learned control channels',
  gave_up: 'Gave up; replug needed',
  manual_retry: 'Manual recovery',
  armed: 'Watching decode',
  error: 'Watchdog error',
};

function renderWatchdog(wd) {
  wdState = wd;
  setConnectionState(lastConnState);

  // Banner
  const banner = $('wd-banner');
  const show = ['replug_needed', 'stalled', 'recovering', 'lost_control'].includes(wd.state);
  if (window.learnActive) return renderWatchdogCard(wd);   // learn.js owns the banner meanwhile
  banner.hidden = !show;
  banner.classList.toggle('danger', wd.state === 'replug_needed');
  if (show) {
    $('wd-banner-title').textContent = wd.message;
    $('wd-banner-detail').textContent = wd.detail || '';
    // Retry only makes sense when the dongle is on the bus but recovery gave up.
    $('wd-banner-retry').hidden = !(wd.state === 'replug_needed' && wd.dongle_present);
    $('learn-banner-stop').hidden = true;
  }
  renderWatchdogCard(wd);
}

function renderWatchdogCard(wd) {

  // Status tab card
  const dot = $('wd-dot');
  dot.className = 'svc-dot';
  if (wd.state === 'ok') dot.classList.add('active');
  else if (wd.state === 'replug_needed') dot.classList.add('failed');
  else if (['stalled', 'recovering', 'lost_control'].includes(wd.state)) dot.classList.add('warn');
  else if (wd.state === 'op25_stopped') dot.classList.add('inactive');

  let label = WD_LABELS[wd.state] || wd.state;
  if (wd.state === 'ok' && wd.seconds_since_decode != null && wd.seconds_since_decode > 10) {
    label += ` · last ${wd.seconds_since_decode}s ago`;
  }
  $('wd-state').textContent = label;
  $('wd-detail').textContent = wd.detail || (wd.state === 'ok' ? '' : wd.message);
  $('wd-retry').disabled = wd.state === 'disabled' || wd.state === 'paused' || wd.dongle_present === false;

  $('wd-history').innerHTML = (wd.history || []).slice(-5).reverse().map(h => {
    const t = new Date(h.t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const what = WD_EVENTS[h.event] || h.event;
    return `<li>${t} ${escapeHtml(what)}${h.detail ? ' — ' + escapeHtml(h.detail) : ''}</li>`;
  }).join('');
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function watchdogRetry(btn) {
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '…';
  await apiPost('/api/watchdog/retry');
  setTimeout(() => { btn.textContent = old; btn.disabled = false; }, 3000);
}
$('wd-retry').addEventListener('click', e => watchdogRetry(e.currentTarget));
$('wd-banner-retry').addEventListener('click', e => watchdogRetry(e.currentTarget));

// ── Status update ─────────────────────────────────────────────────────────────
function updateStatus(s) {
  // System name
  if (s.rx_sys || s.system) {
    systemName.textContent = s.rx_sys || s.system;
  }

  // Current talkgroup
  const tgid = s.tgid || s.curr_tgid;
  const tgTag = s.tgid_tag || s.tag || '';
  const callActive = s.call_active || (tgid && tgid !== 0);

  if (tgid && tgid !== 0) {
    const muted = isMuted(tgid);
    tgidEl.textContent = tgid;
    tgNameEl.textContent = tgTag || 'Unknown Group';
    callBadge.textContent = s.emergency ? 'EMERGENCY' : muted ? 'MUTED' : 'ACTIVE';
    callBadge.className   = s.emergency ? 'call-badge emergency' : muted ? 'call-badge muted' : 'call-badge active';
    updateMuteBtn(tgid, tgTag, muted);
  } else if (clipNow) {
    // No P25 call: show the DMR call that is playing (it already ended on air).
    tgidEl.textContent = clipNow.tgid || '—';
    tgNameEl.textContent = clipNow.tag || `Talkgroup ${clipNow.tgid}`;
    callBadge.textContent = 'DMR';
    callBadge.className = 'call-badge active';
    $('mute-tg-btn').style.display = 'none';
  } else {
    tgidEl.textContent = '—';
    tgNameEl.textContent = 'No active call';
    callBadge.textContent = 'IDLE';
    callBadge.className = 'call-badge';
    $('mute-tg-btn').style.display = 'none';
  }
  applyCurrentMute();
  const showClip = !(tgid && tgid !== 0) && clipNow;
  if (showClip && clipNow.system) systemName.textContent = clipNow.system;
  p25NowPlaying = showClip
    ? { title: clipNow.tag || `Talkgroup ${clipNow.tgid}`, artist: [clipNow.system, `TG ${clipNow.tgid}`, 'DMR'].filter(Boolean).join(' · ') }
    : tgid && tgid !== 0
    ? { title: tgTag || `Talkgroup ${tgid}`,
        artist: [isMuted(tgid) ? 'Muted' : '', systemName.textContent, `TG ${tgid}`].filter(Boolean).join(' · ') }
    : { title: 'Scanning', artist: systemName.textContent || 'Squelch' };
  if (wantAudio) setNowPlaying(p25NowPlaying.title, p25NowPlaying.artist);

  if (showClip) {
    // The DMR call's own details, not the idle P25 control channel's.
    freqDisplay.textContent = clipNow.freq ? `${(clipNow.freq / 1e6).toFixed(4)} MHz` : '—';
    srcDisplay.textContent = clipNow.src ? `SRC ${clipNow.src}` : 'SRC —';
    srcDisplay.classList.remove('nameable');
    nacDisplay.textContent = 'DMR · just ended';
  }

  // Frequency
  if (!showClip && (s.du_freq || s.freq)) {
    const hz = s.du_freq || s.freq;
    const mhz = (hz / 1e6).toFixed(4);
    freqDisplay.textContent = `${mhz} MHz`;
  }

  // Source unit (tap it to give the unit a name)
  if (!showClip && (s.src_addr || s.source)) {
    const src = s.src_addr || s.source;
    const srcTag = s.src_tag || unitTags.get(Number(src)) || '';
    srcDisplay.textContent = `SRC ${src}${srcTag ? ` (${srcTag})` : ''}`;
    srcDisplay.dataset.rid = src;
    srcDisplay.classList.add('nameable');
  }

  // NAC
  if (!showClip && s.du_nac !== undefined) {
    nacDisplay.textContent = `NAC 0x${s.du_nac.toString(16).toUpperCase().padStart(3, '0')}`;
  }

  // Decode quality (RTL-SDR has no real RSSI; see server/signal_quality.py)
  renderSignal(s.signal);

  renderEmergency(s, tgid, tgTag);

  // Auto-lockout is enforced by the server (see _maybe_auto_lockout).

  // Keep Groups tab active dot in sync
  if (tgid) updateTgActiveState(tgid);

  // Track recent calls
  if (tgid && tgid !== 0) {
    if (!currentCall || currentCall.tgid !== tgid) {
      currentCall = { tgid, tag: tgTag, time: new Date() };
      addRecentCall(currentCall);
    }
  } else {
    currentCall = null;
  }
}

// ── P25 emergency banner ──────────────────────────────────────────────────────
// Red while an emergency call is on the air; afterwards it stays (not pulsing)
// with the time, until dismissed, so one isn't missed while looking away.
let lastEmergency = null;   // { tgid, tag, src, at, live }
function renderEmergency(s, tgid, tgTag) {
  const live = !!(s.emergency && tgid);
  if (live) {
    const src = s.src_addr ? (s.src_tag || unitTags.get(Number(s.src_addr)) || `Unit ${s.src_addr}`) : '';
    if (!lastEmergency || !lastEmergency.live || lastEmergency.tgid !== tgid) {
      lastEmergency = { tgid, tag: tgTag, src, at: new Date(), live: true };
    } else if (src) {
      lastEmergency.src = src;
    }
  } else if (lastEmergency) {
    lastEmergency.live = false;
  }
  const banner = $('emergency-banner');
  if (!lastEmergency) { banner.hidden = true; return; }
  const e = lastEmergency;
  const name = e.tag || `Talkgroup ${e.tgid}`;
  const when = e.at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  $('emergency-title').textContent = e.live ? 'EMERGENCY' : `EMERGENCY at ${when}`;
  $('emergency-detail').textContent = [name, `TG ${e.tgid}`, e.src].filter(Boolean).join(' · ');
  banner.classList.toggle('live', e.live);
  $('emergency-dismiss').hidden = e.live;
  banner.hidden = false;
}
$('emergency-dismiss').addEventListener('click', () => {
  lastEmergency = null;
  $('emergency-banner').hidden = true;
});

// ── Mute helpers ──────────────────────────────────────────────────────────────
// Muting happens on the server: it feeds silence into the shared stream (and
// recordings) for muted talkgroups, in step with the audio. The browser only
// shows which talkgroups are muted; flipping audioPlayer.muted here would act
// seconds early or late because the stream runs behind the status updates.
function applyCurrentMute() {}

function updateMuteBtn(tgid, tag, muted) {
  const btn = $('mute-tg-btn');
  // Muting feeds silence into this box's stream; a node's stream is its own.
  btn.style.display = source ? 'none' : '';
  btn.classList.toggle('muted', muted);
  btn.title = muted ? 'Unmute this talkgroup' : 'Mute this talkgroup';
  $('icon-speaker').style.display = muted ? 'none' : '';
  $('icon-muted').style.display   = muted ? '' : 'none';
  // Replace listener each time (tgid may have changed)
  btn.onclick = () => toggleMute(tgid, tag);
}

function renderMutedGroups() {
  const list  = $('muted-list');
  const clear = $('muted-clear-btn');
  if (!muteList.size) {
    list.innerHTML = '<li class="muted-empty">No muted groups</li>';
    clear.disabled = true;
    return;
  }
  clear.disabled = false;
  list.innerHTML = [...muteList.entries()].map(([tgid, tag]) => `
    <li class="muted-item">
      <span class="muted-item-tgid">${tgid}</span>
      <span class="muted-item-name">${escapeHtml(tag)}</span>
      <button class="unmute-btn" data-tgid="${tgid}">Unmute</button>
    </li>`).join('');
  list.querySelectorAll('.unmute-btn').forEach(btn => {
    btn.addEventListener('click', () => toggleMute(btn.dataset.tgid, ''));
  });
}

$('muted-clear-btn').addEventListener('click', async () => {
  try {
    const r = await fetch('/api/lists/mute', { method: 'DELETE' });
    if (r.ok) applyLists(await r.json());
  } catch (e) {
    console.warn('Clear mute list failed', e);
  }
});

// Render muted groups on sheet open
// (Muted groups are drawn when Settings opens: showPage.)

// ── Recent calls list ─────────────────────────────────────────────────────────
function addRecentCall({ tgid, tag, time }) {
  // Dedupe: if same tgid as top entry within 5s, skip
  if (recentCalls.length > 0) {
    const last = recentCalls[0];
    if (last.tgid === tgid && (time - last.time) < 5000) return;
  }

  recentCalls.unshift({ tgid, tag, time });
  if (recentCalls.length > MAX_RECENT) recentCalls.pop();
  renderCallList();
}

function renderCallList() {
  if (recentCalls.length === 0) {
    callList.innerHTML = '<li class="call-item-empty">No calls yet</li>';
    return;
  }

  // SVG paths for inline speaker icons in list rows
  const speakerPath = `<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/>`;
  const mutedPath   = `<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/>`;

  callList.innerHTML = recentCalls.map((call, i) => {
    const isActive = i === 0 && currentCall && currentCall.tgid === call.tgid;
    const muted    = isMuted(call.tgid);
    const age      = formatAge(call.time);
    const icon     = muted ? mutedPath : speakerPath;
    return `
      <li class="call-item${muted ? ' is-muted' : ''}" data-tgid="${escapeHtml(call.tgid)}" data-tag="${escapeHtml(call.tag || '')}">
        <span class="call-dot${isActive ? ' active-call' : ''}"></span>
        <span class="call-tgid">${escapeHtml(call.tgid)}</span>
        <span class="call-name">${escapeHtml(call.tag || 'Unknown')}</span>
        <span class="call-time">${age}</span>
        <button class="call-mute-btn" data-tgid="${escapeHtml(call.tgid)}" data-tag="${escapeHtml(call.tag || '')}" title="${muted ? 'Unmute' : 'Mute'}">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${icon}</svg>
        </button>
      </li>`;
  }).join('');

  // Tap row → hold; tap speaker → mute (stop propagation so both work)
  callList.querySelectorAll('.call-item[data-tgid]').forEach(el => {
    el.addEventListener('click', () => {
      const tgid = parseInt(el.dataset.tgid);
      apiPost(`/api/hold/${tgid}`);
      flashBtn(el, 'HOLD');
    });
  });

  callList.querySelectorAll('.call-mute-btn').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      toggleMute(btn.dataset.tgid, btn.dataset.tag);
    });
  });
}

function formatAge(date) {
  const sec = Math.floor((Date.now() - date.getTime()) / 1000);
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  return `${Math.floor(sec / 3600)}h`;
}

// Update ages every 10s
setInterval(() => {
  if (recentCalls.length > 0) renderCallList();
}, 10000);

// ── Audio ─────────────────────────────────────────────────────────────────────
// The player keeps itself connected: on an error, an ended stream, or no
// playback progress for AUDIO_STALL_MS it reconnects with exponential backoff
// (1s, 2s, 4s … capped at 30s, with jitter) until the user taps stop.
const AUDIO_STALL_MS   = 12000;
const AUDIO_STABLE_MS  = 15000;   // playing this long resets the backoff
const AUDIO_MAX_BACKOFF = 30000;

let wantAudio        = false;     // user intent: should audio be playing?
let audioAttempt     = 0;         // consecutive failed attempts
let audioRetryTimer  = null;
let audioCountdown   = null;
let audioStableTimer = null;
let audioLastProgress = 0;
let audioInternalPause = false;   // pause() calls we make ourselves

playBtn.addEventListener('click', () => {
  if (wantAudio) stopAudio(); else startAudio();
});

function startAudio() {
  window.stopCallReplay?.();
  setMediaTarget({ play: startAudio, pause: stopAudio });
  wantAudio = true;
  setNowPlaying(p25NowPlaying.title, p25NowPlaying.artist);
  audioAttempt = 0;
  setPlayingState(true);
  connectAudio();
}

function stopAudio() {
  wantAudio = false;
  clearAudioTimers();
  resetAudioElement();
  setPlayingState(false);
}

function clearAudioTimers() {
  clearTimeout(audioRetryTimer);   audioRetryTimer = null;
  clearInterval(audioCountdown);   audioCountdown = null;
  clearTimeout(audioStableTimer);  audioStableTimer = null;
}

function resetAudioElement() {
  audioInternalPause = true;
  audioPlayer.pause();
  audioPlayer.removeAttribute('src');
  audioPlayer.load();
  audioInternalPause = false;
}

function connectAudio() {
  clearAudioTimers();
  if (!wantAudio) return;
  audioStatus.textContent = audioAttempt ? 'Reconnecting…' : 'Connecting…';
  audioLastProgress = Date.now();
  // Cache-buster so Safari never reuses a dead connection. A node's audio
  // comes straight from the node, not through this box.
  audioPlayer.src = `${source ? source.url : ''}/stream?t=${Date.now()}`;
  audioPlayer.load();
  const p = audioPlayer.play();
  if (p !== undefined) {
    p.catch(err => {
      if (!wantAudio) return;
      if (err && err.name === 'NotAllowedError') {
        // Browser wants a fresh tap (e.g. iOS after a long background spell).
        stopAudio();
        audioStatus.textContent = 'Playback blocked — tap to resume';
      } else if (err && err.name !== 'AbortError') {
        scheduleAudioRetry();
      }
    });
  }
}

function scheduleAudioRetry() {
  if (!wantAudio || audioRetryTimer) return;
  clearAudioTimers();
  resetAudioElement();
  const base  = Math.min(AUDIO_MAX_BACKOFF, 1000 * 2 ** audioAttempt);
  const delay = Math.round(base * (0.8 + Math.random() * 0.4));
  audioAttempt++;
  audioBars.classList.remove('active');

  const due = Date.now() + delay;
  const tick = () => {
    const secs = Math.max(1, Math.ceil((due - Date.now()) / 1000));
    audioStatus.textContent = `Stream lost — retrying in ${secs}s`;
  };
  tick();
  audioCountdown  = setInterval(tick, 1000);
  audioRetryTimer = setTimeout(() => { audioRetryTimer = null; connectAudio(); }, delay);
}

function retryAudioNow() {
  if (!wantAudio) return;
  audioAttempt = 0;
  connectAudio();
}

// A short note in the audio status line (instant replay uses it) while live
// audio is off. ms > 0 clears it after that long.
let audioNoteTimer = null;
function setAudioNote(text, ms = 0) {
  clearTimeout(audioNoteTimer);
  if (wantAudio) return;
  audioStatus.textContent = text || 'Tap to start audio';
  if (text && ms) audioNoteTimer = setTimeout(() => setAudioNote(''), ms);
}
window.setAudioNote = setAudioNote;

function setPlayingState(playing) {
  isPlaying = playing;
  playBtn.classList.toggle('playing', playing);
  iconPlay.style.display  = playing ? 'none' : '';
  iconPause.style.display = playing ? '' : 'none';
  if (!playing) {
    audioStatus.textContent = 'Tap to start audio';
    audioBars.classList.remove('active');
  }
}

audioPlayer.addEventListener('playing', () => {
  if (!wantAudio) return;
  audioLastProgress = Date.now();
  audioStatus.textContent = 'Streaming live audio';
  audioBars.classList.add('active');
  clearTimeout(audioStableTimer);
  audioStableTimer = setTimeout(() => { audioAttempt = 0; }, AUDIO_STABLE_MS);
});
audioPlayer.addEventListener('timeupdate', () => { audioLastProgress = Date.now(); });
audioPlayer.addEventListener('waiting', () => {
  if (wantAudio && !audioRetryTimer) audioStatus.textContent = 'Buffering…';
});
audioPlayer.addEventListener('ended', () => scheduleAudioRetry());
audioPlayer.addEventListener('error', () => {
  // Fires with an empty src after resetAudioElement(); ignore that case.
  if (audioPlayer.getAttribute('src')) scheduleAudioRetry();
});
audioPlayer.addEventListener('pause', () => {
  // A pause we didn't cause (lock-screen / Control Center) means the user
  // wants it stopped, so don't fight them by reconnecting.
  if (audioInternalPause || audioPlayer.ended || audioPlayer.error) return;
  if (wantAudio && !audioRetryTimer) stopAudio();
});

// Watchdog: the element can sit "playing" forever on a dead socket.
setInterval(() => {
  if (wantAudio && !audioRetryTimer && Date.now() - audioLastProgress > AUDIO_STALL_MS) {
    scheduleAudioRetry();
  }
}, 2000);

// Network came back or the tab returned to the foreground: don't wait out the backoff.
window.addEventListener('online', retryAudioNow);
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && wantAudio && audioRetryTimer) retryAudioNow();
});

// Lock-screen / Control Center buttons act on whichever player was started
// last: live P25, analog listening (analog.js) or a call replay (calls.js).
// With none, play starts live P25.
let mediaTarget = null;
function setMediaTarget(t) { mediaTarget = t; }
window.setMediaTarget = setMediaTarget;
if ('mediaSession' in navigator) {
  try {
    setNowPlaying('Squelch', 'Live scanner audio');
    navigator.mediaSession.setActionHandler('play',  () => { if (mediaTarget) mediaTarget.play(); else startAudio(); });
    navigator.mediaSession.setActionHandler('pause', () => { mediaTarget?.pause(); });
    navigator.mediaSession.setActionHandler('stop',  () => { mediaTarget?.pause(); });
  } catch (_) {}
}

// ── Control buttons ───────────────────────────────────────────────────────────
$('btn-hold').addEventListener('click', () => apiPost('/api/hold'));
$('btn-skip').addEventListener('click', () => apiPost('/api/skip'));
$('btn-lockout').addEventListener('click', () => {
  if (confirm('Lockout this talkgroup?')) apiPost('/api/lockout');
});
$('btn-scan').addEventListener('click', () => apiPost('/api/scan'));

// While listening to a node, Monitor's controls go to it (through Central's
// control channel to the node).
const NODE_CMDS = { '/api/hold': ['hold', 0], '/api/skip': ['skip', 0], '/api/lockout': ['lockout', 0],
                    '/api/scan': ['scan', 0] };

async function apiPost(url) {
  if (source) {
    const held = url.match(/^\/api\/hold\/(\d+)$/);
    const cmd = held ? ['hold', Number(held[1])] : NODE_CMDS[url];
    if (cmd) {
      try {
        return await api('POST', `/api/nodes/${source.id}/command`, { cmd: cmd[0], tgid: cmd[1] });
      } catch (e) {
        sourceNote(e.message, true);
        return null;
      }
    }
  }
  try {
    const r = await fetch(url, { method: 'POST' });
    return r.ok ? r.json() : null;
  } catch (e) {
    console.warn('API call failed:', url, e);
    return null;
  }
}

function flashBtn(el, label) {
  const original = el.querySelector('.call-name')?.textContent;
  if (!original) return;
  el.querySelector('.call-name').textContent = `✓ ${label}`;
  setTimeout(() => { el.querySelector('.call-name').textContent = original; }, 1000);
}

// ── Config sheet ──────────────────────────────────────────────────────────────
const gearBtn     = $('gear-btn');
const rrUrlInput  = $('rr-url');
const rrFetchBtn  = $('rr-fetch-btn');
const rrStatus    = $('rr-status');
const cfgName     = $('cfg-name');
const cfgFreqs    = $('cfg-freqs');
const cfgNac      = $('cfg-nac');
const cfgWacn     = $('cfg-wacn');
const cfgSysid    = $('cfg-sysid');
const cfgSaveBtn  = $('cfg-save-btn');
const saveStatus  = $('save-status');
const manualStatus = $('manual-status');
const rrSignedIn  = $('rr-signed-in');
const rrSigninForm = $('rr-signin-form');
const rrAcctStatus = $('rr-account-status');
const systemsList = $('systems-list');

const escHtml = escapeHtml;

function setStatus(el, cls, text) {
  el.className = el.className.split(' ')[0] + (cls ? ' ' + cls : '');
  el.textContent = text;
}

async function api(method, url, body) {
  const r = await fetch(url, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = {};
  try { data = await r.json(); } catch (_) { /* empty body */ }
  if (!r.ok) throw new Error(data.detail || `Request failed (${r.status})`);
  return data;
}

// The Settings page (⚙). Its own sections are switched in settings.js.
function openSheet() {
  loadRRAccount();
  loadSystems();
  loadBackupStatus();
  loadAlerts();
  loadUnits();
}

// ── Backup ──
// LAN mode: "Sign out everywhere" (security.py makes a new LAN secret).
fetch('/login/status').then(r => r.json()).then(st => {
  if (st && st.lan_mode) $('lan-section').hidden = false;
}).catch(() => {});
$('lan-signout-all').addEventListener('click', async e => {
  const btn = e.currentTarget;
  if (btn.dataset.armed !== '1') {
    btn.dataset.armed = '1';
    btn.textContent = 'Tap again to sign everyone out';
    setTimeout(() => { btn.dataset.armed = ''; btn.textContent = 'Sign out everywhere'; }, 3000);
    return;
  }
  await fetch('/logout?all=1', { method: 'POST' }).catch(() => {});
  location.reload();
});

const backupStatus = $('backup-status');

async function loadBackupStatus() {
  try {
    const s = await api('GET', '/api/backup/status');
    const latest = s.auto[0];
    $('backup-auto').textContent = latest
      ? `Automatic daily copy: last ${new Date(latest.mtime * 1000).toLocaleString()} (keeps ${s.keep} in ${s.dir}). Your RadioReference sign-in is not included.`
      : 'Automatic daily copy: none yet. Your RadioReference sign-in is not included.';
  } catch (_) {}
}

$('backup-file').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  e.target.value = '';
  if (!file) return;
  if (!confirm(`Replace all saved systems, talkgroups, lists, analog presets and dongle setup with "${file.name}"? Your current setup is kept as an automatic copy first.`)) return;
  setStatus(backupStatus, '', 'Restoring…');
  try {
    const text = await file.text();
    const r = await fetch('/api/backup/restore', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: text,
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || `Restore failed (${r.status})`);
    setStatus(backupStatus, 'success', 'Restored. Restart OP25 (Status tab) to use it.');
    loadSystems();
    loadBackupStatus();
  } catch (err) {
    setStatus(backupStatus, 'error', err.message);
  }
});

// ── Radio unit names ──
const unitTags = new Map();   // rid -> name
window.unitTags = unitTags;

async function loadUnits() {
  try {
    const units = await api('GET', '/api/units');
    unitTags.clear();
    units.forEach(u => unitTags.set(u.rid, u.tag));
    renderUnits();
    window.onUnitsChanged?.();
  } catch (_) {}
}

// Ask for a name for a radio unit; empty removes it.
async function nameUnit(rid) {
  rid = Number(rid);
  if (!rid) return;
  const name = prompt(`Name for radio unit ${rid} (e.g. "Engine 214"). Leave empty to remove.`,
                      unitTags.get(rid) || '');
  if (name === null) return;
  try {
    if (name.trim()) await api('PUT', `/api/units/${rid}`, { tag: name.trim() });
    else await api('DELETE', `/api/units/${rid}`);
  } catch (e) { alert(e.message); }
  loadUnits();
}
window.nameUnit = nameUnit;

function renderUnits() {
  const list = $('units-list');
  if (!list) return;
  if (!unitTags.size) {
    list.innerHTML = '<li class="muted-empty">No unit names yet. Tap SRC on the Monitor tab, or add one here.</li>';
    return;
  }
  list.innerHTML = [...unitTags].sort((a, b) => a[0] - b[0]).map(([rid, tag]) => `
    <li class="muted-item" data-rid="${rid}">
      <span class="muted-item-tgid">${rid}</span>
      <span class="muted-item-name">${escapeHtml(tag)}</span>
      <button class="unmute-btn" data-act="rename">Rename</button>
      <button class="unmute-btn" data-act="remove">Remove</button>
    </li>`).join('');
}

srcDisplay.addEventListener('click', () => nameUnit(srcDisplay.dataset.rid));
$('units-list').addEventListener('click', async e => {
  const btn = e.target.closest('[data-act]');
  const rid = btn && Number(btn.closest('[data-rid]').dataset.rid);
  if (!rid) return;
  if (btn.dataset.act === 'rename') return nameUnit(rid);
  try { await api('DELETE', `/api/units/${rid}`); } catch (_) {}
  loadUnits();
});
$('unit-add').addEventListener('click', () => {
  const rid = Number($('unit-rid').value.trim());
  if (!rid) return;
  $('unit-rid').value = '';
  nameUnit(rid);
});

// ── Alerts (ntfy) ──
const alertStatus = $('alert-status');

function renderAlerts(a) {
  $('alert-url').value = a.url || '';
  $('alert-token').placeholder = a.token_set ? 'Access token (saved; type to replace)' : 'Access token (optional)';
  $('alert-token-clear').style.display = a.token_set ? '' : 'none';
  $('alert-watchdog').checked = a.watchdog;
  $('alert-emergency').checked = a.emergency !== false;
  const watched = alertList.size;
  let line = a.url
    ? `${watched} talkgroup${watched === 1 ? '' : 's'} watched (🔔 in Groups). ${a.sent} sent${a.failed ? `, ${a.failed} failed` : ''}.`
    : 'Not set up.';
  if (a.last_error) line += ` Last error: ${a.last_error}`;
  $('alert-info').textContent = line;
}

async function loadAlerts() {
  try { renderAlerts(await api('GET', '/api/alerts')); } catch (_) {}
}

$('alert-save').addEventListener('click', async () => {
  const body = { url: $('alert-url').value.trim(), watchdog: $('alert-watchdog').checked,
                 emergency: $('alert-emergency').checked };
  const token = $('alert-token').value.trim();
  if (token) body.token = token;
  try {
    renderAlerts(await api('PUT', '/api/alerts', body));
    $('alert-token').value = '';
    setStatus(alertStatus, 'success', 'Saved');
  } catch (e) { setStatus(alertStatus, 'error', e.message); }
});

// Save only sends a token when one is typed, so clearing needs its own button
// (e.g. moving from a self-hosted ntfy to ntfy.sh).
$('alert-token-clear').addEventListener('click', async () => {
  try {
    renderAlerts(await api('PUT', '/api/alerts', { token: '' }));
    $('alert-token').value = '';
    setStatus(alertStatus, 'success', 'Token cleared');
  } catch (e) { setStatus(alertStatus, 'error', e.message); }
});

$('alert-test').addEventListener('click', async () => {
  setStatus(alertStatus, '', 'Sending…');
  try {
    renderAlerts(await api('POST', '/api/alerts/test'));
    setStatus(alertStatus, 'success', 'Sent. Check your phone.');
  } catch (e) { setStatus(alertStatus, 'error', e.message); }
});

// ⚙ opens Settings; a second tap goes back to the page you came from.
let pageBeforeSettings = 'monitor';
gearBtn.addEventListener('click', () => {
  if (currentPage === 'settings') return showPage(pageBeforeSettings);
  pageBeforeSettings = currentPage;
  showPage('settings');
});
window.openSettings = sec => {
  if (currentPage !== 'settings') pageBeforeSettings = currentPage;
  showPage('settings');
  if (sec) window.showSettingsSection?.(sec);
};

// ── RadioReference account ──
let rrAccount = { signed_in: false };

function renderRRAccount() {
  rrSignedIn.hidden = !rrAccount.signed_in;
  rrSigninForm.hidden = rrAccount.signed_in;
  if (rrAccount.signed_in) {
    $('rr-account-name').textContent = `Signed in as ${rrAccount.username}`;
    $('rr-account-sub').textContent = rrAccount.sub_expires
      ? `Premium until ${rrAccount.sub_expires}` : 'Premium account';
  }
  // The app key only needs typing once; leave the field blank to keep the saved one.
  $('rr-appkey').placeholder = rrAccount.app_key_set ? 'API app key (saved)' : 'API app key';
}

async function loadRRAccount() {
  try {
    rrAccount = await api('GET', '/api/rr/account');
    renderRRAccount();
  } catch (e) {
    setStatus(rrAcctStatus, 'error', e.message);
  }
}

rrSigninForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const btn = $('rr-signin-btn');
  btn.disabled = true;
  setStatus(rrAcctStatus, '', 'Checking with RadioReference…');
  try {
    await api('POST', '/api/rr/account', {
      username: $('rr-user').value.trim(),
      password: $('rr-pass').value,
      app_key:  $('rr-appkey').value.trim() || null,
    });
    $('rr-pass').value = '';
    $('rr-appkey').value = '';
    setStatus(rrAcctStatus, 'success', 'Signed in');
    await loadRRAccount();
  } catch (e) {
    setStatus(rrAcctStatus, 'error', e.message);
  } finally {
    btn.disabled = false;
  }
});

$('rr-signout-btn').addEventListener('click', async () => {
  try {
    await api('DELETE', '/api/rr/account');
    setStatus(rrAcctStatus, '', 'Signed out');
  } catch (e) {
    setStatus(rrAcctStatus, 'error', e.message);
  }
  loadRRAccount();
});

// ── Import a trunked system ──
async function importSystem(system, statusEl = rrStatus) {
  setStatus(statusEl, '', 'Downloading from RadioReference…');
  const s = await api('POST', '/api/rr/import', { system: String(system) });
  setStatus(statusEl, 'success',
    `Saved ${s.name}: ${s.sites.length} site${s.sites.length !== 1 ? 's' : ''}, ` +
    `${s.talkgroup_count} talkgroup${s.talkgroup_count !== 1 ? 's' : ''}`);
  await loadSystems();
  return s;
}

rrFetchBtn.addEventListener('click', async () => {
  const value = rrUrlInput.value.trim();
  if (!value) return;
  rrFetchBtn.disabled = true;
  try {
    await importSystem(value);
    rrUrlInput.value = '';
  } catch (e) {
    setStatus(rrStatus, 'error', e.message);
  } finally {
    rrFetchBtn.disabled = false;
  }
});

// ── Saved systems ──
function siteLabel(site) {
  const cc = site.freqs.filter(f => f.use === 'd' || f.use === 'a').map(f => f.freq_mhz);
  const num = [site.rfss, site.site_number].filter(Boolean).join('-');
  const name = [num, site.description].filter(Boolean).join(' ') || 'Site';
  return cc.length ? `${name} (${cc[0]}${cc.length > 1 ? ` +${cc.length - 1}` : ''})` : `${name} (no control channel)`;
}

async function loadSystems() {
  let systems;
  try {
    systems = await api('GET', '/api/systems');
  } catch (e) {
    setStatus(saveStatus, 'error', e.message);
    return;
  }
  if (!systems.length) {
    systemsList.innerHTML = '<li class="muted-empty">No saved systems yet</li>';
    return;
  }
  const details = await Promise.all(systems.map(s => api('GET', `/api/systems/${s.id}`).catch(() => null)));
  systemsList.innerHTML = '';
  details.filter(Boolean).forEach(sys => systemsList.appendChild(renderSystem(sys)));
}

// Sites Squelch heard over the air for this system (server/learner.py): the
// one OP25 decodes, plus neighbours its control channel announces. The
// watchdog tries their control channels when the control channel is lost.
function learnedSitesHtml(sites) {
  if (!sites || !sites.length) return '';
  const ago = t => {
    const m = Math.round((Date.now() / 1000 - t) / 60);
    return m < 1 ? 'just now' : m < 60 ? `${m}m ago` : m < 1440 ? `${Math.round(m / 60)}h ago` : `${Math.round(m / 1440)}d ago`;
  };
  const rows = sites.map(x => {
    const cc = [x.cc_mhz, ...(x.alt_cc ? x.alt_cc.split(',') : [])].filter(Boolean).join(', ');
    const how = x.source === 'decoded'
      ? `decoded ${ago(x.last_verified || x.last_seen)}`
      : `announced by a neighbour ${ago(x.last_seen)}`;
    const nac = x.nac ? ` · NAC ${x.nac.toString(16).toUpperCase()}` : '';
    return `<li><b>Site ${escHtml(x.rfss)}-${escHtml(x.site)}</b> · ${escHtml(cc)}${nac} · ${escHtml(how)}</li>`;
  }).join('');
  return `<details class="learned-sites"><summary>Heard over the air: ${sites.length} site${sites.length === 1 ? '' : 's'}</summary>
    <ul>${rows}</ul>
    <div class="config-hint">If the control channel is lost, the watchdog tries these before giving up.</div></details>`;
}

function renderSystem(sys) {
  const li = document.createElement('li');
  li.className = 'system-card' + (sys.active ? ' active' : '');
  const meta = [
    sys.system_type,
    sys.location,
    `${sys.sites.length} site${sys.sites.length !== 1 ? 's' : ''}`,
    `${sys.talkgroup_count} talkgroups`,
    sys.source === 'manual' ? 'entered by hand' : `RR ${sys.rr_sid}`,
  ].filter(Boolean).join(' · ');
  const options = sys.sites.map(site =>
    `<option value="${site.id}" ${site.id === sys.active_site_id ? 'selected' : ''}>${escHtml(siteLabel(site))}</option>`
  ).join('');
  li.innerHTML = `
    <div class="system-head">
      <span class="system-name">${escHtml(sys.name)}</span>
      ${sys.active ? '<span class="system-badge">IN USE</span>' : ''}
    </div>
    <div class="system-meta">${escHtml(meta)}</div>
    ${learnedSitesHtml(sys.learned_sites)}
    <div class="system-controls">
      <select class="site-select" aria-label="Site">${options}</select>
      <select class="mod-select" aria-label="Modulation">
        <option value="cqpsk" ${sys.modulation === 'cqpsk' ? 'selected' : ''}>CQPSK</option>
        <option value="c4fm" ${sys.modulation === 'c4fm' ? 'selected' : ''}>C4FM</option>
      </select>
    </div>
    <div class="system-actions">
      <button class="rr-fetch-btn edit-btn">Edit</button>
      <button class="rr-fetch-btn use-btn">${sys.active ? 'Update trunk.tsv' : 'Use this system'}</button>
      ${sys.rr_sid ? '<button class="rr-fetch-btn refresh-btn">Refresh from RR</button>' : ''}
      <button class="muted-clear-btn delete-btn">Delete</button>
    </div>`;

  const siteSel = li.querySelector('.site-select');
  li.querySelector('.edit-btn').addEventListener('click', () => window.openSystemEditor?.(sys.id));
  li.querySelector('.mod-select').addEventListener('change', async (ev) => {
    try {
      await api('PATCH', `/api/systems/${sys.id}`, { modulation: ev.target.value });
    } catch (e) {
      setStatus(saveStatus, 'error', e.message);
    }
  });
  li.querySelector('.use-btn').addEventListener('click', async (ev) => {
    ev.target.disabled = true;
    try {
      await api('POST', `/api/systems/${sys.id}/activate`, { site_id: Number(siteSel.value) || null });
      setStatus(saveStatus, 'success', `✓ ${sys.name} written to trunk.tsv — restart the op25 service to apply`);
      await loadSystems();
    } catch (e) {
      setStatus(saveStatus, 'error', e.message);
      ev.target.disabled = false;
    }
  });
  li.querySelector('.refresh-btn')?.addEventListener('click', async (ev) => {
    ev.target.disabled = true;
    try {
      await importSystem(sys.rr_sid, saveStatus);
    } catch (e) {
      setStatus(saveStatus, 'error', e.message);
      ev.target.disabled = false;
    }
  });
  li.querySelector('.delete-btn').addEventListener('click', async () => {
    // Two-tap delete instead of confirm(), which blocks on iPad home-screen apps.
    const btn = li.querySelector('.delete-btn');
    if (btn.dataset.armed !== '1') {
      btn.dataset.armed = '1';
      btn.textContent = 'Tap again to delete';
      setTimeout(() => { btn.dataset.armed = ''; btn.textContent = 'Delete'; }, 3000);
      return;
    }
    try {
      await api('DELETE', `/api/systems/${sys.id}`);
      await loadSystems();
    } catch (e) {
      setStatus(saveStatus, 'error', e.message);
    }
  });
  return li;
}

// ── Manual entry ──
cfgSaveBtn.addEventListener('click', async () => {
  const name = cfgName.value.trim();
  const freqs = cfgFreqs.value.split('\n').map(f => f.trim()).filter(Boolean);

  if (!name || freqs.length === 0) {
    setStatus(manualStatus, 'error', 'System name and at least one frequency are required');
    return;
  }

  cfgSaveBtn.disabled = true;
  setStatus(manualStatus, '', 'Saving…');
  try {
    await api('POST', '/api/config', {
      name,
      control_channels: freqs,
      nac:   cfgNac.value.trim()   || '0',
      wacn:  cfgWacn.value.trim()  || '0',
      sysid: cfgSysid.value.trim() || '0',
    });
    setStatus(manualStatus, 'success', '✓ Saved — restart op25 service to apply');
    loadSystems();
  } catch (e) {
    setStatus(manualStatus, 'error', e.message);
  } finally {
    cfgSaveBtn.disabled = false;
  }
});

// ── Signal (decode quality) ────────────────────────────────────────────────────
const SIG_WORDS = { good: 'Good', fair: 'Fair', poor: 'Poor', none: '—' };

function signalText(sig) {
  if (!sig) return 'Decode — (OP25 not responding)';
  if (sig.paused) {
    const last = sig.rate != null ? `, last ${Math.round(sig.rate)} msg/s` : '';
    return `Decode paused while the dongle follows a call${last}`;
  }
  if (sig.silent_for != null && sig.silent_for > 3) {
    return `No control channel for ${Math.round(sig.silent_for)}s`;
  }
  if (sig.rate == null) return 'Decode — measuring…';
  const parts = [`Decode ${SIG_WORDS[sig.level] || '—'}`, `${Math.round(sig.rate)} msg/s`];
  if (sig.error_hz != null) {
    parts.push(`tuning ${sig.error_hz > 0 ? '+' : ''}${Math.round(sig.error_hz)} Hz`);
  }
  return parts.join(' · ');
}

function renderSignal(sig) {
  const level = sig ? sig.level : 'none';
  sigMeter.dataset.level = level;
  sigMeter.classList.toggle('paused', !!(sig && sig.paused));
  sigBar.style.width = `${sig ? sig.pct || 0 : 0}%`;
  sigLabel.textContent = signalText(sig);
}

async function refreshSignal() {
  let data;
  try {
    const r = await fetch('/api/signal');
    if (!r.ok) return;
    data = await r.json();
  } catch (e) {
    return;
  }
  const cur = data.current || {};
  const card = $('sig-card');
  card.dataset.level = cur.offline ? 'none' : cur.level;
  $('sig-state').textContent = cur.offline ? 'OP25 not responding'
    : cur.paused ? 'paused (on a call)'
    : (SIG_WORDS[cur.level] || '—').toLowerCase();
  const th = data.thresholds || {};
  $('sig-detail').textContent = cur.offline ? ''
    : `${signalText(cur)}. Green is ${th.good}+ msg/s, yellow ${th.fair}+. ` +
      'Move the antenna and watch this rise.';
  drawSignalGraph(data);
}

function drawSignalGraph(data) {
  const svg = $('sig-graph');
  const W = 360, H = 80;
  const hist = data.history || [];
  const th = data.thresholds || { good: 25, fair: 10, full_scale: 40 };
  const step = data.step || 10;
  const slots = Math.round(3600 / step);
  const full = Math.max(th.full_scale || 40, ...hist.map(p => p.rate || 0));
  const y = v => H - (Math.min(v, full) / full) * (H - 4);
  const bw = W / slots;
  const now = hist.length ? hist[hist.length - 1].t : 0;
  const color = { good: 'var(--accent)', fair: 'var(--warn)', poor: 'var(--danger)' };
  let out = '';
  for (const [v, cls] of [[th.good, 'good'], [th.fair, 'fair']]) {
    out += `<line class="sig-th sig-th-${cls}" x1="0" x2="${W}" y1="${y(v)}" y2="${y(v)}" />`;
  }
  for (const p of hist) {
    const slot = slots - 1 - Math.round((now - p.t) / step);
    if (slot < 0) continue;
    const x = slot * bw;
    if (p.rate == null) {
      out += `<rect x="${x}" y="0" width="${bw}" height="${H}" class="sig-gap" />`;
      continue;
    }
    const top = Math.min(y(p.rate), H - 2);   // a sliver even at zero
    out += `<rect x="${x}" y="${top}" width="${Math.max(bw - 0.3, 0.5)}" height="${H - top}" ` +
           `fill="${color[p.level] || 'var(--text-dim)'}" />`;
  }
  svg.innerHTML = out;
  $('sig-axis-start').textContent = hist.length ? '1 h ago' : 'collecting…';
}

// ── Tab navigation ────────────────────────────────────────────────────────────
let statusPollTimer = null;

let currentPage = 'monitor';
// Pages other scripts load when shown: window.onPageShown[page]()
window.onPageShown = window.onPageShown || {};

function showPage(page) {
  currentPage = page;
  document.querySelectorAll('.nav-tab').forEach(t => t.classList.toggle('active', t.dataset.page === page));
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('active', p.id === `page-${page}`));
  gearBtn.classList.toggle('active', page === 'settings');
  gearBtn.setAttribute('aria-pressed', String(page === 'settings'));

  clearInterval(statusPollTimer);
  if (page === 'status') {
    refreshStatus();
    statusPollTimer = setInterval(refreshStatus, 4000);
  } else if (page === 'groups') {
    refreshTgList();
  } else if (page === 'settings') {
    openSheet();
    renderMutedGroups();
  }
  window.onPageShown[page]?.();
}
window.showPage = showPage;

document.querySelectorAll('.nav-tab').forEach(tab => {
  tab.addEventListener('click', () => showPage(tab.dataset.page));
});

// ── Record button ─────────────────────────────────────────────────────────────
const recordBtn = $('record-btn');
let isRecording = false;
let recTimerInterval = null;
let recSeconds = 0;

recordBtn.addEventListener('click', async () => {
  if (isRecording) {
    const data = await apiPost('/api/record/stop');
    setRecordingState(false);
  } else {
    const data = await apiPost('/api/record/start');
    if (data && data.ok) setRecordingState(true);
  }
});

function setRecordingState(recording) {
  isRecording = recording;
  recordBtn.classList.toggle('recording', recording);
  clearInterval(recTimerInterval);
  if (recording) {
    recSeconds = 0;
    recTimerInterval = setInterval(() => {
      recSeconds++;
      recordBtn.title = formatDuration(recSeconds);
    }, 1000);
  } else {
    recordBtn.title = 'Record';
    // Refresh recordings list if status tab is open
    if (document.getElementById('page-status').classList.contains('active')) {
      refreshStatus();
    }
  }
}

function formatDuration(sec) {
  const m = Math.floor(sec / 60).toString().padStart(2, '0');
  const s = (sec % 60).toString().padStart(2, '0');
  return `${m}:${s}`;
}

// ── Status page ───────────────────────────────────────────────────────────────
async function refreshStatus() {
  let data;
  try {
    const r = await fetch('/api/services');
    data = await r.json();
  } catch (e) {
    return;
  }

  // Services
  for (const [name, state] of Object.entries(data.services || {})) {
    const cardId = `svc-${name}`;
    const card = document.getElementById(cardId);
    if (!card) continue;
    const dot   = card.querySelector('.svc-dot');
    const label = card.querySelector('.svc-state');
    dot.className = 'svc-dot';
    if (state === 'active') dot.classList.add('active');
    else if (state === 'failed') dot.classList.add('failed');
    else if (state === 'inactive') dot.classList.add('inactive');
    label.textContent = state;
  }

  // Dependencies
  setDep('dep-op25api', data.op25_api,  data.op25_api  ? 'Responding' : 'Unreachable');
  setDep('dep-ffmpeg',  data.ffmpeg,    data.ffmpeg    ? 'Available'  : 'Not found');
  if (data.audio) {
    const a = data.audio;
    const who = `${a.listeners} listener${a.listeners !== 1 ? 's' : ''}`;
    const healthy = !a.running || a.upstream === 'live' || a.upstream === 'listening';
    const label = !a.running ? 'Idle (no listeners)'
      : a.upstream === 'live' ? `Live · ${who}`
      : a.upstream === 'listening' ? `Waiting for a call · ${who}`
      : `${a.upstream === 'connecting' ? 'Connecting' : 'Reconnecting'}${a.last_error ? ` — ${a.last_error}` : ''}`;
    setDep('dep-audio', healthy, label);
  }
  setDep('dep-rtlsdr',  data.rtlsdr,   data.rtlsdr   ? 'Detected'   : 'Not detected');
  if (data.watchdog) renderWatchdog(data.watchdog);
  refreshSignal();

  // Sync recording state from server (e.g. after page reload)
  if (data.recording && !isRecording) setRecordingState(true);
  if (!data.recording && isRecording) setRecordingState(false);

  // Recordings list
  try {
    const r2 = await fetch('/api/record/list');
    const recordings = await r2.json();
    renderRecordings(recordings);
  } catch (e) {}
}

function setDep(id, ok, label) {
  const el = document.getElementById(id);
  if (!el) return;
  el.querySelector('.dep-icon').textContent = ok ? '✓' : '✗';
  el.querySelector('.dep-icon').style.color = ok ? 'var(--accent)' : 'var(--danger)';
  el.querySelector('.dep-val').textContent  = label;
}

function renderRecordings(list) {
  const ul = $('rec-list');
  if (!list.length) {
    ul.innerHTML = '<li class="call-item-empty">No recordings yet</li>';
    return;
  }
  ul.innerHTML = list.map(f => {
    const sizeMB = (f.size / 1024 / 1024).toFixed(1);
    const name   = f.name.replace(/^squelch_/, '').replace(/\.mp3$/, '').replace(/_/g, ' ');
    return `
      <li class="rec-item">
        <span class="rec-item-name" title="${escapeHtml(f.name)}">${escapeHtml(name)}</span>
        <span class="rec-item-size">${sizeMB} MB</span>
        <a class="rec-dl-btn" href="/api/record/download/${encodeURIComponent(f.name)}" download="${escapeHtml(f.name)}">↓</a>
        <button class="rec-del-btn" data-file="${escapeHtml(f.name)}" title="Delete">✕</button>
      </li>`;
  }).join('');

  ul.querySelectorAll('.rec-del-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!confirm(`Delete ${btn.dataset.file}?`)) return;
      await fetch(`/api/record/${encodeURIComponent(btn.dataset.file)}`, { method: 'DELETE' });
      refreshStatus();
    });
  });
}

// Restart buttons
document.querySelectorAll('.restart-btn[data-svc]').forEach(btn => {
  btn.addEventListener('click', async () => {
    const svc = btn.dataset.svc;
    btn.disabled = true;
    btn.classList.add('restarting');
    btn.textContent = '…';

    let failed = null;
    try {
      await api('POST', `/api/services/${svc}/restart`);
    } catch (e) {
      // Restarting op25-web can cut its own answer off: that's expected.
      if (!(svc === 'op25-web' && e instanceof TypeError)) failed = e.message;
    }

    if (failed) {
      btn.textContent = 'Failed';
      btn.title = failed;
      setTimeout(() => {
        btn.disabled = false;
        btn.classList.remove('restarting');
        btn.textContent = 'Restart';
        refreshStatus();
      }, 4000);
    } else if (svc === 'op25-web') {
      // Restarting our own server — reload after delay
      btn.textContent = 'Reconnecting';
      setTimeout(() => location.reload(), 4000);
    } else {
      setTimeout(() => {
        btn.disabled = false;
        btn.classList.remove('restarting');
        btn.textContent = 'Restart';
        refreshStatus();
      }, 3000);
    }
  });
});

// ── Groups tab ────────────────────────────────────────────────────────────────
let allTalkgroups = [];   // full list from OP25
let tgSearchQuery  = '';

const tgSearchEl = $('tg-search');
const tgListEl   = $('tg-list');
const groupsMeta = $('groups-meta');

tgSearchEl.addEventListener('input', () => {
  tgSearchQuery = tgSearchEl.value.trim().toLowerCase();
  renderTgList();
});

async function refreshTgList() {
  // Only fetch from server if the tab is visible or list is empty
  try {
    const r = await fetch('/api/talkgroups');
    if (r.ok) {
      allTalkgroups = await r.json();
    }
  } catch (_) {}
  renderTgList();
}

function renderTgList() {
  const filtered = tgSearchQuery
    ? allTalkgroups.filter(tg =>
        String(tg.tgid).includes(tgSearchQuery) ||
        (tg.tag || '').toLowerCase().includes(tgSearchQuery)
      )
    : allTalkgroups;

  const total   = allTalkgroups.length;
  const showing = filtered.length;
  // These are always the talkgroups of the system OP25 runs now (its tags file).
  const sys = systemName.textContent && systemName.textContent !== '—' ? ` · ${systemName.textContent}` : '';
  groupsMeta.textContent = (tgSearchQuery
    ? `${showing} of ${total} talkgroup${total !== 1 ? 's' : ''}`
    : `${total} talkgroup${total !== 1 ? 's' : ''}`) + sys;

  if (!filtered.length) {
    tgListEl.innerHTML = `<li class="call-item-empty">${total ? 'No matches' : 'No talkgroups — OP25 not connected'}</li>`;
    return;
  }

  const speakerOnSvg  = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>`;
  const speakerOffSvg = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>`;
  const bellSvg = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>`;
  const lockoutOffSvg = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="4.93" y1="4.93" x2="19.07" y2="19.07"/></svg>`;

  tgListEl.innerHTML = filtered.map(tg => {
    const muted   = isMuted(tg.tgid);
    const locked  = isLockedOut(tg.tgid);
    const alerting = alertList.has(Number(tg.tgid));
    const active  = currentCall && currentCall.tgid === tg.tgid;
    const classes = ['tg-item', active ? 'is-active' : '', muted ? 'is-muted' : '', locked ? 'is-lockedout' : ''].filter(Boolean).join(' ');
    return `
      <li class="${classes}" data-tgid="${escapeHtml(tg.tgid)}" data-tag="${escapeHtml(tg.tag || '')}">
        <span class="tg-active-dot"></span>
        <span class="tg-tgid">${escapeHtml(tg.tgid)}</span>
        <span class="tg-name">${escapeHtml(tg.tag || 'Unknown')}</span>
        <div class="tg-actions">
          <button class="tg-action-btn tg-prio-btn${(tg.priority ?? 3) < 3 ? ' prio-high' : ''}"
            data-tgid="${escapeHtml(tg.tgid)}" data-prio="${escapeHtml(tg.priority ?? 3)}"
            title="Priority (1 = highest)">P${escapeHtml(tg.priority ?? 3)}</button>
          <button class="tg-action-btn tg-alert-btn${alerting ? ' alert-on' : ''}"
            data-tgid="${escapeHtml(tg.tgid)}" data-tag="${escapeHtml(tg.tag || '')}"
            title="${alerting ? 'Stop alerts' : 'Alert me when active'}">
            ${bellSvg}
          </button>
          <button class="tg-action-btn tg-mute-btn${muted ? ' mute-on' : ''}"
            data-tgid="${escapeHtml(tg.tgid)}" data-tag="${escapeHtml(tg.tag || '')}"
            title="${muted ? 'Unmute' : 'Mute'}">
            ${muted ? speakerOffSvg : speakerOnSvg}
          </button>
          <button class="tg-action-btn tg-lockout-btn${locked ? ' lockout-on' : ''}"
            data-tgid="${escapeHtml(tg.tgid)}" data-tag="${escapeHtml(tg.tag || '')}"
            title="${locked ? 'Remove lockout' : 'Lockout'}">
            ${lockoutOffSvg}
          </button>
        </div>
      </li>`;
  }).join('');

  tgListEl.querySelectorAll('.tg-mute-btn').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      toggleMute(btn.dataset.tgid, btn.dataset.tag);
    });
  });

  tgListEl.querySelectorAll('.tg-prio-btn').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      setPriority(btn.dataset.tgid, btn.dataset.prio);
    });
  });

  tgListEl.querySelectorAll('.tg-alert-btn').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      toggleAlert(btn.dataset.tgid, btn.dataset.tag);
    });
  });

  tgListEl.querySelectorAll('.tg-lockout-btn').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      toggleLockout(btn.dataset.tgid, btn.dataset.tag);
    });
  });
}

// Keep active dot in sync without full re-render
function updateTgActiveState(tgid) {
  tgListEl.querySelectorAll('.tg-item').forEach(el => {
    const active = Number(el.dataset.tgid) === Number(tgid);
    el.classList.toggle('is-active', active);
  });
}

// ── Boot ──────────────────────────────────────────────────────────────────────
connectWS();
loadUnits();


// ── Listening to a node ───────────────────────────────────────────────────────
// Central (any Squelch with nodes paired) can follow one of its nodes on
// Monitor: the audio plays straight from the node's own /stream (your phone
// needs to reach the node over Tailscale), what's playing and the controls
// come through Central's control channel to the node. Calls, transcripts and
// incidents stay on Central either way.
const SOURCE_KEY = 'squelch.monitor.source';

function sourceNote(text, isError) {
  const el = $('source-note');
  el.textContent = text || '';
  el.classList.toggle('error-text', !!isError);
}

async function loadSources() {
  let res;
  try { res = await api('GET', '/api/nodes'); } catch (_) { return; }
  sourceNodes = (res.nodes || []).filter(n => !n.revoked);
  const row = $('source-row');
  row.hidden = res.role === 'node' || !sourceNodes.length;
  if (row.hidden) { if (source) pickSource(''); return; }
  const pick = $('source-pick');
  pick.innerHTML = '<option value="">This box</option>' + sourceNodes.map(n =>
    `<option value="${escapeHtml(n.id)}"${n.url ? '' : ' disabled'}>${escapeHtml(n.name)}${
      !n.url ? ' (no address)' : n.online ? '' : ' (offline)'}</option>`).join('');
  const want = source ? source.id : (localStorage.getItem(SOURCE_KEY) || '');
  const n = sourceNodes.find(x => x.id === want && x.url);
  pick.value = n ? n.id : '';
  if ((n ? n.id : '') !== (source ? source.id : '')) pickSource(pick.value, true);
  else if (source) showNodeLive(n);
}

function pickSource(id, quiet) {
  const n = sourceNodes.find(x => x.id === id && x.url) || null;
  source = n ? { id: n.id, name: n.name, url: n.url.replace(/\/+$/, '') } : null;
  if (!quiet) localStorage.setItem(SOURCE_KEY, source ? source.id : '');
  $('source-pick').value = source ? source.id : '';
  currentCall = null;
  clipNow = null;
  updateStatus({});
  if (source) {
    showNodeLive(n);
  } else {
    sourceNote('');
    fetch('/api/status').then(r => r.ok ? r.json() : null).then(s => {
      if (s && !source && !s.error) updateStatus(s);
    }).catch(() => {});
  }
  if (wantAudio) { audioAttempt = 0; connectAudio(); }
}

function showNodeLive(n) {
  if (!n) return;
  if (!n.online || !n.live) {
    sourceNote(`${n.name} isn't connected to this box right now. Audio still plays if your device can reach it.`, true);
    setConnectionState('error');
    return;
  }
  sourceNote(`Audio from ${n.name} directly`);
  const st = n.live.status;
  if (st && !st.error) { setConnectionState('live'); updateStatus(st); }
  else { setConnectionState('error'); renderSignal(null); }
}

function onNodeStatus(msg) {
  const n = sourceNodes.find(x => x.id === msg.node);
  if (!n) { loadSources(); return; }      // a node that just paired
  const wasOnline = n.online;
  n.online = msg.online;
  n.live = msg.live;
  if (wasOnline !== msg.online) {
    const opt = $('source-pick').querySelector(`option[value="${CSS.escape(n.id)}"]`);
    if (opt && n.url) opt.textContent = n.name + (n.online ? '' : ' (offline)');
  }
  if (source && source.id === msg.node) showNodeLive(n);
}

$('source-pick').addEventListener('change', e => pickSource(e.target.value));
loadSources();
