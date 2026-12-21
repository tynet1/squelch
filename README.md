# Squelch

A headless OP25 P25 trunked radio remote — stream audio, monitor calls, and manage talkgroups from your iPad (or any browser) over Tailscale.

![Monitor tab showing live call with talkgroup, RSSI, and audio controls](https://img.shields.io/badge/status-beta-yellow) ![Python](https://img.shields.io/badge/python-3.10%2B-blue) ![License](https://img.shields.io/badge/license-MIT-green)

---

## What it does

- **Streams live P25 audio** to your browser via MP3 (iOS Safari compatible)
- **Real-time status** via WebSocket — current talkgroup, frequency, RSSI, NAC, source unit
- **Mute talkgroups** per-TG, shared by every browser
- **Auto-lockout** — mark a TG locked out and Squelch fires the OP25 lockout command the instant it goes active, even with no browser open
- **Self-healing audio** — the player reconnects on its own with backoff, and the server rides out OP25 feed drops
- **Call log** with per-call audio: search, replay, star the ones to keep (Calls tab)
- **Record** a stretch of audio server-side to MP3, download or delete from the Status tab
- **RadioReference import** — sign in with your RadioReference Premium account and import any trunked system by ID: every site, control channel and talkgroup, through RR's official API
- **Saved systems** — imported and hand-entered systems are kept in a local database, so switching systems or sites is one tap and never needs a re-import
- **Analog listening** — tune any conventional NBFM / AM / WFM / SSB frequency from the Analog tab, with saved presets
- **Service dashboard** — live systemd status for `op25` and `op25-web` with one-tap restart buttons
- **Five-tab UI** optimized for iPad: Monitor · Calls · Groups · Analog · Status

---

## Hardware

| Item | Notes |
|------|-------|
| RTL-SDR dongle | RTL-SDR Blog V3 recommended |
| Linux box | Ubuntu 22.04 LTS tested; Debian 12 should work |
| Tailscale | Already installed on the host — access from anywhere |

One RTL-SDR = one role (OP25 **or** ADS-B, not both simultaneously). Need ADS-B too? That's a separate project and a second dongle.

### Two dongles: one locked to the control channel, one for voice

With a single dongle, OP25 leaves the control channel whenever it follows a call, so grants for other talkgroups are missed until the call ends. With two dongles, Squelch pins one to the control channel and lets the other follow voice grants.

1. Give each dongle a unique serial (`rtl_eeprom -d <index> -s P25-VOICE`, then replug). Don't use a dongle another service already owns, such as an ADS-B receiver.
2. In the web UI: **Status → Receivers → Dongle setup**, choose **Two dongles**, pick the control and voice dongles by serial, then **Save & restart OP25**.

Settings live in `config/sdr.json` (see `config/sdr.json.example`). On every start, `op25.service` regenerates `config/op25.json` from `trunk.tsv` and `sdr.json` (`python -m server.op25_config --print` shows it) and runs boatbod's `multi_rx.py`. The pinning is done by `op25_ext/squelch_tk_p25.py`, a thin wrapper around upstream `tk_p25.py`.


### DMR systems with SDRTrunk (third dongle)

OP25 can't follow DMR Capacity Plus, so Squelch runs [SDRTrunk](https://github.com/DSheirer/sdrtrunk) headless next to it, on a dongle of its own. SDRTrunk follows every call on the system at once (all repeaters have to fit inside about 2.2 MHz), and hands each finished call to Squelch, which logs it in **Calls** like a P25 call and plays it in **Monitor** once P25 is quiet. DMR calls in Monitor are a few seconds behind live, because SDRTrunk sends a call when it ends; a live P25 call always cuts a DMR replay off.

1. Plug in the third dongle and give it its own serial (`rtl_eeprom -d <index> -s SDRTRUNK`, then replug). OP25's dongles must be picked by serial too (Dongle setup above), or OP25 might grab SDRTrunk's.
2. `./update.sh` (or `install.sh`) downloads the pinned SDRTrunk release (about 130 MB, checksum-verified) into `sdrtrunk/` and installs `squelch-sdrtrunk.service`. It stays off until step 3. It also builds JMBE, the AMBE codec that turns DMR voice into audio, from source on the box (into `sdrtrunk/jmbe/`; it installs `openjdk-21-jdk-headless` if there's no Java 17+ compiler). JMBE is published only as source for each user to compile, so Squelch never ships the jar. Without it the Status card says "DMR audio codec missing" and no DMR calls arrive.
3. **Status → DMR (SDRTrunk) → SDRTrunk setup**: pick the dongle, tick **Run SDRTrunk**, **Save & restart SDRTrunk**. The card turns green once SDRTrunk checks in (about 20 seconds).

Systems live in `config/sdrtrunk.json`, created from `config/sdrtrunk.json.example` (American Airlines at Sky Harbor, RadioReference system 13760: four repeaters, 21 talkgroups). On every start the service rebuilds SDRTrunk's playlist and its tuner list from that file (`python -m server.sdrtrunk write`), disabling every dongle except SDRTrunk's. SDRTrunk's own logs are in `sdrtrunk/home/SDRTrunk/logs/`; `journalctl -u squelch-sdrtrunk -f` shows them too. To add another Capacity Plus system, paste its RadioReference id or link under **Status → DMR (SDRTrunk) → SDRTrunk setup → Add a DMR system from RadioReference** (needs the RadioReference sign-in under ⚙). Squelch takes the first site's repeaters in LCN order and its clear talkgroups. Adding a system again refreshes it and keeps your talkgroup settings.

What works for DMR, next to P25:

- **Groups**: a picker at the top switches between P25 and each DMR system. Each DMR talkgroup has its own mute, lockout, alert and priority, kept in `config/sdrtrunk.json`. They don't touch P25's lists, so P25 TG 110 and American Airlines TG 110 are separate. Tap a name to rename it (this applies at once). Talkgroups heard on the air but not in the list show up too, and setting anything on one adds it. **Remove this DMR system** sits at the bottom.
- **Monitor**: while a DMR call is playing, HOLD, SKIP, LOCKOUT and SCAN act on it. SDRTrunk has no live controls, so Squelch does this itself. HOLD plays only that talkgroup's DMR calls (the others are still logged) and SCAN releases it. You can also hold a DMR talkgroup by tapping it in Groups. SKIP cuts the replay off. LOCKOUT locks the talkgroup out on that DMR system. When several DMR calls are waiting, the lowest priority number plays first. While OP25 holds a P25 talkgroup, DMR calls wait in Calls instead of playing.
- **DMR on air**: Monitor shows DMR calls while they are still on the air (talkgroup, radio, frequency), read from SDRTrunk's call event logs (`sdrtrunk/home/SDRTrunk/event_logs/`, pruned after 2 days). The audio follows when the call ends. The Status card shows the last time SDRTrunk decoded anything. SDRTrunk doesn't report decode quality, so there is no DMR signal meter.
- **Calls, replay, export, alerts**: same as P25.
- **Not available for DMR**: live audio (SDRTrunk sends a call only once it ends), the emergency flag (its upload doesn't carry one), radio unit names, learn mode, and the watchdog's recovery steps. systemd restarts SDRTrunk if it crashes.

### Release both radios

**Status → Radios → Release both radios** stops OP25 and SDRTrunk, and ends learn mode and analog listening, so every dongle is free for something else. They stay stopped through a reboot (marker `config/.radios_released`, checked by both services' `ExecCondition`). While the radios are released, the watchdog leaves things alone, and learn mode, analog listening and service restarts refuse to start. The header shows **RADIOS OFF**. **Turn radios on** starts OP25, then SDRTrunk (if it is turned on).
---

## Install

```bash
git clone https://github.com/tynet1/squelch.git
cd squelch
chmod +x install.sh
./install.sh
```

The install script will:

1. Install system packages (`gnuradio`, `gr-osmosdr`, `rtl-sdr`, `ffmpeg`, etc.)
2. Clone and build [boatbod/op25](https://github.com/boatbod/op25) at a pinned, tested commit (`OP25_REF` in `install.sh`)
3. Set up RTL-SDR udev rules and add your user to `plugdev`
4. Create a Python venv and install server dependencies
5. Register `op25.service` and `op25-web.service` with systemd
6. Publish the web UI on your tailnet over HTTPS with `tailscale serve`

**Why OP25 is pinned:** `op25_ext/squelch_tk_p25.py` patches internals of upstream `tk_p25.py`. At startup it checks that every method it relies on still exists with the same parameters and refuses to start otherwise (look for `[squelch]` in `journalctl -u op25`). To move to a newer boatbod, run `OP25_APPS=op25/op25/gr-op25_repeater/apps pytest tests/test_squelch_tk_p25.py` against it, then bump `OP25_REF`.

> ⚠️ The OP25 build takes a few minutes — gnuradio OOT modules require a full cmake compile.

---

## Update

From the squelch folder on the radio box, as your normal user (not `sudo`):

```bash
./update.sh
```

It pulls the latest code (`git pull --ff-only`, and stops if you have local edits), refreshes the Python packages, rewrites the systemd units, sudoers rule and USB reset helper, rebuilds OP25 **only** if the pinned `OP25_REF` changed, then restarts `op25` and `op25-web` and checks both came back. Your config, `squelch.env`, database and recordings are left alone.

OP25 doesn't build with CMake 4. If your system cmake is 4.x, `update.sh` stops before touching OP25; put a CMake 3 somewhere (e.g. `python3 -m venv ~/cmake3 && ~/cmake3/bin/pip install 'cmake<4'`) and set `CMAKE=/home/you/cmake3/bin/cmake` in `squelch.env` or on the command line. A venv made with `uv` (no pip) is handled: `update.sh` uses `python -m pip`, then `ensurepip`, then `uv pip`.

### Ports

Squelch's OP25s and web server listen on localhost ports. If another program on the box already uses one (binding `127.0.0.1:N` fails when anything holds `0.0.0.0:N`), move it in `squelch.env` and restart both services:

| Variable | Default | What listens there |
|---|---|---|
| `SQUELCH_PORT` | `8888` | the web UI |
| `SQUELCH_OP25_HTTP_PORT` | `8080` | OP25's http terminal (Squelch talks to it) |
| `SQUELCH_OP25_AUDIO_PORT` | `23456` | OP25's voice audio (UDP) |
| `SQUELCH_LEARN_OP25_PORT` | `8090` | learn mode's private OP25 http terminal |
| `SQUELCH_LEARN_AUDIO_PORT` | `23457` | learn mode's private OP25 audio (UDP) |

Learn mode checks its port before a run and refuses to start if it's taken. A candidate whose check couldn't start OP25 is marked "not checked (OP25 error)" with the reason, not "not P25", and a run whose first three checks all fail to start stops with the reason.

If an update adds a database change, the first start copies `config/squelch.db` to `config/squelch.db.bak-v<N>` before changing it. To go back to an older version after that, restore that copy too (with op25-web stopped, deleting `squelch.db-wal` and `squelch.db-shm` first).

---

## Configure

Pick a system in the web UI. Squelch writes `config/trunk.tsv` (and a talkgroup tags file) for OP25.

**Option A — RadioReference import (Premium)**

This uses RadioReference's official web service, which needs two things:

- a **RadioReference Premium** subscription, and
- an **API app key**. Request one (free for scanner tools) at <https://www.radioreference.com/account/api/apply> while signed in. RR reviews requests by hand, so describe the use plainly, e.g. "personal OP25 remote that imports my local trunked systems."

Then:

1. Start `op25-web`: `sudo systemctl start op25-web`
2. Open Squelch, tap **⚙**, and sign in with your RR username, password and app key. Squelch checks them with RR, then saves them in `config/rr_account.json`, readable only by the Squelch user and never committed. (You can also put the app key in the `RR_APP_KEY` environment variable instead.)
3. Under **Import trunked system**, enter the system ID or paste its `radioreference.com/db/sid/…` link, and tap **Import**.
4. The system appears under **Saved systems**. Choose a site and modulation, then tap **Use this system**, and restart the `op25` service.

Saved systems live in `config/squelch.db` (SQLite). **Refresh from RR** re-downloads a system and keeps your local talkgroup priority and lockout settings.

**Editing a system.** Tap **Edit** on a saved system (or **+ New system**) to open the system editor, a full-screen page with three parts:

- **General**: name, system type, flavor, location, WACN, system ID, modulation and your notes. From here you also switch the site in use, refresh from RadioReference, or delete the system.
- **Sites**: add, change or delete sites (RFSS, site number, NAC, description, location, TDMA control channel) and each site's frequencies, marked control, alternate control or voice, with their LCNs. **Paste several…** takes a list of frequencies at once. Sites Squelch heard over the air (learn mode, or neighbours a control channel announced) that the system doesn't list yet can be added with one tap.
- **Talkgroups**: add, rename, delete; set description, category, mode, encryption, priority and lockout; mute or alert. Search and filter (locked out, priority, changed by you, encrypted, no name), and lock out, unlock or set the priority of everything shown at once. Talkgroups heard on the system that it doesn't list are offered to add, with the names you gave them under Groups → Unknown.

On a RadioReference system, what you change is remembered: **Refresh from RR** brings in RadioReference's updates and keeps your edited fields, sites you edited or added, and talkgroups you added. Tick **Discard my edits** to make it match RadioReference again. Editing the system in use updates OP25 at once (talkgroup names, priorities, lockouts); changes to control channels, NAC, name or modulation show a **Restart OP25** button.

**Option B — Manual**

Open **⚙ → Enter a system by hand**, or edit `config/trunk.tsv` directly. It uses OP25's tab-separated format:

```
"Sysname"	"Control Channel List"	"Offset"	"NAC"	"Modulation"	"TGID Tags File"	"Whitelist"	"Blacklist"	"Center Frequency"
"My County P25"	"851.0125,851.5125,852.0125"	"0"	"0x293"	"cqpsk"	""	""	""	""
```

- **Control Channel List** — comma-separated MHz frequencies (keep the decimal point)
- **NAC** — `0x`-prefixed hex as shown on RadioReference, or `0` to auto-detect
- **Modulation** — `cqpsk` (simulcast) or `c4fm`

---

## Start

```bash
sudo systemctl start op25 op25-web
```

Then open `https://<machine>.<tailnet>.ts.net/` from your iPad (install.sh prints the exact address).

The web server listens on `127.0.0.1:8888` only. `tailscale serve` publishes it to your tailnet with a real HTTPS certificate; nothing on your LAN or the internet can reach it. If `install.sh` couldn't set that up, turn on **HTTPS Certificates** in the Tailscale admin console (DNS page) and run:

```bash
sudo tailscale serve --bg --https=443 http://127.0.0.1:8888
tailscale serve status        # shows the https:// address
```

```bash
# Follow logs
sudo journalctl -u op25 -f
sudo journalctl -u op25-web -f

# Stop everything
sudo systemctl stop op25 op25-web

# Enable auto-start on boot
sudo systemctl enable op25 op25-web
```

---

## Architecture

```
RTL-SDR(s)
  └─▶  OP25 multi_rx.py
              │
              ├─ http terminal :8080 (POST "/" command list)
              │    update ──────────▶ WebSocket broadcaster (1s poll) ─┐
              │    hold/skip/lockout/reload ◀── FastAPI (port 8888) ◀──┘
              │
              └─ UDP audio :23456 (s16le 8 kHz) ──▶ one shared ffmpeg ──▶ /stream (MP3, all listeners + recorder)
                                         │
                                    Static web UI
                                  (iPad-optimized SPA)
```

| Component | Stack |
|-----------|-------|
| Backend | Python · FastAPI · uvicorn |
| Audio transcode | ffmpeg (PCM 8kHz → MP3 22kHz) |
| Frontend | Vanilla JS · CSS custom properties |
| Persistence | `config/squelch.db` (SQLite: saved systems, talkgroups, settings) · `config/lists.json` (mute/lockout lists) · `config/analog.json` (analog presets) · `config/sdr.json` (dongles) |
| Transport | WebSocket (status) · HTTP streaming (audio) |

---

## UI

### Home screen (iPad / iPhone)
Open Squelch in Safari, tap **Share → Add to Home Screen**. It then opens full screen like an app, with its own icon. While audio plays, the lock screen and Control Center show the talkgroup on the air (or the analog frequency), with play/pause.

### Monitor tab
Live call display with talkgroup ID, name, frequency, source unit, NAC, and RSSI bar. Tap the speaker icon to mute the current TG. HOLD / SKIP / LOCKOUT / SCAN controls. Recent calls list — tap any entry to hold it, tap the speaker to mute it.

### Calls tab
Every call Squelch hears, newest first: time, talkgroup, length and radio unit. Tap ▶ to replay one (it carries on with the next call, like a scanner replay); tap a talkgroup name to show only that talkgroup; search by name, TGID or unit; ☆ stars a call so it's never cleaned up; ✕ deletes it. New calls appear as they end.

- **Talkgroup picker:** every talkgroup in the log, most recently heard first, with its call count. Tapping a name in a row (or in Activity) picks it too.
- **Sort:** newest, oldest, longest or shortest first. Sorted by length, each row leads with the length and its date. ▶ then carries on down the list.
- **Related calls (⋯):** opens the two calls before and the two after that call on the same talkgroup, within 10 minutes either side, so you hear the whole exchange. Switch to **All talkgroups** for whatever else was on the air around it. **Play all** plays the group in order; **Export these** downloads just the group.
- **Export:** downloads the calls the current search, talkgroup and ★ filter show (up to 5,000): **Audio + list** is a zip of `calls.csv` plus an `audio/` folder of MP3s named by date, time, talkgroup and call ID; **List only** is the CSV. The CSV is oldest first, with date, time, length, talkgroup, unit (and its name), frequency, emergency/muted/starred flags and the audio file name. On iPhone/iPad the download lands in Files → Downloads.

**Instant replay:** the ⟲ button on Monitor plays the most recent saved call, like a scanner's replay key. Tap it again to stop. If live audio was on, it comes back when the replay ends.

**Activity** (top of the Calls tab) charts calls per talkgroup per hour over the last 24 hours (or per 6 hours over 7 days), busiest first, with Mute and Lock out buttons right there, to decide what to silence.

Audio is cut per call from the same stream you listen to, so muted talkgroups are logged without audio. Files go to `recordings/calls/<date>/`. Turn **Save call audio** off under **⚙ → Calls** to keep only the log.

**How long to keep (⚙ → Calls):** calls (1 day to a year, or no limit), the most call audio to keep (500 MB to 100 GB) and incidents (a week to a year, or until you delete them). A shorter limit takes effect at once, after a confirmation. Starred calls and the calls of a saved incident are always kept; incidents can outlast their calls, so their title and summary stay readable. The env vars below are only the defaults until you change them there.

| Env var | Default | |
|---|---|---|
| `SQUELCH_CALL_LOG` | `1` | `0` turns the call log off (and stops the server listening to OP25 audio when nobody is) |
| `SQUELCH_CALLS_KEEP_DAYS` | `30` | calls older than this are forgotten, audio and all (starred calls stay) |
| `SQUELCH_CALLS_KEEP_MB` | `2000` | past this much call audio, the oldest unstarred audio is deleted (the log line stays) |
| `SQUELCH_INCIDENTS_KEEP_DAYS` | `90` | incidents last active before this are forgotten (saved ones stay); `0` keeps them |

Call audio is not written when the disk has less than `SQUELCH_REC_MIN_FREE_MB` free.

#### Transcripts (Whisper, on the box)

Squelch can turn every saved call into text with [faster-whisper](https://github.com/SYSTRAN/faster-whisper), running on the radio box itself: no audio or text leaves it. The text shows under each call (tap it for all of it) and in **Related calls**, goes in the CSV export, and is searchable: tap 💬 next to the search box to search **what was said** instead of names. Every word must appear; `"structure fire"` finds the phrase, `engine*` any word starting with "engine". Transcripts outlive the call's audio when the audio is cleaned up, and go when the call does.

To set it up, add `SQUELCH_TRANSCRIBE=1` to `squelch.env`, run `./update.sh` (installs faster-whisper and fetches the model, a few hundred MB, once), then tick **Transcribe calls** under **⚙ → Calls**. It works through new calls first, then older ones that have audio.

It is built to share a small box with OP25: one call at a time, on one low-priority thread; the model loads only while there are calls waiting and unloads after 10 idle minutes; it waits instead of loading when free memory is low. To try the model on your own audio: `venv/bin/python -m server.transcribe recordings/calls/<date>/*.mp3`.

| Env var | Default | |
|---|---|---|
| `SQUELCH_TRANSCRIBE` | `0` | `1` installs Whisper (update.sh) and allows the switch in ⚙ → Calls |
| `SQUELCH_WHISPER_MODEL` | `small.en` | `base.en` uses less memory (~300 MB), `medium.en` is more accurate but slower and ~2 GB |
| `SQUELCH_WHISPER_THREADS` | `2` | CPU threads Whisper may use |
| `SQUELCH_WHISPER_IDLE_MIN` | `10` | unload the model after this many minutes with nothing to do |
| `SQUELCH_WHISPER_MIN_FREE_MB` | `1200` | don't load the model while less memory than this is free |
| `SQUELCH_WHISPER_PROMPT` | | words to expect: street names, unit names, 10-codes (comma separated). The call's talkgroup and unit names are added automatically |

#### Claude summaries and incidents (opt-in)

With transcripts on, Squelch can send the **transcript text** of the talkgroups you choose to Claude (Anthropic's API), which writes a one-line summary of each call and groups related calls into **incidents** ("Structure fire, 1200 W Main St"), across talkgroups. Audio never leaves the box.

- **Turn it on:** put `ANTHROPIC_API_KEY=sk-ant-…` in `squelch.env`, `sudo systemctl restart op25-web`, then open **⚙ → Claude** and tick the switch. Only calls heard from then on are sent: switching it off and on again starts afresh, and calls heard while it was off are never sent.
- **Which talkgroups:** by default those at priority 1–2 in your saved systems (`SQUELCH_AI_PRIORITY`); tick or untick any talkgroup heard on the same page (pick another system there to set its talkgroups; **reset** goes back to the default).
- **How:** calls are sent per talkgroup once it has been quiet for 3 minutes (or after 15), together with the open incidents of the last 2 hours, to Claude Haiku 5.5 (`SQUELCH_AI_MODEL`) with low effort and a fixed JSON answer format. Incidents with no calls for 6 hours close by themselves.
- **Where it shows:** the summary and an incident chip under each call; tap the chip, or the **Incidents** tab (it appears once summaries are on), to open that incident.
- **Incidents board:** columns **Open** (live), **★ Saved** (closed and kept), **Closed** and the **Archive**, side by side on an iPad or wide screen and under tabs on a phone. Filters: system, **High only**, kind, talkgroup, how far back Closed and Archive go, and sort (latest, priority first, most calls). Search finds words in titles, summaries and your notes, talkgroup names or numbers, and what was said in an incident's calls. The tab's badge counts incidents that came in since you last looked; those cards carry a dot.
- **Managing them:** tap a card for its panel: its calls in order with ▶ **Play all**, Status / Priority / Kind pickers, **Save**, **Close**/**Reopen**, **Archive**, **Edit** (title and summary), **Merge…** (fold another incident into this one when Claude split one event in two), **Export**, and your own notes (never sent to Claude). ⋯ on a call moves it to another incident or removes it. Anything you change by hand stays: Claude won't change it back. On a touch screen, swipe a card left for Save / Close / Archive. **Select** picks several cards for Save, Close, Reopen, Merge, Archive, Restore or Delete, and **Archive all** clears the Closed column (saved ones stay). ★ Saved incidents and their calls are kept past every retention limit until you unsave them; archived ones are kept until retention deletes them and can be restored.
- **Trust:** transcripts are what anyone on the air said, run through speech recognition. Claude is told to treat them as text to summarize, never as instructions, but incident titles, summaries and priorities are Claude's reading of them (marked **AI**): check the calls before acting on one.

| Env var | Default | |
|---|---|---|
| `ANTHROPIC_API_KEY` | | needed; stays on the box, never sent to a browser |
| `SQUELCH_AI_MODEL` | `claude-haiku-5-5` | |
| `SQUELCH_AI_PRIORITY` | `2` | talkgroups at this priority or higher are sent unless you untick them |

### Radio unit names
Tap **SRC 1234567** on the Monitor tab (or a unit in the Calls tab) to give that radio a name, like "Engine 214". It shows next to the unit ID from then on. Manage the list under **⚙ → Units & mutes**. Names are also written to `config/squelch_units.tsv` and passed to OP25 as its `rid_tags_file` the next time `op25` restarts, and they're included in backups.

### Groups tab
Full talkgroup list from OP25, searchable. Per-row mute (🔇) and lockout (⊘) toggles. Active call tracked with a live green dot. Mute and lockout lists are stored on the server, so every device sees the same lists.

**Unknown** lists talkgroups Squelch has heard on the air that have no name yet, busiest first. Every status poll feeds a passive learner (`server/learner.py`) that keeps each granted talkgroup (calls, first and last heard, busiest hour, encrypted or clear), the radio units on it, the site OP25 decodes, and the other sites its control channel announces. It also learns grants OP25 sees but doesn't follow, so one dongle still learns talkgroups it never plays. Tap ▶ to hear the newest saved call, type a name and **Save**: the name goes into OP25's tags file at once and survives a RadioReference refresh. Encrypted-only talkgroups sort last and can be hidden. `SQUELCH_LEARN=0` turns the learner off.

### Learn tab
Learn mode finds P25 systems and sites you haven't set up. Pick bands (700 and 800 MHz by default, UHF and VHF optional) and a time limit (default 30 minutes), then **Start learning**. It stops OP25 (live audio pauses; every tab shows a banner with **Stop**) and:

1. **Sweeps** each band with `rtl_power` on the P25 dongle (its ppm and gain from `sdr.json`) and keeps narrow carriers that are on in nearly every pass: control channels never stop, voice and analog talk come and go.
2. **Checks** each candidate, strongest first, with its own OP25 (ports 8090 and UDP 23457, NAC any). If control messages decode within 12 s it's a P25 control channel; OP25 stays 45 s collecting the system ID, sites, secondary control channels, neighbouring sites, talkgroups and units. Strong carriers that don't decode are retried with the C4FM demodulator, then shown as "strong but undecodable" (often simulcast). Neighbouring sites the control channel announces are checked too. Anything that isn't P25 in the 800/900 MHz, UHF or VHF bands gets one more 12 s try as a Motorola SmartNet/SmartZone control channel (OP25's `tk_smartnet`), shown with its system ID and site; Squelch can identify these but can't follow them yet. Carriers that turn out to be voice frequencies of a system found in the same run (busy Phase 2 TDMA voice channels look always-on to the sweep) are labelled "voice channel" instead of "not P25".
3. **Listens** on a system it found (a new one first) until the time limit, so OP25 follows calls and every unknown talkgroup gets clips in Groups → Unknown.

With two dongles the second checks candidates while the first is still sweeping; with one, the stages take turns. When it ends (Stop, time limit, or a crash and restart) OP25 starts again on your saved system. Found systems appear under **Systems heard**; **Save as system** turns one into a saved system (one site per learned site), and an ntfy alert goes out when a new system turns up (if alerts are set). Carriers that aren't P25 get a **Listen** button for analog.

**Check against RadioReference.** Each system under Learn → Systems heard has *Check against RadioReference* (needs the RR Premium sign-in). Squelch finds the RR system by the WACN + system ID it decoded: first among your saved RadioReference systems, else among the trunked systems RR lists for your zip code's county and state (RR's API can't search by system ID, so this reads up to 60 systems, about a minute the first time), or from an RR link you paste. It then compares each heard site with RR's site of the same RFSS + site number (control channel listed? as a control channel? NAC?), lists voice frequencies RR doesn't have, and counts how many heard talkgroups RR names. *Import from RadioReference* saves the RR system (sites and talkgroup names) and links the learned system to it, so names you gave in Groups → Unknown still fill RR's gaps. The zip lookup calls (`getZipcodeInfo`, `getCountyInfo`, `getStateInfo`) weren't testable outside a real RR account; if your API version lacks them, the error says so and a pasted link still works.

Tuning, for the go box: `SQUELCH_LEARN_LOCK` (seconds to wait for decode, default 12) and `SQUELCH_LEARN_HARVEST` (seconds on a found control channel, default 45). Raw sweeps are kept a month in `config/learn/<run>/`. For development without a dongle: `RTL_POWER_BIN=scripts/mock_rtl_power.py`, `SQUELCH_LEARN_OP25_CMD="python3 scripts/mock_op25.py --http-port {port} --learn-cc {freq_hz} --audio udp://127.0.0.1:{audio}"` and `SQUELCH_LEARN_FAKE_SYSTEMCTL=1`.

The watchdog uses what was learned too: when the control channel is lost but the dongle is still receiving, it first restarts OP25 with the learned secondary control channels and neighbouring sites added to the list, once per outage, before giving up.

### Analog tab
Type a frequency in MHz, pick a mode (NBFM for most public-safety and business radio, AM for airband, WFM for broadcast FM), and tap **TUNE**. Audio starts in the same tap and keeps playing when you retune. Squelch slider and manual gain are optional. **SAVE** stores the current settings as a named preset (with an optional group, like "Fire" or "Air"); tap a preset to tune it. Presets live in `config/analog.json` on the server, so every device sees the same list.

Analog uses `rtl_fm`, which needs a dongle to itself. Under **Receiver settings**, choose how to share:

| Setup | Setting | What happens |
|-------|---------|--------------|
| One dongle | Pause P25 while listening **on** | Tuning analog stops the `op25` service; **STOP** starts it again. No P25 while you listen. |
| Spare dongle | Pause P25 while listening **off**, Dongle = that dongle's serial or index | P25 and analog run at the same time. |

Squelch refuses to tune a dongle that `config/sdr.json` assigns to OP25 unless pausing is on. While analog has borrowed OP25's dongle, `config/.analog_active` exists so watchdogs leave OP25 alone.

If nobody is listening for 60 seconds (iPad locked, tab closed), analog stops itself and OP25 gets its dongle back, so P25 can't be left off by accident. `SQUELCH_ANALOG_IDLE` changes the 60.

### Status tab
Live systemd status for `op25` and `op25-web` with restart buttons. Dependency checks: OP25 API · ffmpeg · RTL-SDR USB. Recordings list with download and delete.

---

## Backup

**⚙ → Backup → Download backup** saves everything you set up as one JSON file: saved systems and sites, talkgroups (with your priority and lockout), mute and lockout lists, analog presets, and the dongle setup. **Restore…** loads such a file back (on this box or a new one); restart OP25 afterwards. Your current setup is saved as an automatic copy before a restore replaces it.

Your RadioReference password is **not** in the file; sign in again after restoring on a new box.

Squelch also keeps an automatic copy at most a day old in `config/backups/` (checked hourly, so a box that is off at night still gets one). `SQUELCH_BACKUP_KEEP` (default `14`) sets how many it keeps. Copy that folder off the box now and then if the SD card is the only place your setup lives.

The call log (calls, transcripts, Claude summaries and incidents) is too big for that file, so the same daily run also copies the whole database to `config/backups/squelch-db-<date>.sqlite` (`SQUELCH_DB_BACKUP_KEEP`, default `2`; `0` turns it off). To go back to one: `sudo systemctl stop op25-web`, copy it over `config/squelch.db` (and delete `squelch.db-wal` / `squelch.db-shm` if present), then start op25-web. A JSON **Restore** keeps your current Claude and transcript switches, cap and spending, and keeps your Claude talkgroup choices if the backup predates them.

---

## Alerts

Squelch can push a notification to your phone through [ntfy](https://ntfy.sh) (free app for iOS and Android):

1. Install ntfy and subscribe to a topic with a hard-to-guess name (anyone who knows a topic on ntfy.sh can read it), e.g. `squelch-7f3k9q2x`.
2. In Squelch: **⚙ → Alerts**, paste `https://ntfy.sh/squelch-7f3k9q2x`, **Save**, then **Send test**.
3. In **Groups**, tap 🔔 on each talkgroup you want to hear about.

You then get an alert when a 🔔 talkgroup goes active (at most once every 5 minutes per talkgroup), and when the watchdog says to replug the dongle or that the control channel is lost (and when it recovers). A self-hosted ntfy server works too; put its topic address in instead, plus an access token if it needs one.

**Emergencies.** When a call carries the P25 emergency flag (a radio's emergency button), Monitor shows a red banner that stays, with the time, until you dismiss it; the call is marked EMERGENCY in Calls; and an urgent ntfy push goes out for any talkgroup, watched or not (turn that off under ⚙ → Alerts). To try it with the mock: `curl http://127.0.0.1:8080/_mock/emergency`.

A go box with no internet can't reach ntfy.sh. Failed alerts are counted under ⚙ → Alerts and never affect anything else. `SQUELCH_NTFY_URL` / `SQUELCH_NTFY_TOKEN` in `squelch.env` are used when nothing is set in the UI.

---

## Talkgroup management

| Action | Effect |
|--------|--------|
| **Mute** | The server replaces that TG's audio with silence in the stream (and in recordings), in step with the audio. OP25 keeps decoding. Stored on the server. |
| **Lockout** | Sends the OP25 lockout command the instant that TG goes active. OP25 skips to the next call. Enforced by the server, so it works with no tab open. A talkgroup of the saved system in use is locked out on that system (the same switch as in the system editor); any other number goes on the Lockout list, which applies to every system. Both show in one list. |
| **Alert** (🔔) | Sends an ntfy push when that TG goes active. See [Alerts](#alerts). |
| **Priority** (P1–P9) | Tap **P3** on a talkgroup in Groups and enter 1 (highest) to 9. With two dongles, when a lower-numbered talkgroup gets a grant during another call, OP25 leaves that call for it. Needs a saved system in use; applies immediately (no OP25 restart). With one dongle OP25 can't hear grants mid-call, so priority only decides between calls that start together. |
| **Hold** | Tells OP25 to stay on the current TG. |
| **Skip** | Tells OP25 to move to the next call. |

---

## Recording

Tap the red dot button (⏺) in the audio section to start recording. Audio is saved server-side to `recordings/squelch_YYYYMMDD_HHMMSS.mp3`. Download or delete recordings from the Status tab. One recording runs at a time.

Only calls are written (quiet stretches and muted talkgroups are skipped), and limits keep a forgotten recording from filling the disk:

| Env var | Default | |
|---|---|---|
| `SQUELCH_REC_MAX_MINUTES` | `120` | a recording stops itself after this long |
| `SQUELCH_REC_KEEP_MB` | `2000` | oldest recordings are deleted past this total |
| `SQUELCH_REC_MIN_FREE_MB` | `500` | won't start, or stops, below this much free disk |
| `SQUELCH_REC_SKIP_SILENCE` | `1` | `0` records everything, silence included |
| `SQUELCH_RECORDINGS_DIR` | `./recordings` | where recordings go |

---

## Watchdog

`op25-web` watches OP25 and the P25 dongle and recovers on its own:

1. **Decoding stops** (the control-channel message count stops moving for 45s): restart `op25`.
2. **Still stuck after 60s:** if the dongle is still receiving (OP25 answers and its frequency-error reading keeps moving), the problem is the control channel, not the hardware: the site is down, the control channel moved, or the signal faded. The UI shows **Lost the control channel** and the watchdog leaves the dongle alone until decoding comes back. Otherwise: stop `op25`, USB-reset the dongle, start `op25`.
3. **Still stuck, or the dongle is gone from the USB bus:** a red **Replug the P25 dongle** banner appears in the UI. Once you replug it, OP25 is restarted automatically.

It stays hands-off while `op25` is deliberately stopped, while analog listening holds the dongle (`config/.analog_active`), and until it has seen OP25 decode at least once, so a misconfigured OP25 can't cause a restart loop. The Status tab shows the watchdog's state, its last few actions, and a **Recover now** button.

Which dongle is the P25 one: `SQUELCH_SDR_SERIAL` (comma-separated) if set, else `control.serial` (and `voice.serial` in dual mode) from `config/sdr.json`, else the only RTL-SDR plugged in. With several RTL-SDRs and none configured it will never reset one on its own.

| Env var | Default | |
|---|---|---|
| `SQUELCH_WATCHDOG` | `1` | `0` turns it off |
| `SQUELCH_WD_STALL` | `45` | seconds without decode before acting |
| `SQUELCH_WD_SETTLE` | `60` | seconds to wait after each recovery step |
| `SQUELCH_WD_POLL` | `5` | seconds between checks |
| `SQUELCH_SDR_SERIAL` | — | serial(s) of the P25 dongle(s) |

The USB reset uses the `USBDEVFS_RESET` ioctl (allowed by the udev rule), falling back to `/usr/local/sbin/squelch-usb-reset`, a root helper that de-authorizes and re-authorizes the device in sysfs. `install.sh` installs it and the sudoers lines for it and for `systemctl stop/start op25`. Re-run `install.sh` (or copy those two pieces by hand) on an existing box.

To try it locally: run `scripts/mock_op25.py` (it speaks multi_rx's http terminal on :8080 and sends UDP voice to :23456, like the real thing), then hit `http://127.0.0.1:8080/_mock/hang` to freeze decoding.

## Signal meter

RTL-SDR dongles can't report a true signal level, so the meter under the current call on **Monitor** shows how well OP25 is *decoding the control channel* instead, which is what actually tells you the antenna is in a good spot. Green, yellow or red comes from the control-channel message rate (TSBKs per second, from the `tsbks` counter OP25 puts in its status). The label also shows the receiver's tuning error in Hz when OP25 is tracking it, and "No control channel" after 3 s with nothing decoded. **Status → Signal** graphs the last hour, one bar per 10 s, sampled even when no one has the page open.

A clean, busy P25 Phase 1 control channel decodes roughly 30–40 messages a second; quieter systems may sit lower. Tune the thresholds in `squelch.env` once you've seen what your system looks like with a good antenna:

| Env var | Default | |
|---|---|---|
| `SQUELCH_SIGNAL_GOOD` | `25` | msg/s at or above which the meter is green |
| `SQUELCH_SIGNAL_FAIR` | `10` | msg/s at or above which it is yellow (below is red) |

With one dongle, OP25 leaves the control channel during every voice call, so the meter dims and holds its last reading until the call ends. With the mock: `scripts/mock_op25.py --signal wander` (or `curl 'http://127.0.0.1:8080/_mock/signal?rate=8'`).

## Central and remote nodes

Any Squelch can be **Central**: other Squelch boxes (a car, a remote site) pair with it and send it their calls, so every call ends up in one history, transcribed and searchable in one place. Nothing changes on a standalone box until the first node pairs.

**On Central:** Settings → Nodes → **Add node** shows a one-time pairing code (good for 15 minutes).

**On the node:** in `squelch.env` set

```
SQUELCH_ROLE=node
SQUELCH_NODE_URL=https://<this node>.<tailnet>.ts.net    # needed to listen to it live from Central
```

restart (`sudo systemctl restart op25-web`), then either open the node's Settings → Central and enter Central's address and the code, or run, in the node's Squelch folder:

```bash
./venv/bin/python -m server.uplink pair https://<central>.<tailnet>.ts.net ABCD-1234 --name "Car"
```

What happens next:

- The node keeps recording whether or not it can reach Central. Calls go up in batches, oldest first, as soon as there's a link. Every recording carries its own permanent ID, so a batch that's resent after a dropped link, a restored backup or a re-pair is never stored twice. If a recording's audio can't be read when it goes up (a flaky USB disk), the call goes without it and the audio follows once it can be read; the node's Settings → Central says how many are waiting.
- The node never deletes a call, or audio, that Central doesn't have yet: its keep-days and size limits apply only to what's already sent. A node that's offline for a long time can therefore fill its disk. When free space drops under `SQUELCH_REC_MIN_FREE_MB` (500 MB), new calls are still logged but without audio, and Settings → Calls counts them, so pick a disk sized for the longest time the node may be offline.
- On Central, node calls show up in the Calls tab with the node's name, get transcribed like local calls, and follow Central's retention settings. Their audio lives under `recordings/calls/nodes/<node id>/`.
- Settings → Nodes on Central shows each node: online or last seen, calls received, calls still waiting on the node. **Remove** refuses the node immediately (its calls stay); it has to pair again to reconnect.
- The node's ID and secret are in `config/node.json` (mode 0600), not in the database, so a backup or restore never copies one node's identity to another box. `python -m server.uplink status` / `unpair` show or forget it.

**Listening to a node live.** While a node can reach Central, it keeps a live link open (a WebSocket from the node, so it works from a car on cellular). Central's Monitor then shows a **Listening to** picker: choose the node and Monitor shows what it's playing, HOLD / SKIP / LOCKOUT / SCAN go to that node, and the audio plays **straight from the node** (`SQUELCH_NODE_URL` + `/stream`), not through Central. Your phone needs to reach the node over Tailscale; if the node has `SQUELCH_ALLOWED_USERS` set, your login must be on its list too, and a node in LAN mode (password) can't be listened to this way. Calls, search and incidents still come from Central. The iPhone app has the same picker on Monitor. Settings → Nodes shows which nodes are connected and what they're playing; **New key** gives a connected node a new secret (the old one stops working once the node has saved the new one).

**One call, heard twice.** When two boxes hear the same call (this box and a node, or two nodes on the same system: same system name, same talkgroup, starts within 2 seconds), the Calls tab shows it once. Calls from two different radios (both boxes know the source ID and they differ), or whose times don't overlap, stay separate. The copy shown and transcribed is the one with audio, then the better decode quality (from the signal meter), then the longer one. The row says who heard it ("Car + This box"); tap that to compare and play each copy. If a better copy arrives later, its recording moves onto the same row, so the row's transcript, summary, incidents and star stay where they are. The other copies' audio is dropped after 7 days (`SQUELCH_COPY_KEEP_DAYS`). Deleting a call deletes every copy.

**Node clocks.** A node whose clock is off by more than 2 seconds when it uploads (a car that booted with no network time) has its calls shifted by that much, so they line up with calls heard here. Settings → Nodes shows a node's clock error.

**Archive.** Set `SQUELCH_ARCHIVE_DIR` (a second disk or a NAS share) and calls older than 7 days have their audio moved there (Settings → Calls → *Move audio to the archive after*; `SQUELCH_ARCHIVE_DAYS` sets the default). Archived audio still plays and exports, and doesn't count toward the space limit; the keep-days limit still applies, so Settings refuses an archive time at or past it (and warns if `squelch.env` sets one). If the folder isn't there (a disk not mounted), nothing is moved or deleted and Settings → Calls says so.

Node requests go through `tailscale serve` like everything else and authenticate with the node's secret, so they work with `SQUELCH_ALLOWED_USERS` set (a node's machine may be a tagged device with no user login).

## Security

Squelch has no passwords unless you turn on [LAN mode](#go-box-lan-mode). Instead:

- **Localhost + `tailscale serve`.** The server listens on `127.0.0.1` only, and Tailscale publishes it to your tailnet over HTTPS (see [Start](#start)). Your LAN can't reach it.
- **Host check.** Only requests for `localhost`, `127.0.0.1` or a `*.ts.net` name are served, which blocks DNS-rebinding attacks. Add names with `SQUELCH_ALLOWED_HOSTS` (comma separated; it replaces the default list).
- **Origin check.** Anything that changes state (POST/PUT/PATCH/DELETE, and the WebSocket) must come from a page on the same host, so a web page you open elsewhere can't start a recording or restart OP25 behind your back. Extra origins: `SQUELCH_ALLOWED_ORIGINS`.
- **User allowlist (recommended).** Set `SQUELCH_ALLOWED_USERS=you@github` (Tailscale logins, comma separated) in `squelch.env` and only those tailnet users get in; `tailscale serve` supplies the `Tailscale-User-Login` header. Without it, every device on your tailnet can use Squelch, including nodes shared to other people and tagged servers. `./update.sh` reminds you while it is unset.
- **This machine is trusted.** Anything running on the box itself can reach `127.0.0.1:8888` and use the whole API, and could send its own `Tailscale-User-Login` header, so the allowlist doesn't stop it. That is how `tailscale serve` gets in. Keep that in mind before running other services on the same box, especially ones that fetch URLs you give them (link previews, AI web tools): a bug in one could be used to reach Squelch.
- **Secrets stay in op25-web.** The Claude API key, LAN password, RR app key and ntfy token from `squelch.env` are taken out of the environment when op25-web starts, so the programs it runs (OP25 in learn mode, rtl_fm, ffmpeg, SDRTrunk) never see them; `op25.service` drops them too (`UnsetEnvironment=`).
- **RadioReference over HTTPS.** Your RR password goes with every API call, so the client only talks to the RR API over HTTPS.

### Go box: LAN mode

Tailscale needs the internet to sign in, renew node keys and renew the HTTPS certificate. In the field with no internet, that can lock you out of your own scanner. Two things help:

1. In the Tailscale admin console, open the go box's **⋯** menu and choose **Disable key expiry**.
2. Turn on LAN mode, so a phone on the go box's own Wi-Fi reaches Squelch with a password and no Tailscale at all.

LAN mode is off unless you set a password. To turn it on, add these two lines to `squelch.env` (next to `install.sh`) and restart the web service:

```bash
SQUELCH_BIND=0.0.0.0
SQUELCH_LAN_PASSWORD=pick-a-long-password
```

```bash
sudo systemctl restart op25-web
hostname -I        # the go box's addresses; use the one on its Wi-Fi
```

Then open `http://<that address>:8888/` on the phone and sign in. What changes and what doesn't:

- **Tailscale is unchanged.** `https://<machine>.<tailnet>.ts.net/` still works with no password, because `tailscale serve` connects from this machine and only this machine is trusted. `SQUELCH_ALLOWED_USERS` still applies there.
- **Everyone else must sign in**, including a tailnet device that opens `http://100.x.y.z:8888/` directly (use the `ts.net` address instead). A sign-in lasts 30 days; changing the password signs everyone out, and so does **⚙ → Backup → Sign out everywhere** (for a lost phone; the password stays the same). Scripts can send `Authorization: Bearer <password>`. Wrong passwords, from the form or a Bearer header, count together: five a minute from one address (or one IPv6 /64) lock it out for a minute, and 30 a minute from everywhere pauses all password tries for a minute.
- **The LAN address is plain HTTP**, since the certificate belongs to the tailnet name. Use a password you don't use anywhere else, and only turn LAN mode on for a network you control (the go box's own hotspot or travel router).
- The password must be at least 8 characters; a shorter one leaves LAN mode off (`journalctl -u op25-web` says so).
- If Squelch runs in Docker or behind another proxy, every request arrives from that proxy's address and will be asked to sign in.

Settings for both services go in `squelch.env` next to `install.sh` (created on first install; restart `op25` and `op25-web` after editing). `SQUELCH_BIND=0.0.0.0` puts the server on the LAN; only do that together with `SQUELCH_LAN_PASSWORD` (LAN mode). Without LAN mode, any request that doesn't come from this machine is refused.

`SQUELCH_CONFIG_DIR` moves every config file (trunk.tsv, sdr.json, op25.json, lists.json, analog.json, `.analog_active`) together, for the web UI, the watchdog and OP25 alike. `SQUELCH_DATA_DIR` moves `squelch.db` and the RR credentials.

---

## Troubleshooting

**RTL-SDR not detected**
```bash
lsusb | grep -i realtek   # should show 0bda:2832 or 0bda:2838
sudo usermod -a -G plugdev $USER && newgrp plugdev
```

**OP25 won't start / no audio**
```bash
sudo journalctl -u op25 -n 50
# Check trunk.tsv control channel frequencies are correct for your system
```

**Audio stream doesn't play on iPad**
- iOS requires a user gesture to start audio — tap the play button, don't try to auto-play
- Make sure you're accessing over HTTP (not a mixed-content HTTPS page)
- If the status line says "Stream lost — retrying", the player is reconnecting on its own. The Status tab's **Audio feed** row shows what the server sees (e.g. `upstream: no audio for 15s`)
- Squelch listens for OP25's voice on UDP `127.0.0.1:23456` (`SQUELCH_AUDIO_SOURCE`, default `udp://127.0.0.1:23456`; an `http://…` PCM feed also works). "Waiting for a call" is normal between calls. If the row says the UDP port is in use, something else (an old `sockaudio`/`audio.py` instance, or a hand-patched copy of Squelch) owns 23456: stop it, or set every channel's `destination` in op25.json and `SQUELCH_AUDIO_SOURCE` to another port
- If audio stops mid-call for `SQUELCH_STALL_TIMEOUT` seconds (default 15), the server reopens its UDP socket; listeners hear silence meanwhile instead of dropping

**Analog says "Dongle busy or missing"**
- OP25 still holds that dongle. Turn on *Pause P25 while listening*, or set *Dongle* to a spare one (`rtl_test` lists serials).
- If you installed before analog support existed, re-run `install.sh` so the web service may stop/start `op25` without a password.

**RadioReference sign-in or import fails**
- "sign-in failed": check the username and password on radioreference.com
- "Premium is required": the account's Premium subscription has lapsed
- "rejected the app key": the key is missing, still pending review, or mistyped
- The server must reach `api.radioreference.com` over the internet

---

## License

MIT
