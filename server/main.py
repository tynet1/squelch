import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

import httpx

from . import secrets_env
secrets_env.scrub()          # before anything starts a child process

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .recorder import Recorder, RecordingError
from .receivers import router as receivers_router, regenerate_op25_config
from . import rr_match
from .rr import CredentialStore, RRClient, RRError, parse_system_id
from .store import ACTIVE_SITE, ACTIVE_SYSTEM, Store
from .audio import DEFAULT_SOURCE as DEFAULT_AUDIO_SOURCE, AudioHub
from . import op25_client, op25_config
from .lists import KINDS, TalkgroupLists
from .watchdog import Actions, Watchdog, find_rtl_dongles
from . import analog
from . import backup
from .calls import CallLog, EXPORT_MAX, export_csv, export_rows, export_zip
from .transcribe import Transcriber
from .summarize import Summarizer
from . import alerts
from .security import RequestGuard
from .signal_quality import SignalMeter
from .learner import Learner
from . import learn_mode, learn_engine, tracker
from . import sdrtrunk
from . import radios as radios_mod
from . import sdrtrunk_live
from . import nodes
from .uplink import Identity, Uplink

from .paths import CONFIG_DIR, DATA_DIR, LISTS_FILE, RECORDINGS_DIR, UNITS_TSV, WEB_DIR

OP25_URL       = os.getenv("OP25_URL", f"http://127.0.0.1:{op25_config.HTTP_PORT}")

store      = Store(DATA_DIR / "squelch.db")
# A restore cut short by a crash: finish it or undo it before anything reads
# lists.json, sdr.json or analog.json.
backup.recover_restore(store)
rr_creds   = CredentialStore(DATA_DIR / "rr_account.json")
rr_client  = RRClient()

# Seconds of no upstream audio before the feed is considered stalled and reconnected.
STALL_TIMEOUT  = float(os.getenv("SQUELCH_STALL_TIMEOUT", "15"))
# Minimum seconds between repeated auto-lockout commands for the same talkgroup.
LOCKOUT_REPEAT = 3.0

# Open WebSockets, each with its own outbox. A sender task per client drains
# it, so one slow or stalled client (a sleeping iPad, a backed-up proxy) can
# never hold up the status poll that drives lockouts, mute and alerts.
WS_OUTBOX = 120          # about two minutes of status frames
ws_clients: dict[WebSocket, asyncio.Queue] = {}

# Where OP25's decoded voice comes from. op25.json points every channel's
# "destination" at udp://127.0.0.1:23456 (SQUELCH_OP25_AUDIO_PORT); an http(s):// URL is also accepted.
AUDIO_SOURCE   = os.getenv("SQUELCH_AUDIO_SOURCE", DEFAULT_AUDIO_SOURCE)

log = logging.getLogger("squelch.main")
tg_lists  = TalkgroupLists(LISTS_FILE)

# Most recent status seen by the poller, and auto-lockout bookkeeping
_last_tgid: Optional[int] = None
_last_status: Optional[dict] = None
_last_status_at: float = 0.0          # monotonic time the last status request was sent
_last_update: Optional[list] = None   # raw multi_rx update behind _last_status (for the learner)
_last_lockout: tuple[Optional[int], float] = (None, 0.0)
_poll_now: Optional[asyncio.Event] = None   # set to make the poller refresh now (made in lifespan)


def _poll_soon() -> None:
    if _poll_now is not None:
        _poll_now.set()


def _mute_gate(call_start: float) -> Optional[bool]:
    """Is the call that started at call_start (monotonic) on the mute list?
    None while we have no status taken after the call started."""
    if not tg_lists.count("mute"):
        return False
    if _last_status_at < call_start or not _last_tgid:
        return None
    return tg_lists.has("mute", _last_tgid)


def _clip_changed(info: Optional[dict]) -> None:
    """A DMR call from SDRTrunk started (info) or stopped (None) playing in Monitor."""
    try:
        asyncio.get_running_loop().create_task(
            _broadcast(json.dumps({"type": "clip", "playing": info is not None, **(info or {})})))
    except RuntimeError:
        pass


audio_hub = AudioHub(AUDIO_SOURCE, stall_timeout=STALL_TIMEOUT,
                     mute_gate=_mute_gate, on_call_start=_poll_soon, on_clip=_clip_changed)

# Single active recording, fed from the shared audio hub (limits in recorder.py)
recorder = Recorder(RECORDINGS_DIR, audio_hub)


def _call_info(since: float) -> Optional[dict]:
    """The current call's details, from a status taken after `since` (monotonic)."""
    s = _last_status
    if _last_status_at < since or not isinstance(s, dict):
        return None
    tgid = _status_tgid(s)
    if not tgid:
        return None
    return {"tgid": tgid, "tag": s.get("tgid_tag") or "", "system": s.get("rx_sys") or "",
            "src": s.get("src_addr") or None, "freq": s.get("du_freq") or None,
            "emergency": bool(s.get("emergency")), "quality": _call_quality()}


def _call_quality() -> Optional[float]:
    """Decode quality (0-100) right now, for picking the better copy of a
    call heard by two boxes. None with no reading."""
    r = signal_meter.current
    if r.get("level") == "none" or r.get("offline"):
        return None
    return r.get("pct")


async def _call_logged(row: dict) -> None:
    uplink.wake()
    await _announce_call(row)


async def _node_call_stored(row: dict) -> None:
    """A call uploaded by a remote node (nodes.py): transcribe it and show it
    in the Calls tab like one heard here."""
    await _announce_call(row)


async def _announce_call(row: dict) -> None:
    """A new call is in the log: transcribe it, and tell the Calls tab. If
    another box already had it, the new recording is filed under that call
    (dup_of) and the tab refreshes that row instead of adding one."""
    fresh = await asyncio.to_thread(store.get_call, row["id"])
    if fresh is None:
        return
    msg = {**row, "dup_of": fresh.get("dup_of")}
    if not fresh.get("dup_of"):
        transcriber.on_call(row)
    await _broadcast(json.dumps({"type": "call", **msg}))


# Call log: every call, with its audio, cut from the shared stream (calls.py)
call_log = CallLog(store, audio_hub, RECORDINGS_DIR / "calls", _call_info, _call_logged,
                   protect_unsent=lambda: uplink.protect_unsent())
# Node role (SQUELCH_ROLE=node): send calls to Central (uplink.py)
uplink = Uplink(store, call_log.path_of, Identity(CONFIG_DIR / "node.json"))
# Transcripts of saved calls, made on this box by Whisper (transcribe.py)
async def _transcribed(call_id: int, status: str, text: str) -> None:
    await _broadcast(json.dumps({"type": "transcript", "id": call_id, "status": status, "text": text}))

transcriber = Transcriber(store, call_log.path_of, on_done=_transcribed)


async def _dmr_call_logged(row: dict) -> None:
    """A DMR call uploaded by SDRTrunk (sdrtrunk.py): live Calls tab + alerts.
    Its mute/lockout/alert settings are the DMR system's own (sdrtrunk.json)."""
    alert = row.pop("alert", False)
    await _call_logged(row)
    tgid = row.get("tgid")
    if tgid and alert and notifier.url:
        alerts.fire(notifier.talkgroup(tgid, row.get("tag") or "", row.get("system") or ""))


def _dmr_hold_changed(hold: Optional[dict]) -> None:
    try:
        asyncio.get_running_loop().create_task(
            _broadcast(json.dumps({"type": "dmr_hold", "hold": hold})))
    except RuntimeError:
        pass


# DMR systems followed by SDRTrunk on its own dongle (sdrtrunk.py)
sdrtrunk.ingest = sdrtrunk.Ingest(
    store, call_log, audio_hub,
    on_call=_dmr_call_logged,
    p25_hold=lambda: bool(isinstance(_last_status, dict) and _last_status.get("hold_tgid")),
    on_hold=_dmr_hold_changed)

def _dmr_tag(system: str, tgid: int) -> tuple[str, bool]:
    """(name, hidden) for a DMR talkgroup on the live list (sdrtrunk_live)."""
    try:
        _, sys_ = sdrtrunk.find_system(sdrtrunk.cached(), system)
    except KeyError:
        return "", False
    tg = sdrtrunk.talkgroup(sys_, tgid) or {}
    return tg.get("tag") or "", bool(tg.get("lockout") or tg.get("mute"))


async def _dmr_live_changed(calls: list) -> None:
    await _broadcast(json.dumps({"type": "dmr_live", "calls": calls}))


# DMR calls while still on the air, from SDRTrunk's call event logs.
sdrtrunk.live = sdrtrunk_live.LiveCalls(
    sdrtrunk.EVENT_LOG_DIR, systems=lambda: [x["name"] for x in sdrtrunk.cached()["systems"]],
    on_change=_dmr_live_changed, tag=_dmr_tag)


async def _fetch_op25_status():
    """Raw multi_rx update reply for the watchdog (it reads last_tsbk)."""
    async with httpx.AsyncClient() as client:
        return await op25_client.fetch_update(client, OP25_URL)


# Decode-quality meter (signal_quality.py), fed by every status fetch.
signal_meter = SignalMeter()
SIGNAL_SAMPLE_EVERY = 5.0   # keep the history going with nobody watching


# Talkgroups, units and sites learned from every status poll (learner.py).
learner = Learner(store)


def _active_system_id() -> Optional[int]:
    """The saved system chosen in Settings: what OP25's files are written
    for. It may not be running yet (see _running_system_id)."""
    sys_id = store.get_setting(ACTIVE_SYSTEM)
    return int(sys_id) if sys_id and sys_id.isdigit() else None


# The saved system the running decoder is actually on. Choosing a system
# rewrites OP25's files, but OP25 only loads them when it (re)starts: until it
# reports the new system, the old one's lockouts and talkgroups still apply,
# and nothing tells OP25 to "reload" the new files into the old system.
RUNNING_SYSTEM = "running_system_id"
# Proof that OP25 started again since the change, which is what makes it load
# the new files: its systemd run id (InvocationID) differs from the one saved
# when the system was chosen, or Squelch itself restarted it successfully.
# A status that didn't come back proves nothing (a slow poll, a busy box), so
# it never counts: two systems can share a name, and the old one could still
# be running with the old rules.
SWITCH_BASELINE = "running_system_baseline"   # InvocationID when the system was chosen
_op25_restarted = False     # Squelch restarted OP25 since the change
GENERATION_EVERY = 5.0      # seconds between systemd lookups while a switch is pending
_generation_checked = (0.0, None)


def _running_system_id() -> Optional[int]:
    sys_id = store.get_setting(RUNNING_SYSTEM)
    if sys_id is None:
        return _active_system_id()
    return int(sys_id) if sys_id.isdigit() else None


def _system_pending() -> bool:
    """A different system was chosen and OP25 hasn't confirmed it yet."""
    return _active_system_id() != _running_system_id()


def _op25_generation(force: bool = False) -> Optional[str]:
    global _generation_checked
    from .watchdog import service_generation
    at, gen = _generation_checked
    if force or time.monotonic() - at >= GENERATION_EVERY:
        gen = service_generation()
        _generation_checked = (time.monotonic(), gen)
    return gen


def _op25_started_since_change() -> bool:
    if _op25_restarted:
        return True
    base = store.get_setting(SWITCH_BASELINE) or ""
    gen = _op25_generation()
    return bool(gen and base and gen != base)


def _confirm_running(status: Optional[dict]) -> bool:
    """Called with every OP25 status. Marks the chosen system as running once
    OP25 has provably started again since the change and now reports that
    system's name. True when the running system changed."""
    global _op25_restarted
    if not _system_pending():
        _op25_restarted = False
        return False
    if not isinstance(status, dict):
        return False                # unreachable for a moment: not proof of anything
    active = _active_system_id()
    system = store.get_system(active) if active is not None else None
    want = (_sanitize_tsv(system["name"]) or "Squelch") if system else None
    if not want or (status.get("rx_sys") or "") != want or not _op25_started_since_change():
        return False
    _set_running(active)
    return True


def _chose_system(system_id: int) -> None:
    """A system was chosen (its files are written). With no saved system
    running before, there are no old rules to keep: it counts at once.
    Otherwise OP25 has to start again from here on: an earlier restart
    loaded the files of whatever was chosen then."""
    global _op25_restarted
    store.set_setting(ACTIVE_SYSTEM, str(system_id))
    _op25_restarted = False
    store.set_setting(SWITCH_BASELINE, _op25_generation(force=True) or "")
    if _running_system_id() is None:
        _set_running(system_id)


def _set_running(system_id: Optional[int]) -> None:
    global _op25_restarted
    store.set_setting(RUNNING_SYSTEM, "" if system_id is None else str(system_id))
    _op25_restarted = False
    _refresh_locked()


# ── Lockouts: one list, two homes ────────────────────────────────────────────
# A talkgroup of the saved system in use is locked out with its own lockout
# flag (shown and edited in the system editor). Anything else goes in
# lists.json's Lockout list, which applies whatever system is running.
# Everything that asks "is this locked out?" goes through these.

def _active_locked() -> dict[int, str]:
    """Locked talkgroups of the system OP25 is running (not a pending one)."""
    sys_id = _running_system_id()
    return store.locked_talkgroups(sys_id) if sys_id is not None else {}


# The in-use system's locked talkgroups, kept in memory for the 1 s status
# poll and auto-lockout: the poll refreshes it off the event loop each round,
# so a long query on another thread (which holds the store lock) never stalls
# audio, mute or alerts. Endpoints that change lockouts refresh it at once.
_system_locked: frozenset[int] = frozenset()


def _refresh_locked() -> None:
    global _system_locked
    _system_locked = frozenset(_active_locked())


def _is_locked(tgid: int) -> bool:
    return tg_lists.has("lockout", tgid) or int(tgid) in _system_locked


def _lockout_count() -> int:
    return tg_lists.count("lockout") + len(_system_locked)


def _lists_snapshot() -> dict:
    """lists.json plus the in-use system's locked talkgroups. Each lockout
    entry says where it lives: scope "all" (Lockout list, every system) or
    "system" (the saved system's own flag)."""
    snap = tg_lists.snapshot()
    lock = {e["tgid"]: {**e, "scope": "all"} for e in snap["lockout"]}
    for tgid, tag in _active_locked().items():
        lock.setdefault(tgid, {"tgid": tgid, "tag": tag, "scope": "system"})
    snap["lockout"] = [lock[t] for t in sorted(lock)]
    return snap


# Radio unit names (units table), kept in memory for the 1 s status poll.
_unit_tags: dict[int, str] = store.unit_tags()


async def _get_status(client: httpx.AsyncClient, timeout: float = 3.0) -> Optional[dict]:
    """OP25 status in the Monitor tab's shape, or None if OP25 is unreachable."""
    global _last_update
    update = await op25_client.fetch_update(client, OP25_URL, timeout)
    _last_update = update
    signal_meter.update(update)
    status = op25_client.normalize_update(update)
    if status is not None:
        status["signal"] = signal_meter.current
    if status and status.get("src_addr") and not status.get("src_tag"):
        # OP25 only reads its unit names at start; ours apply at once.
        status["src_tag"] = _unit_tags.get(int(status["src_addr"]), "")
    return status


def _status_payload(status: Optional[dict]) -> str:
    return json.dumps(status if status is not None else {"error": "op25_unavailable"})


async def _broadcast(payload: str):
    """Queue a message for every client; never waits on a client's socket.
    A client whose outbox is full has stopped reading: drop it (its page
    reconnects and gets the full state again)."""
    for ws, outbox in list(ws_clients.items()):
        try:
            outbox.put_nowait(payload)
        except asyncio.QueueFull:
            _drop_ws(ws)


def _drop_ws(ws: WebSocket) -> None:
    if ws_clients.pop(ws, None) is not None:
        # Closing makes the client's receive loop end, which stops its sender.
        asyncio.get_running_loop().create_task(_close_ws(ws))


async def _close_ws(ws: WebSocket) -> None:
    try:
        await asyncio.wait_for(ws.close(code=1013), 5)
    except Exception:
        pass


async def _ws_sender(ws: WebSocket, outbox: asyncio.Queue) -> None:
    while True:
        await ws.send_text(await outbox.get())


notifier = alerts.Notifier(store)


async def _summarized(ids: list[int]) -> None:
    found = await asyncio.to_thread(store.summaries_for, ids)
    await _broadcast(json.dumps({"type": "summaries", "calls": {str(k): v for k, v in found.items()}}))


# Claude summaries + incidents from transcripts, opt-in (summarize.py)
summarizer = Summarizer(store, notify=notifier.send, on_change=_summarized)


async def _watchdog_changed(snapshot: dict):
    await _broadcast(json.dumps(snapshot))
    alerts.fire(notifier.watchdog(snapshot))


async def _try_fallback_ccs() -> Optional[str]:
    """Watchdog, control channel lost: give OP25 the active site's control
    channels followed by the ones learned over the air (secondary CCs, then
    other sites of the system) and restart it, so it hunts through them.
    trunk.tsv keeps the longer list until the system is activated again."""
    system_id = _active_system_id()
    system = store.get_system(system_id) if system_id is not None else None
    if not system or not system["sites"]:
        return None
    site_id = store.get_setting(ACTIVE_SITE)
    site = next((x for x in system["sites"] if str(x["id"]) == site_id), None) or system["sites"][0]
    own = Store.control_channels(site)
    extra = store.fallback_control_channels(system_id, exclude=own)
    if not extra:
        return None
    # Another site usually has another NAC: let OP25 take whichever it finds.
    other_site = any(e["source"] != "decoded" for e in extra) or len(
        {(e["rfss"], e["site"]) for e in extra}) > 1
    write_op25_config(system, site, extra_ccs=tuple(e["mhz"] for e in extra),
                      nac="0" if other_site else None)
    from .watchdog import systemctl
    ok, out = await systemctl("restart")
    if not ok:
        log.warning("fallback control channels: op25 restart failed: %s", out)
    return ", ".join(_mhz(e["mhz"]) + (f" site {e['rfss']}-{e['site']}" if e["source"] != "decoded" else "")
                     for e in extra[:4]) + (f" +{len(extra) - 4} more" if len(extra) > 4 else "")


async def _learn_changed(snapshot: dict):
    await _broadcast(json.dumps(snapshot))


# Learn mode (learn_mode.py): takes the dongles off OP25 to find systems.
async def _learn_found_system(run, lsys_id: int, new: bool) -> None:
    """Push an alert when learn mode finds a system that isn't saved or seen before."""
    if not new or not notifier.url:
        return
    lsys = store.get_learned_system(lsys_id) or {}
    sites = store.list_learned_sites(lsys_id)
    cc = ", ".join(f"{s['cc_mhz']:.5f}".rstrip("0") for s in sites if s["source"] == "decoded" and s["cc_mhz"])
    alerts.fire(notifier.send(
        f"Learn mode found a new P25 system: WACN {lsys.get('wacn', 0):X}, system {lsys.get('sysid', 0):X}, "
        f"NAC {lsys.get('nac', 0):X}" + (f", control channel {cc}" if cc else "") + ". Save it from the Learn tab.",
        title="Squelch: new system found", tags="satellite_antenna"))


_learn_engine = learn_engine.Engine(store)
_tracker = tracker.Tracker(store, workdir=lambda run: _learn_engine.sweep_dir / run.id,
                           on_system=_learn_found_system)
_learn_engine.check = _tracker
# Clips while learn mode listens: the learn OP25 sends audio to its own port,
# cut into calls (tagged from the tracker's status) like the normal call log.
_learn_hub = AudioHub(f"udp://127.0.0.1:{tracker.AUDIO_PORT}", stall_timeout=STALL_TIMEOUT)
_learn_calls = CallLog(store, _learn_hub, RECORDINGS_DIR / "calls", _tracker.call_info)


async def _learn_with_clips(run) -> None:
    clips = asyncio.create_task(_learn_calls.run())
    try:
        await _learn_engine(run)
    finally:
        clips.cancel()
        try:
            await clips
        except (asyncio.CancelledError, Exception):
            pass
        await _learn_hub.shutdown()


learn = learn_mode.LearnMode(store, engine=_learn_with_clips, on_change=_learn_changed,
                             analog_busy=lambda: analog.tuner.running, preflight=tracker.port_problem)


async def _free_dongles() -> None:
    """Before releasing the radios: end learn mode and analog listening."""
    await learn.stop("radios released")
    await analog.tuner.stop()


async def _radios_changed(snapshot: dict) -> None:
    await _broadcast(json.dumps(snapshot))
    await watchdog.tick()


# One switch for the whole box: release both radios (radios.py).
radios = radios_mod.Radios(before_release=_free_dongles, on_change=_radios_changed)


watchdog = Watchdog(Actions(fetch_status=_fetch_op25_status, try_fallback=_try_fallback_ccs),
                    on_change=_watchdog_changed)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _poll_now
    _poll_now = asyncio.Event()
    if store.get_setting(RUNNING_SYSTEM) is None:
        # First start with this tracking: OP25 is on whatever it was given.
        _set_running(_active_system_id())
    await asyncio.to_thread(_refresh_locked)
    await analog.recover_after_crash()
    await learn.recover_after_crash()
    tasks = [
        asyncio.create_task(_poll_status()),
        asyncio.create_task(watchdog.run()),
        asyncio.create_task(backup.daily_loop(store)),
        asyncio.create_task(call_log.run()),
        asyncio.create_task(sdrtrunk.live.run()),
        asyncio.create_task(transcriber.run()),
        asyncio.create_task(summarizer.run()),
        asyncio.create_task(uplink.run()),
        asyncio.create_task(uplink.control()),
    ]
    yield
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    try:
        await recorder.stop("server shutting down")
    except RecordingError as e:
        log.warning("recording: %s", e)
    await learn.stop("server shutting down")    # give the dongles back to OP25
    await audio_hub.shutdown()
    await analog.tuner.stop()   # give a borrowed dongle back to OP25


app = FastAPI(title="Squelch", lifespan=lifespan)
# Host/Origin checks (and optional Tailscale identity); see server/security.py.
app.add_middleware(RequestGuard)
app.include_router(receivers_router)
app.include_router(analog.router)
app.include_router(sdrtrunk.router)
# Squelch Central: nodes pair here and upload their calls (nodes.py)
async def _node_live(msg: dict) -> None:
    """A node's control channel opened, closed or reported what's playing:
    Monitor follows it when you listen to that node."""
    await _broadcast(json.dumps(msg, default=str))

node_router = nodes.make_router(store, RECORDINGS_DIR / "calls", on_call=_node_call_stored, on_live=_node_live)
app.include_router(node_router)


# Node role: what this box tells Central over the control channel, and the
# Monitor controls Central passes on when someone listens to this node.
def _node_state() -> dict:
    snap = watchdog.snapshot()
    return {"status": _last_status,
            "watchdog": {k: snap.get(k) for k in ("state", "message", "seconds_since_decode")}}


async def _node_command(cmd: str, tgid: int) -> None:
    actions = {
        "hold": lambda: _command("hold", tgid),
        "skip": lambda: _command("skip"),
        "lockout": lockout_call,
        "scan": resume_scan,
        "restart": lambda: restart_service("op25"),
    }
    if cmd not in actions:
        raise RuntimeError(f"unknown command {cmd!r}")
    try:
        await actions[cmd]()
    except HTTPException as e:
        raise RuntimeError(e.detail) from None

uplink.state_fn = _node_state
uplink.command_fn = _node_command


def _status_tgid(status: dict) -> Optional[int]:
    tgid = status.get("tgid") or status.get("curr_tgid")
    try:
        tgid = int(tgid)
    except (TypeError, ValueError):
        return None
    return tgid or None


def _voice_msgqid() -> int:
    """Receiver (multi_rx msgq id) that hold/skip/lockout act on."""
    if _last_status and isinstance(_last_status.get("voice_msgqid"), int):
        return _last_status["voice_msgqid"]
    try:
        # op25.json lists Control first in dual mode, so Voice is receiver 1.
        return 1 if op25_config.load_sdr()["mode"] == "dual" else 0
    except Exception:
        return 0


class SystemChangePending(RuntimeError):
    pass


async def _op25_command(client: httpx.AsyncClient, command: str, arg1: int = 0) -> None:
    if command == "reload" and _system_pending():
        # The files on disk are the new system's: loading them into the
        # running one would mix the two. OP25 reads them when it restarts.
        raise SystemChangePending("OP25 restart needed to switch systems")
    await op25_client.post_commands(
        client, OP25_URL, [{"command": command, "arg1": arg1, "arg2": _voice_msgqid()}], timeout=5.0)


async def _maybe_auto_lockout(client: httpx.AsyncClient, tgid: Optional[int]) -> None:
    """Tell OP25 to lock out the current call if its talkgroup is on our list."""
    global _last_lockout
    if not tgid or not _is_locked(tgid):
        return
    last_tgid, last_time = _last_lockout
    now = time.monotonic()
    if last_tgid == tgid and now - last_time < LOCKOUT_REPEAT:
        return
    _last_lockout = (tgid, now)
    try:
        await _op25_command(client, "lockout", tgid)
    except Exception:
        pass


async def _poll_status():
    """
    Poll OP25 status every second. Pushes it to connected WebSocket clients and
    enforces the server-side lockout list, so auto-lockout works with no tab open.
    With nothing else needing it, still samples every few seconds so the
    decode-quality history on the Status tab has no holes.
    """
    global _last_tgid, _last_status, _last_status_at
    last_poll = 0.0
    async with httpx.AsyncClient() as client:
        while True:
            muting = False
            try:
                muting = audio_hub.listeners and tg_lists.count("mute")
                _poll_now.clear()
                await asyncio.to_thread(_refresh_locked)
                if (ws_clients or _lockout_count() or muting or call_log.enabled or learner.enabled
                        or (tg_lists.count("alert") and notifier.url)
                        or time.monotonic() - last_poll >= SIGNAL_SAMPLE_EVERY):
                    sent_at = last_poll = time.monotonic()
                    status = await _get_status(client, timeout=2.0)
                    _last_status = status
                    if uplink.enabled:
                        uplink.status_changed(status)
                    if await asyncio.to_thread(_confirm_running, status):
                        await _broadcast(_lists_message())

                    if isinstance(status, dict):
                        prev_tgid, _last_tgid = _last_tgid, _status_tgid(status)
                        if _last_tgid and _last_tgid != prev_tgid and tg_lists.has("alert", _last_tgid):
                            alerts.fire(notifier.talkgroup(
                                _last_tgid, status.get("tgid_tag") or "", status.get("rx_sys") or ""))
                        if _last_tgid and status.get("emergency"):
                            # Any emergency, watched or not (the notifier keeps
                            # a per-talkgroup cooldown, so every poll is fine).
                            alerts.fire(notifier.emergency(
                                _last_tgid, status.get("tgid_tag") or "", status.get("rx_sys") or "",
                                status.get("src_addr") or None, status.get("src_tag") or ""))
                        _last_status_at = sent_at
                        await _maybe_auto_lockout(client, _last_tgid)
                        if learner.enabled:
                            rate = (status.get("signal") or {}).get("rate")
                            # In learn mode OP25 runs on whatever it found, not
                            # the saved system: don't tie what it hears to that.
                            await asyncio.to_thread(
                                learner.observe, _last_update, None,
                                None if learn.active else _running_system_id(),
                                "learn" if learn.active else "passive", rate)

                    if ws_clients:
                        await _broadcast(_status_payload(status))
            except asyncio.CancelledError:
                raise
            except Exception:
                # This loop drives lockouts, mute, alerts and call tagging:
                # one bad status must not stop it for good.
                log.exception("status poller")
            # Muting and a call in progress need fresher status; a new call
            # also wakes us at once.
            fast = muting or call_log.current is not None
            try:
                await asyncio.wait_for(_poll_now.wait(), 0.5 if fast else 1.0)
            except asyncio.TimeoutError:
                pass


# ── OP25 API proxy ────────────────────────────────────────────────────────────

@app.get("/api/signal")
async def get_signal():
    """Decode-quality reading plus the last hour of history (Status tab)."""
    return signal_meter.snapshot()


@app.get("/api/status")
async def get_status():
    async with httpx.AsyncClient() as client:
        status = await _get_status(client, timeout=5.0)
    if status is None:
        raise HTTPException(503, detail="OP25 not available")
    return status


def _tags_talkgroups() -> list[dict]:
    """Talkgroups from the tags file OP25 was configured with (trunk.tsv)."""
    try:
        tags_file = op25_config.load_trunk(CONFIG_DIR / "trunk.tsv")["tgid_tags_file"]
        lines = Path(tags_file).read_text().splitlines() if tags_file else []
    except (op25_config.ConfigError, OSError):
        return []
    out = []
    for line in lines:
        cols = line.split("\t")
        try:
            tgid = int(cols[0])
        except (ValueError, IndexError):
            continue
        tag = cols[1].strip() if len(cols) > 1 else ""
        try:
            prio = int(cols[2]) if len(cols) > 2 else 3
        except ValueError:
            prio = 3
        out.append({"tgid": tgid, "tag": tag or str(tgid), "priority": prio, "active": tgid == _last_tgid})
    return out


@app.get("/api/talkgroups")
async def get_talkgroups():
    # multi_rx has no talkgroup listing API; its tags come from our tags file.
    return _tags_talkgroups()


class Priority(BaseModel):
    priority: int


@app.put("/api/talkgroups/{tgid}/priority")
async def set_talkgroup_priority(tgid: int, body: Priority):
    """Set a talkgroup's priority (1 highest .. 9) in the active saved system
    and hand it to OP25 at once. OP25 leaves a call for a waiting talkgroup
    with a lower number (needs two dongles to hear grants mid-call)."""
    if not 1 <= body.priority <= 9:
        raise HTTPException(400, "priority must be 1-9")
    sys_id, site_id = store.get_setting(ACTIVE_SYSTEM), store.get_setting(ACTIVE_SITE)
    system = store.get_system(int(sys_id)) if sys_id and sys_id.isdigit() else None
    if not system:
        raise HTTPException(400, "Priorities need a saved system in use (⚙ → Saved systems)")
    if not store.update_talkgroup(system["id"], tgid, priority=body.priority):
        raise HTTPException(404, "That talkgroup isn't in the saved system (import it from RadioReference)")
    site = next((x for x in system["sites"] if str(x["id"]) == site_id), None) or system["sites"][0]
    write_op25_config(system, site)
    async with httpx.AsyncClient() as client:
        try:
            await _op25_command(client, "reload")     # re-reads tags + priorities (squelch_tk_p25)
            applied = True
        except Exception:
            applied = False
    return {"ok": True, "tgid": tgid, "priority": body.priority, "applied_now": applied}


async def _command(command: str, arg1: int = 0):
    async with httpx.AsyncClient() as client:
        try:
            await _op25_command(client, command, arg1)
            return {"ok": True}
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


def _dmr_target() -> Optional[dict]:
    """The DMR call Monitor shows (playing between P25 calls), when no P25
    call is on the air. The Monitor buttons act on it instead of OP25."""
    clip = audio_hub.clip_now
    if clip and clip.get("tgid") and not _last_tgid:
        return clip
    return None


@app.post("/api/hold")
async def hold_current():
    """Hold the current talkgroup (multi_rx toggles: a second hold releases it).
    On a DMR call: play only that talkgroup's DMR calls (tap again to release)."""
    ing = sdrtrunk.ingest
    clip = _dmr_target()
    if clip:
        h = ing.hold
        same = h and h["system"] == clip.get("system") and h["tgid"] == clip.get("tgid")
        return {"ok": True, "dmr_hold": ing.set_hold(None if same else clip)}
    if ing.hold and not _last_tgid:
        return {"ok": True, "dmr_hold": ing.set_hold(None)}
    return await _command("hold", 0)


@app.post("/api/hold/{tgid}")
async def hold_talkgroup(tgid: int):
    return await _command("hold", tgid)


@app.post("/api/dmr/hold")
async def hold_dmr_talkgroup(body: dict):
    """Hold a DMR talkgroup from the Groups tab ({system, tgid, tag}); {} releases."""
    if not body.get("tgid"):
        return {"ok": True, "dmr_hold": sdrtrunk.ingest.set_hold(None)}
    try:
        info = {"system": str(body.get("system") or ""), "tgid": int(body["tgid"]),
                "tag": str(body.get("tag") or "")}
    except (TypeError, ValueError):
        raise HTTPException(400, "tgid must be a number")
    return {"ok": True, "dmr_hold": sdrtrunk.ingest.set_hold(info)}


@app.post("/api/skip")
async def skip_call():
    if _dmr_target():
        audio_hub.skip_clip()
        return {"ok": True, "dmr": True}
    return await _command("skip")


@app.post("/api/lockout")
async def lockout_call():
    clip = _dmr_target()
    if clip:
        try:
            await asyncio.to_thread(sdrtrunk.set_talkgroup, clip.get("system") or "", int(clip["tgid"]),
                                    {"lockout": True, "tag": None})
        except (KeyError, sdrtrunk.ConfigError) as e:
            raise HTTPException(400, f"Couldn't lock out DMR talkgroup: {e}")
        audio_hub.skip_clip()
        audio_hub.drop_clips(lambda i: not (i.get("system") == clip.get("system")
                                            and i.get("tgid") == clip.get("tgid")))
        return {"ok": True, "dmr": True}
    return await _command("lockout", 0)


@app.post("/api/scan")
async def resume_scan():
    """Release a hold. multi_rx has no "scan" command: hold 0 while holding
    clears it. Also releases a DMR hold."""
    dmr_released = False
    if sdrtrunk.ingest.hold:
        sdrtrunk.ingest.set_hold(None)
        dmr_released = True
    async with httpx.AsyncClient() as client:
        status = await _get_status(client)
        if status is None:
            if dmr_released:
                return {"ok": True}
            raise HTTPException(503, detail="OP25 not available")
        if status.get("hold_tgid"):
            try:
                await _op25_command(client, "hold", 0)
            except Exception:
                raise HTTPException(503, detail="OP25 not available")
    return {"ok": True}


# ── Audio stream ──────────────────────────────────────────────────────────────

@app.get("/stream")
async def audio_stream():
    """
    Live MP3 stream (iOS Safari plays it natively). Every listener shares one
    upstream OP25 audio source and one ffmpeg encoder; see server/audio.py.
    """
    queue = audio_hub.subscribe()

    async def generate():
        try:
            while True:
                yield await queue.get()
        finally:
            audio_hub.unsubscribe(queue)

    return StreamingResponse(
        generate(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ── Mute / lockout lists ──────────────────────────────────────────────────────

class ListEntry(BaseModel):
    tag: Optional[str] = ""


class ListImport(BaseModel):
    mute:    list[tuple[int, str]] = []
    lockout: list[tuple[int, str]] = []


def _lists_message() -> str:
    return json.dumps({"type": "lists", **_lists_snapshot()})


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise HTTPException(404, "Unknown list")


async def _lists_changed() -> dict:
    await _broadcast(_lists_message())
    return _lists_snapshot()


@app.get("/api/lists")
async def get_lists():
    return _lists_snapshot()


@app.put("/api/lists/{kind}/{tgid}")
async def list_add(kind: str, tgid: int, entry: ListEntry):
    _check_kind(kind)
    sys_id = _running_system_id()
    if kind == "lockout" and sys_id is not None and store.get_talkgroup(sys_id, tgid):
        # A talkgroup of the system in use: lock it out there (system editor).
        store.edit_talkgroup(sys_id, tgid, {"lockout": 1})
    else:
        tg_lists.add(kind, tgid, entry.tag or "")
    if kind == "lockout":
        _write_blacklist()
    if kind == "lockout" and tgid == _last_tgid:
        # Locked out the talkgroup that is on the air right now: act immediately.
        async with httpx.AsyncClient() as client:
            await _maybe_auto_lockout(client, tgid)
    return await _lists_changed()


async def _undo_op25_lockouts() -> None:
    """multi_rx keeps a runtime lockout until "reload", which (with
    squelch_tk_p25) resets its blacklist to squelch_blacklist.tsv. So rewrite
    that file without the unlocked talkgroup, then reload."""
    global _last_lockout
    _last_lockout = (None, 0.0)
    _write_blacklist()
    async with httpx.AsyncClient() as client:
        try:
            await _op25_command(client, "reload")
        except Exception:
            pass


@app.delete("/api/lists/{kind}/{tgid}")
async def list_remove(kind: str, tgid: int):
    _check_kind(kind)
    tg_lists.remove(kind, tgid)
    if kind == "lockout":
        sys_id = _running_system_id()
        if sys_id is not None:
            store.bulk_talkgroups(sys_id, [tgid], lockout=False)
        await _undo_op25_lockouts()
    return await _lists_changed()


@app.delete("/api/lists/{kind}")
async def list_clear(kind: str):
    _check_kind(kind)
    tg_lists.clear(kind)
    if kind == "lockout":
        sys_id = _running_system_id()
        if sys_id is not None:
            store.bulk_talkgroups(sys_id, list(store.locked_talkgroups(sys_id)), lockout=False)
        await _undo_op25_lockouts()
    return await _lists_changed()


@app.post("/api/lists/import")
async def list_import(data: ListImport):
    """Merge lists a browser kept in localStorage before they moved server-side."""
    tg_lists.merge("mute", data.mute)
    tg_lists.merge("lockout", data.lockout)
    _write_blacklist()
    return await _lists_changed()


# ── WebSocket ─────────────────────────────────────────────────────────────────

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    outbox: asyncio.Queue = asyncio.Queue(maxsize=WS_OUTBOX)
    # The current state goes first, ahead of anything broadcast meanwhile.
    outbox.put_nowait(_lists_message())
    ws_clients[websocket] = outbox
    sender = asyncio.create_task(_ws_sender(websocket, outbox))
    try:
        async with httpx.AsyncClient() as client:
            status = await _get_status(client)
        for payload in (_status_payload(status), json.dumps(watchdog.snapshot()), json.dumps(learn.status()),
                        json.dumps(radios.status()),
                        json.dumps({"type": "dmr_hold", "hold": sdrtrunk.ingest.hold}),
                        json.dumps({"type": "dmr_live", "calls": sdrtrunk.live.current()})):
            try:
                outbox.put_nowait(payload)
            except asyncio.QueueFull:
                pass

        while True:
            # Keep socket open; client sends pings
            await websocket.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        ws_clients.pop(websocket, None)
        sender.cancel()
        try:
            await sender
        except BaseException:
            pass


# ── RadioReference account (official API, Premium required) ─────────────────

class RRLogin(BaseModel):
    username: str
    password: str
    app_key: Optional[str] = None


def _rr_creds() -> dict:
    creds = rr_creds.load()
    if not creds:
        raise HTTPException(401, "Sign in to RadioReference first")
    return creds


async def _rr(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except RRError as e:
        raise HTTPException(e.status, str(e))


@app.get("/api/rr/account")
async def rr_account():
    creds = rr_creds.load()
    if not creds:
        return {
            "signed_in": False,
            "app_key_set": bool(secrets_env.get("RR_APP_KEY")),
        }
    account = creds.get("account") or {}
    return {
        "signed_in": True,
        "username": creds["username"],
        "sub_expires": account.get("sub_expires", ""),
        "app_key_set": bool(creds.get("app_key")),
    }


@app.post("/api/rr/account")
async def rr_sign_in(body: RRLogin):
    """Check the credentials against RadioReference, then store them locally."""
    username = body.username.strip()
    if not username or not body.password:
        raise HTTPException(400, "Username and password are required")
    stored = rr_creds.load() or {}
    app_key = (body.app_key or "").strip() or secrets_env.get("RR_APP_KEY") or stored.get("app_key", "")
    creds = {"username": username, "password": body.password, "app_key": app_key}
    account = await _rr(rr_client.get_user, creds)
    rr_creds.save(username, body.password, (body.app_key or "").strip() or stored.get("app_key", ""), account)
    return {"signed_in": True, "username": account["username"], "sub_expires": account["sub_expires"]}


@app.delete("/api/rr/account")
async def rr_sign_out():
    rr_creds.clear()
    return {"signed_in": False}


class RRImport(BaseModel):
    system: str   # RR system id, or a radioreference.com/db/sid/N link
    discard_edits: bool = False   # drop your editor changes, match RR again


@app.post("/api/rr/import")
async def rr_import(body: RRImport):
    """Download a trunked system from RadioReference and save it locally (re-run to refresh)."""
    try:
        sid = parse_system_id(body.system)
    except RRError as e:
        raise HTTPException(e.status, str(e))
    data = await _rr(rr_client.fetch_system, _rr_creds(), sid)
    if not data["sites"]:
        raise HTTPException(404, f"RadioReference returned no sites for system {sid}")
    system_id = store.upsert_rr_system(data, discard_edits=body.discard_edits)
    result = await _system_edited(system_id)
    system = store.get_system(system_id)
    system["result"] = result
    return system


@app.post("/api/sdrtrunk/import")
async def rr_import_dmr(body: RRImport):
    """Add (or refresh) a DMR Capacity Plus system for SDRTrunk from RadioReference."""
    try:
        sid = parse_system_id(body.system)
    except RRError as e:
        raise HTTPException(e.status, str(e))
    data = await _rr(rr_client.fetch_system, _rr_creds(), sid)
    try:
        new = sdrtrunk.system_from_rr(data)
        await asyncio.to_thread(sdrtrunk.add_system, new)
    except sdrtrunk.ConfigError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "system": new["name"], "talkgroups": len(new["talkgroups"]),
            "frequencies_mhz": new["frequencies_mhz"], "note": await sdrtrunk.restart_if_running()}


# ── Saved systems ────────────────────────────────────────────────────────────

@app.get("/api/systems")
async def list_systems():
    return store.list_systems()


def _system_or_404(system_id: int) -> dict:
    system = store.get_system(system_id)
    if not system:
        raise HTTPException(404, "System not found")
    return system


@app.get("/api/systems/{system_id}")
async def get_system(system_id: int):
    system = _system_or_404(system_id)
    # Sites heard over the air (decoded, or announced as adjacent).
    system["learned_sites"] = store.learned_sites_for_saved(system_id)
    return system


def _with_global_lock(tg: Optional[dict]) -> Optional[dict]:
    """global_lock: also on the Lockout list, which applies to every system."""
    if tg is not None:
        tg["global_lock"] = tg_lists.has("lockout", tg["tgid"])
    return tg


@app.get("/api/systems/{system_id}/talkgroups")
async def get_system_talkgroups(system_id: int):
    _system_or_404(system_id)
    return [_with_global_lock(t) for t in store.list_talkgroups(system_id)]


async def _unlock_everywhere(tgids: list[int]) -> None:
    """Unlocking in the editor also takes the talkgroup off the every-system
    Lockout list, so it really is unlocked."""
    gone = [t for t in tgids if tg_lists.has("lockout", t)]
    for t in gone:
        tg_lists.remove("lockout", t)
    if gone:
        await _undo_op25_lockouts()
        await _broadcast(_lists_message())


# ── System editor ────────────────────────────────────────────────────────────
# Everything about a saved system can be changed by hand. On a RadioReference
# system, what you change is remembered (store.py "edited"), so "Refresh from
# RR" brings in RR's updates and keeps your edits.

SYSTEM_TYPES = ("Project 25 Phase I", "Project 25 Phase II", "Motorola Type II", "Motorola Type II SmartZone",
                "Motorola Type II SmartZone OmniLink", "DMR Tier III", "DMR Motorola Capacity Plus",
                "DMR Motorola Connect Plus", "DMR Hytera XPT", "NXDN", "EDACS", "LTR", "Other")


def _hex_or_blank(val: Optional[str], what: str, max_bits: int) -> str:
    """Hex as RR shows it (no 0x, upper case), or '' for unknown/auto."""
    v = (val or "").strip().lower().removeprefix("0x")
    if not v:
        return ""
    if not re.fullmatch(r"[0-9a-f]+", v) or int(v, 16) >= 1 << max_bits:
        raise HTTPException(400, f"{what} must be hex, up to {max_bits // 4} digits")
    return "" if int(v, 16) == 0 else f"{int(v, 16):X}"


def _text(val: Optional[str], what: str, limit: int = 100, required: bool = False) -> Optional[str]:
    if val is None:
        return None
    v = _sanitize_tsv(val)[:limit]
    if required and not v:
        raise HTTPException(400, f"{what} cannot be empty")
    return v


class SystemFields(BaseModel):
    name: Optional[str] = None
    system_type: Optional[str] = None
    flavor: Optional[str] = None
    location: Optional[str] = None
    wacn: Optional[str] = None
    sysid: Optional[str] = None
    modulation: Optional[str] = None
    notes: Optional[str] = None


def _system_fields(body: SystemFields) -> dict:
    if body.modulation is not None and body.modulation not in ("cqpsk", "c4fm"):
        raise HTTPException(400, "modulation must be cqpsk or c4fm")
    out = {
        "name": _text(body.name, "Name", required=True),
        "system_type": _text(body.system_type, "System type", 60),
        "flavor": _text(body.flavor, "Flavor", 60),
        "location": _text(body.location, "Location", 120),
        "wacn": None if body.wacn is None else _hex_or_blank(body.wacn, "WACN", 20),
        "sysid": None if body.sysid is None else _hex_or_blank(body.sysid, "System ID", 16),
        "modulation": body.modulation,
        # Notes are never written to OP25's files, so newlines are fine.
        "notes": None if body.notes is None else body.notes.replace("\r", "")[:4000],
    }
    return {k: v for k, v in out.items() if v is not None}


async def _system_edited(system_id: int) -> dict:
    """After an edit: if this is the system in use, rewrite OP25's files and
    have it reload talkgroups and lockouts. Changes to the control channels,
    NAC, name or modulation need an OP25 restart (restart_needed)."""
    if _active_system_id() != system_id:
        return {"in_use": False, "applied": False, "restart_needed": False}
    trunk = CONFIG_DIR / "trunk.tsv"
    try:
        before = trunk.read_text()
    except OSError:
        before = None
    reloaded = await _rewrite_active_config(reload=True)
    try:
        after = trunk.read_text()
    except OSError:
        after = None
    await _broadcast(_lists_message())
    return {"in_use": True, "applied": reloaded, "restart_needed": before != after}


def _editor_payload(system_id: int, result: Optional[dict] = None) -> dict:
    system = _system_or_404(system_id)
    system["learned_sites"] = store.learned_sites_for_saved(system_id)
    if result is not None:
        system["result"] = result
    return system


@app.get("/api/system-types")
async def system_types():
    return list(SYSTEM_TYPES)


@app.post("/api/systems")
async def create_system(body: SystemFields):
    """A new, empty saved system (add sites and talkgroups in the editor)."""
    fields = _system_fields(body)
    if not fields.get("name"):
        raise HTTPException(400, "Name cannot be empty")
    return _editor_payload(store.create_system(fields))


@app.patch("/api/systems/{system_id}")
async def update_system(system_id: int, body: SystemFields):
    _system_or_404(system_id)
    store.edit_system(system_id, _system_fields(body))
    return _editor_payload(system_id, await _system_edited(system_id))


class FreqIn(BaseModel):
    freq_mhz: float
    use: Literal["d", "a", ""] = ""
    lcn: Optional[int] = None


class SiteFields(BaseModel):
    site_number: Optional[str] = None
    rfss: Optional[str] = None
    nac: Optional[str] = None
    description: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    range_mi: Optional[float] = None
    tdma_cc: Optional[bool] = None
    freqs: Optional[list[FreqIn]] = None


def _site_fields(body: SiteFields) -> tuple[dict, Optional[list[dict]]]:
    for name, val, lo, hi in (("Latitude", body.lat, -90, 90), ("Longitude", body.lon, -180, 180),
                              ("Range", body.range_mi, 0, 1000)):
        if val is not None and not lo <= val <= hi:
            raise HTTPException(400, f"{name} must be between {lo} and {hi}")
    fields = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k != "freqs"}
    for k in ("site_number", "rfss", "description"):
        if k in fields:
            fields[k] = _text(fields[k] or "", k, 100)
    if "nac" in fields:
        fields["nac"] = _hex_or_blank(fields["nac"], "NAC", 12)
    if "tdma_cc" in fields:
        fields["tdma_cc"] = 1 if fields["tdma_cc"] else 0
    freqs = None
    if body.freqs is not None:
        freqs, seen = [], set()
        for f in body.freqs:
            if not 25 <= f.freq_mhz <= 1300:
                raise HTTPException(400, f"{f.freq_mhz} isn't a frequency in MHz (25-1300)")
            key = round(f.freq_mhz, 5)
            if key in seen:
                raise HTTPException(400, f"{f.freq_mhz} MHz is listed twice")
            seen.add(key)
            freqs.append({"freq_mhz": key, "use": f.use, "lcn": f.lcn})
    return fields, freqs


@app.post("/api/systems/{system_id}/sites")
async def add_site(system_id: int, body: SiteFields):
    _system_or_404(system_id)
    fields, freqs = _site_fields(body)
    store.add_site(system_id, fields, freqs or [])
    return _editor_payload(system_id, await _system_edited(system_id))


@app.put("/api/systems/{system_id}/sites/{site_id}")
async def edit_site(system_id: int, site_id: int, body: SiteFields):
    _system_or_404(system_id)
    fields, freqs = _site_fields(body)
    if not store.edit_site(system_id, site_id, fields, freqs):
        raise HTTPException(404, "Site not found in this system")
    return _editor_payload(system_id, await _system_edited(system_id))


@app.delete("/api/systems/{system_id}/sites/{site_id}")
async def delete_site(system_id: int, site_id: int):
    if not store.delete_site(system_id, site_id):
        raise HTTPException(404, "Site not found in this system")
    if _active_system_id() == system_id and store.get_setting(ACTIVE_SITE) is None:
        # The site in use is gone: carry on with the system's first site.
        system = _system_or_404(system_id)
        if system["sites"]:
            store.set_setting(ACTIVE_SITE, str(system["sites"][0]["id"]))
    return _editor_payload(system_id, await _system_edited(system_id))


@app.post("/api/systems/{system_id}/sites/learned/{learned_site_id}")
async def add_learned_site(system_id: int, learned_site_id: int):
    """Copy a site heard over the air (decoded or announced) into the system."""
    _system_or_404(system_id)
    if store.add_learned_site(system_id, learned_site_id) is None:
        raise HTTPException(404, "That heard site isn't linked to this system or has no control channel")
    return _editor_payload(system_id, await _system_edited(system_id))


class TalkgroupUpdate(BaseModel):
    alpha: Optional[str] = None
    description: Optional[str] = None
    mode: Optional[str] = None
    category: Optional[str] = None
    encrypted: Optional[int] = None
    priority: Optional[int] = None
    lockout: Optional[bool] = None


class TalkgroupNew(TalkgroupUpdate):
    tgid: int


def _tg_fields(body: TalkgroupUpdate) -> dict:
    if body.priority is not None and not 1 <= body.priority <= 9:
        raise HTTPException(400, "priority must be 1-9")
    if body.encrypted is not None and body.encrypted not in (0, 1, 2):
        raise HTTPException(400, "encrypted must be 0 (no), 1 (partly) or 2 (always)")
    out = {
        "alpha": _text(body.alpha, "Name", 64),
        "description": _text(body.description, "Description", 200),
        "mode": _text(body.mode, "Mode", 8),
        "category": _text(body.category, "Category", 64),
        "encrypted": body.encrypted,
        "priority": body.priority,
        "lockout": None if body.lockout is None else int(body.lockout),
    }
    return {k: v for k, v in out.items() if v is not None}


@app.post("/api/systems/{system_id}/talkgroups")
async def add_system_talkgroup(system_id: int, body: TalkgroupNew):
    _system_or_404(system_id)
    if not 1 <= body.tgid <= 16777215:
        raise HTTPException(400, "Talkgroup must be 1-16777215")
    if not store.add_talkgroup(system_id, body.tgid, _tg_fields(body)):
        raise HTTPException(409, f"Talkgroup {body.tgid} is already in this system")
    result = await _system_edited(system_id)
    return {"ok": True, "talkgroup": _with_global_lock(store.get_talkgroup(system_id, body.tgid)), "result": result}


@app.patch("/api/systems/{system_id}/talkgroups/{tgid}")
async def update_system_talkgroup(system_id: int, tgid: int, body: TalkgroupUpdate):
    if not store.edit_talkgroup(system_id, tgid, _tg_fields(body)):
        raise HTTPException(404, "Talkgroup not found")
    result = await _system_edited(system_id)
    if body.lockout is False:
        await _unlock_everywhere([tgid])
    return {"ok": True, "talkgroup": _with_global_lock(store.get_talkgroup(system_id, tgid)), "result": result}


@app.delete("/api/systems/{system_id}/talkgroups/{tgid}")
async def delete_system_talkgroup(system_id: int, tgid: int):
    if not store.delete_talkgroup(system_id, tgid):
        raise HTTPException(404, "Talkgroup not found")
    return {"ok": True, "result": await _system_edited(system_id)}


class TalkgroupBulk(BaseModel):
    tgids: list[int]
    priority: Optional[int] = None
    lockout: Optional[bool] = None


@app.post("/api/systems/{system_id}/talkgroups/bulk")
async def bulk_system_talkgroups(system_id: int, body: TalkgroupBulk):
    """Set priority and/or lockout on many talkgroups at once."""
    _system_or_404(system_id)
    if body.priority is not None and not 1 <= body.priority <= 9:
        raise HTTPException(400, "priority must be 1-9")
    if len(body.tgids) > 20000:
        raise HTTPException(400, "Too many talkgroups at once")
    n = store.bulk_talkgroups(system_id, body.tgids, body.priority, body.lockout)
    result = await _system_edited(system_id)
    if body.lockout is False:
        await _unlock_everywhere(body.tgids)
    return {"ok": True, "changed": n, "result": result}


@app.get("/api/systems/{system_id}/heard")
async def heard_talkgroups(system_id: int):
    """Talkgroups heard over the air on this system that it doesn't list yet."""
    _system_or_404(system_id)
    return store.heard_not_saved(system_id)


class HeardAdd(BaseModel):
    tgids: Optional[list[int]] = None   # None: all of them


@app.post("/api/systems/{system_id}/heard/add")
async def add_heard_talkgroups(system_id: int, body: HeardAdd):
    _system_or_404(system_id)
    n = store.add_heard_talkgroups(system_id, body.tgids)
    return {"ok": True, "added": n, "result": await _system_edited(system_id)}


@app.delete("/api/systems/{system_id}")
async def delete_system(system_id: int):
    was_active = _active_system_id() == system_id
    if not store.delete_system(system_id):
        raise HTTPException(404, "System not found")
    if was_active:
        _write_blacklist()
        await _broadcast(_lists_message())
    return {"ok": True}


class Activate(BaseModel):
    site_id: Optional[int] = None


@app.post("/api/systems/{system_id}/activate")
async def activate_system(system_id: int, body: Activate):
    """Write trunk.tsv (plus talkgroup tags) for one site of a saved system."""
    system = _system_or_404(system_id)
    sites = system["sites"]
    if not sites:
        raise HTTPException(400, "This system has no sites")
    site = next((s for s in sites if s["id"] == body.site_id), None) if body.site_id else sites[0]
    if not site:
        raise HTTPException(404, "Site not found in this system")
    if not Store.control_channels(site):
        raise HTTPException(400, "This site has no control channels listed")
    path = write_op25_config(system, site)
    _chose_system(system_id)
    store.set_setting(ACTIVE_SITE, str(site["id"]))
    _refresh_locked()
    await _broadcast(_lists_message())
    return {"ok": True, "path": str(path), "system_id": system_id, "site_id": site["id"],
            "restart_needed": _system_pending()}


# ── Learn mode ───────────────────────────────────────────────────────────────

class LearnStart(BaseModel):
    bands: list[str] = [b for b, v in learn_mode.BANDS.items() if v["default"]]
    minutes: int = learn_mode.DEFAULT_MINUTES


@app.get("/api/learn")
async def learn_status():
    return learn.status()


@app.post("/api/learn/start")
async def learn_start(body: LearnStart):
    try:
        return await learn.start(body.bands, body.minutes)
    except learn_mode.LearnError as e:
        raise HTTPException(409, str(e))


@app.get("/api/learn/runs/{run_id}/candidates")
async def learn_candidates(run_id: str):
    """What a run found (also after it ended), strongest first."""
    return await asyncio.to_thread(store.list_candidates, run_id[:64])


@app.post("/api/learn/stop")
async def learn_stop():
    return await learn.stop("stopped")


# ── Learned talkgroups and units (learner.py) ─────────────────────────────────

def _learned_system_or_default(lsys: Optional[int]) -> Optional[dict]:
    """The learned system asked for, else the one OP25 is decoding now, else
    the one linked to the active saved system."""
    if lsys is not None:
        found = store.get_learned_system(lsys)
        if not found:
            raise HTTPException(404, "Learned system not found")
        return found
    if learner.current is not None:
        return store.get_learned_system(learner.current)
    active = _active_system_id()
    return store.learned_system_for_saved(active) if active is not None else None


@app.get("/api/learned/systems")
async def learned_systems():
    rows = await asyncio.to_thread(store.list_learned_systems)
    for r in rows:
        try:
            r["rr_report"] = json.loads(r.get("rr_report") or "null")
        except ValueError:
            r["rr_report"] = None
    return rows


class LearnedSave(BaseModel):
    name: Optional[str] = None


@app.post("/api/learned/systems/{lsys_id}/save")
async def learned_system_save(lsys_id: int, body: LearnedSave):
    """Make a saved system (sites, control channels, named talkgroups) from a
    learned one. Use it from ⚙ → Saved systems, or activate it right away."""
    lsys = store.get_learned_system(lsys_id)
    if not lsys:
        raise HTTPException(404, "Learned system not found")
    if lsys["system_id"] is not None and store.get_system(lsys["system_id"]):
        raise HTTPException(409, "This system is already saved")
    if not any(s["cc_mhz"] for s in store.list_learned_sites(lsys_id)):
        raise HTTPException(400, "No control channel learned for this system yet")
    name = _sanitize_tsv(body.name or "")[:60] or f"Learned {lsys['wacn']:X}-{lsys['sysid']:X}"
    system_id = store.save_learned_as_system(lsys_id, name)
    return store.get_system(system_id)


class LearnedRRCheck(BaseModel):
    system: Optional[str] = None     # RR system id or link; else saved systems, then zip search
    zip: Optional[str] = None


RR_ZIP = "rr_zip"


@app.get("/api/learned/rr")
async def learned_rr_settings():
    return {"zip": store.get_setting(RR_ZIP) or "", "signed_in": rr_creds.load() is not None}


@app.post("/api/learned/systems/{lsys_id}/rr/check")
async def learned_rr_check(lsys_id: int, body: LearnedRRCheck):
    """Find this learned system on RadioReference and say where they differ."""
    if not store.get_learned_system(lsys_id):
        raise HTTPException(404, "Learned system not found")
    sid = None
    if (body.system or "").strip():
        try:
            sid = parse_system_id(body.system)
        except RRError as e:
            raise HTTPException(e.status, str(e))
    zipcode = (body.zip or "").strip()
    if zipcode:
        if not re.fullmatch(r"\d{5}", zipcode):
            raise HTTPException(400, "Enter a 5-digit US zip code")
        store.set_setting(RR_ZIP, zipcode)
    else:
        zipcode = store.get_setting(RR_ZIP) or ""
    return await _rr(rr_match.check, store, rr_client, _rr_creds(), lsys_id, sid, zipcode)


class LearnedRRImport(BaseModel):
    rr_sid: int


@app.post("/api/learned/systems/{lsys_id}/rr/import")
async def learned_rr_import(lsys_id: int, body: LearnedRRImport):
    """Save the matching RadioReference system (sites, talkgroup names) and
    link the learned system to it."""
    system_id = await _rr(rr_match.import_system, store, rr_client, _rr_creds(), lsys_id, body.rr_sid)
    return store.get_system(system_id)


@app.get("/api/learned/talkgroups")
async def learned_talkgroups(lsys: Optional[int] = None, unknown: bool = False, hidden: bool = False,
                             limit: int = 500):
    """Talkgroups heard on a learned system (default: the one on the air).
    unknown=true: only those with no name yet (Groups → Unknown)."""
    system = _learned_system_or_default(lsys)
    if not system:
        return {"system": None, "talkgroups": [], "hidden": 0}
    rows = await asyncio.to_thread(store.learned_talkgroups, system["id"], unknown, hidden, limit)
    hidden_count = 0
    if not hidden:
        everything = await asyncio.to_thread(store.learned_talkgroups, system["id"], unknown, True, limit)
        hidden_count = len(everything) - len(rows)
    return {"system": system, "talkgroups": rows, "hidden": hidden_count}


class LearnedTalkgroupUpdate(BaseModel):
    name: Optional[str] = None
    hidden: Optional[bool] = None


@app.patch("/api/learned/talkgroups/{lsys_id}/{tgid}")
async def learned_talkgroup_update(lsys_id: int, tgid: int, body: LearnedTalkgroupUpdate):
    """Name a learned talkgroup, or hide it from the Unknown list. A name
    goes into OP25's tags at once when the system is the one in use."""
    name = _sanitize_tsv(body.name)[:60] if body.name is not None else None
    if not store.update_learned_talkgroup(lsys_id, tgid, name=name, hidden=body.hidden):
        raise HTTPException(404, "Talkgroup not found")
    applied = False
    system = store.get_learned_system(lsys_id)
    if system and system["system_id"] is None and lsys_id == learner.current and _active_system_id():
        # OP25 is decoding it right now, so it belongs to the system in use.
        store.learned_system(system["wacn"], system["sysid"], link_to=_active_system_id())
        system = store.get_learned_system(lsys_id)
    if name is not None and system and system["system_id"] is not None \
            and system["system_id"] == _active_system_id():
        applied = await _rewrite_active_config(reload=True)
    return {"ok": True, "lsys_id": lsys_id, "tgid": tgid, "name": name, "applied_now": applied}


@app.get("/api/learned/units")
async def learned_units(lsys: Optional[int] = None, limit: int = 500):
    system = _learned_system_or_default(lsys)
    if not system:
        return {"system": None, "units": []}
    return {"system": system, "units": await asyncio.to_thread(store.list_learned_units, system["id"], limit)}


async def _rewrite_active_config(reload: bool = False) -> bool:
    """Rewrite trunk.tsv and tags for the active saved system; optionally
    have OP25 re-read them. True if OP25 took the reload."""
    system_id, site_id = _active_system_id(), store.get_setting(ACTIVE_SITE)
    system = store.get_system(system_id) if system_id is not None else None
    if not system or not system["sites"]:
        return False
    site = next((x for x in system["sites"] if str(x["id"]) == site_id), None) or system["sites"][0]
    if not Store.control_channels(site):
        return False
    write_op25_config(system, site)
    if not reload:
        return False
    async with httpx.AsyncClient() as client:
        try:
            await _op25_command(client, "reload")
            return True
        except Exception:
            return False


# ── trunk.tsv for OP25 (boatbod) ─────────────────────────────────────────────

TRUNK_HEADER = ["Sysname", "Control Channel List", "Offset", "NAC", "Modulation",
                "TGID Tags File", "Whitelist", "Blacklist", "Center Frequency"]


def _sanitize_tsv(value: str) -> str:
    """Strip characters that would corrupt a TSV field."""
    return value.replace("\t", " ").replace("\r", "").replace("\n", " ").replace('"', "'").strip()


def _hex_field(val: Optional[str]) -> str:
    """RR shows NAC/WACN/SYSID in hex without a prefix. OP25 wants 0x-prefixed hex, or 0 for auto."""
    v = (val or "").strip().lower()
    if v.startswith("0x"):
        v = v[2:]
    if not v or not re.fullmatch(r"[0-9a-f]+", v) or int(v, 16) == 0:
        return "0"
    return f"0x{int(v, 16):x}"


def _mhz(f: float) -> str:
    # OP25 treats a value without '.' as Hz, so always keep the decimal point.
    return f"{f:.6f}".rstrip("0").rstrip(".") if f % 1 else f"{f:.1f}"


BLACKLIST_TSV = op25_config.BLACKLIST_TSV


def _write_blacklist(saved_locked: Optional[list] = None) -> None:
    """Write OP25's blacklist file: the active saved system's locked-out
    talkgroups plus Squelch's Lockout list. OP25 reads it at start and on
    "reload" (squelch_tk_p25), so a locked talkgroup can't slip through once
    after a restart, and unlocking one takes effect on the next reload."""
    _refresh_locked()        # every lockout change comes through here
    if saved_locked is None:
        saved_locked = []
        sys_id = store.get_setting(ACTIVE_SYSTEM)
        if sys_id and sys_id.isdigit():
            saved_locked = [t["tgid"] for t in store.list_talkgroups(int(sys_id)) if t["lockout"]]
    tgids = set(int(t) for t in saved_locked)
    tgids.update(e["tgid"] for e in tg_lists.snapshot()["lockout"])
    try:
        CONFIG_DIR.mkdir(exist_ok=True)
        path = CONFIG_DIR / BLACKLIST_TSV
        tmp = path.with_suffix(".tsv.tmp")
        tmp.write_text("".join(f"{t}\n" for t in sorted(tgids)))
        os.replace(tmp, path)
    except OSError as e:
        print(f"could not write {BLACKLIST_TSV}: {e}", flush=True)


def write_op25_config(system: dict, site: dict, extra_ccs: tuple = (), nac: Optional[str] = None) -> Path:
    """trunk.tsv (+ tags and blacklist) for one site. extra_ccs are learned
    control channels appended after the site's own, for OP25 to hunt through
    (watchdog fallback); nac overrides the site's NAC ("0" = any)."""
    CONFIG_DIR.mkdir(exist_ok=True)
    talkgroups = store.list_talkgroups(system["id"])
    # Names you gave learned talkgroups (Groups → Unknown) fill in where the
    # saved system has none.
    learned = store.learned_names_for_saved(system["id"])

    tags_name = ""
    if talkgroups or learned:
        tags_name = "squelch_tags.tsv"
        lines = []
        for t in talkgroups:
            name = t['alpha'] or t['description'] or learned.pop(t['tgid'], "") or str(t['tgid'])
            lines.append(f"{t['tgid']}\t{_sanitize_tsv(name)}\t{t['priority']}")
        lines += [f"{tgid}\t{_sanitize_tsv(name)}\t3" for tgid, name in sorted(learned.items())]
        (CONFIG_DIR / tags_name).write_text("\n".join(lines) + "\n")

    # Always named, even when empty, so the Lockout list can be added later
    # and OP25's "reload" picks it up without regenerating trunk.tsv.
    blacklist_name = BLACKLIST_TSV
    _write_blacklist([t["tgid"] for t in talkgroups if t["lockout"]])

    row = [
        _sanitize_tsv(system["name"]) or "Squelch",
        ",".join(_mhz(f) for f in Store.control_channels(site) + [f for f in extra_ccs
                                                                  if f not in Store.control_channels(site)]),
        "0",
        _hex_field(site.get("nac") if nac is None else nac),
        system.get("modulation") or "cqpsk",
        tags_name,
        "",
        blacklist_name,
        "",
    ]
    quote = lambda v: f'"{v}"'
    text = "\t".join(map(quote, TRUNK_HEADER)) + "\n" + "\t".join(map(quote, row)) + "\n"
    path = CONFIG_DIR / "trunk.tsv"
    path.write_text(text)
    # Rebuild the multi_rx config (config/op25.json) from the new trunk.tsv.
    # op25.service also rebuilds it on start; an error here is logged, not fatal.
    err = regenerate_op25_config()
    if err:
        print(f"op25_config: {err}", flush=True)
    return path


# ── Manual entry (kept for systems not on RadioReference) ────────────────────

class TrunkConfig(BaseModel):
    name: str
    control_channels: list[str]
    nac: Optional[str] = "0"
    wacn: Optional[str] = "0"
    sysid: Optional[str] = "0"


@app.post("/api/config")
async def save_config(cfg: TrunkConfig):
    """Save a hand-entered system to the local store and make it active."""
    name = _sanitize_tsv(cfg.name)
    if not name:
        raise HTTPException(400, "System name is required")
    freqs = []
    for f in cfg.control_channels:
        f = f.strip()
        if not f:
            continue
        try:
            freqs.append(float(f))
        except ValueError:
            raise HTTPException(400, f"Not a frequency in MHz: {f!r}")
    if not freqs:
        raise HTTPException(400, "At least one control channel is required")
    clean = lambda v: _hex_field(v).removeprefix("0x") if _hex_field(v) != "0" else ""
    system_id = store.save_manual_system(name, freqs, clean(cfg.nac), clean(cfg.wacn), clean(cfg.sysid))
    system = store.get_system(system_id)
    path = write_op25_config(system, system["sites"][0])
    _chose_system(system_id)
    store.set_setting(ACTIVE_SITE, str(system["sites"][0]["id"]))
    return {"ok": True, "path": str(path), "system_id": system_id}


# ── Service status & control ──────────────────────────────────────────────────

_KNOWN_SERVICES = ("op25", "op25-web", sdrtrunk.SERVICE)


def _svc_status(name: str) -> str:
    try:
        r = subprocess.run(
            ["systemctl", "is-active", name],
            capture_output=True, text=True, timeout=3,
        )
        return r.stdout.strip()          # "active" | "inactive" | "failed" | …
    except Exception:
        return "unknown"


@app.get("/api/services")
async def get_services():
    # Run blocking systemctl calls in thread pool so we don't block the loop
    loop = asyncio.get_running_loop()
    svc_statuses = {}
    for name in _KNOWN_SERVICES:
        svc_statuses[name] = await loop.run_in_executor(None, _svc_status, name)

    # OP25 HTTP API reachable?
    async with httpx.AsyncClient() as client:
        op25_api = await op25_client.fetch_update(client, OP25_URL, timeout=2.0) is not None

    # RTL-SDR on the USB bus? (read from sysfs; no lsusb needed)
    rtlsdr = bool(find_rtl_dongles())

    return {
        "services": svc_statuses,
        "op25_api": op25_api,
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "audio": audio_hub.status(),
        "rtlsdr": rtlsdr,
        "watchdog": watchdog.snapshot(),
        "call_log": call_log.status(),
        **recorder.status(),
    }


@app.post("/api/services/{name}/restart")
async def restart_service(name: str):
    """Restart a service. A failed restart is an error response (502), not a
    success with ok=false, so no client mistakes it for one."""
    global _op25_restarted
    if name not in _KNOWN_SERVICES:
        raise HTTPException(400, "Unknown service")
    if name != "op25-web" and radios_mod.released():
        raise HTTPException(409, radios_mod.RELEASED_MSG)
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None,
            lambda: subprocess.run(
                ["sudo", "systemctl", "restart", name],
                capture_output=True, text=True, timeout=15,
            ),
        )
    except Exception as e:
        raise HTTPException(500, f"Could not restart {name}: {e}")
    output = (result.stderr or result.stdout or "").strip()
    if result.returncode != 0:
        raise HTTPException(502, f"Restarting {name} failed (exit {result.returncode})"
                                 + (f": {output[:300]}" if output else ""))
    if name == "op25":
        _op25_restarted = True      # OP25 loaded its files again: a pending system can be confirmed
    return {"ok": True, "output": output}


# ── Radios on/off (release both dongles) ─────────────────────────────────────

class RadiosSwitch(BaseModel):
    on: bool


@app.get("/api/radios")
async def get_radios():
    return radios.status()


@app.post("/api/radios")
async def set_radios(body: RadiosSwitch):
    """on=false stops OP25, SDRTrunk, learn mode and analog listening and keeps
    them stopped (even across a reboot); on=true starts OP25 and SDRTrunk again."""
    return await (radios.resume() if body.on else radios.release())


# ── Watchdog ──────────────────────────────────────────────────────────────────

@app.get("/api/watchdog")
async def get_watchdog():
    return watchdog.snapshot()


@app.post("/api/watchdog/retry")
async def retry_watchdog():
    """Run the recovery ladder from the top now (restart, then USB reset)."""
    if watchdog.state == "disabled":
        raise HTTPException(400, "Watchdog is disabled")
    if watchdog.busy:
        raise HTTPException(409, "Recovery already in progress")
    asyncio.create_task(watchdog.retry())
    return {"ok": True}


# ── Recording ─────────────────────────────────────────────────────────────────

@app.post("/api/record/start")
async def record_start():
    try:
        filename = await recorder.start()
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    except OSError as e:
        raise HTTPException(507, str(e))
    return {"ok": True, "file": filename, "max_seconds": int(recorder.max_seconds)}


@app.post("/api/record/stop")
async def record_stop():
    if not recorder.active:
        raise HTTPException(400, "Not recording")
    try:
        saved = await recorder.stop()
    except RecordingError as e:
        raise HTTPException(500, f"Recording stopped, but the file is incomplete: {e}")
    return {"ok": True, "file": saved}


@app.get("/api/record/list")
async def record_list():
    files = recorder.recordings()
    return [
        {"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime}
        for f in files[:30]
    ]


def _safe_recording_path(filename: str) -> Path:
    """Resolve path and confirm it stays inside RECORDINGS_DIR."""
    if not filename or "/" in filename or ".." in filename:
        raise HTTPException(400, "Invalid filename")
    filepath = (RECORDINGS_DIR / filename).resolve()
    if not filepath.is_relative_to(RECORDINGS_DIR.resolve()):
        raise HTTPException(400, "Invalid filename")
    return filepath


@app.get("/api/record/download/{filename}")
async def record_download(filename: str):
    filepath = _safe_recording_path(filename)
    if not filepath.exists():
        raise HTTPException(404, "Not found")
    return FileResponse(filepath, media_type="audio/mpeg", filename=filename)


@app.delete("/api/record/{filename}")
async def record_delete(filename: str):
    filepath = _safe_recording_path(filename)
    try:
        filepath.unlink(missing_ok=True)
    except OSError as e:
        raise HTTPException(500, f"Could not delete file: {e}")
    return {"ok": True}


# ── Settings backup ──────────────────────────────────────────────────────────

@app.get("/api/backup")
async def backup_download():
    """Everything you set up, as one JSON file (see server/backup.py)."""
    data = await asyncio.to_thread(backup.export, store)
    name = f"squelch-backup-{time.strftime('%Y%m%d-%H%M')}.json"
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                       "Cache-Control": "no-store"})


@app.get("/api/backup/status")
async def backup_status():
    return {
        "dir": str(backup.BACKUP_DIR),
        "keep": backup.KEEP,
        "auto": [{"name": p.name, "mtime": p.stat().st_mtime, "size": p.stat().st_size}
                 for p in backup.list_backups()],
    }


@app.post("/api/backup/restore")
async def backup_restore(request: Request):
    body = await request.body()
    if len(body) > backup.MAX_BYTES:
        raise HTTPException(413, "Backup file is too large")
    try:
        data = json.loads(body)
    except ValueError:
        raise HTTPException(400, "Not a Squelch backup file")
    # Keep a copy of what is being replaced, in case the restore was a mistake.
    try:
        await asyncio.to_thread(backup.write_backup, store)
    except OSError as e:
        raise HTTPException(507, f"Could not save a copy of the current setup first: {e}")
    try:
        counts = await asyncio.to_thread(backup.restore, store, data)
    except backup.BackupError as e:
        tg_lists.reload()           # files were put back: keep memory in step
        raise HTTPException(400, str(e))
    tg_lists.reload()
    _units_changed()
    await _broadcast(_lists_message())
    # Rewrite trunk.tsv / tags for the restored active system.
    sys_id, site_id = store.get_setting(ACTIVE_SYSTEM), store.get_setting(ACTIVE_SITE)
    system = store.get_system(int(sys_id)) if sys_id and sys_id.isdigit() else None
    if system:
        site = next((s for s in system["sites"] if str(s["id"]) == site_id), None) \
            or (system["sites"][0] if system["sites"] else None)
        if site and Store.control_channels(site):
            write_op25_config(system, site)
    _write_blacklist()
    return {"ok": True, "restored": counts, "created": data.get("created", "")}
# ── Alerts (ntfy) ────────────────────────────────────────────────────────────

class AlertSettings(BaseModel):
    url: Optional[str] = None
    token: Optional[str] = None
    watchdog: Optional[bool] = None
    cooldown_min: Optional[float] = None
    emergency: Optional[bool] = None


@app.get("/api/alerts")
async def alerts_get():
    return notifier.settings()


@app.put("/api/alerts")
async def alerts_put(body: AlertSettings):
    try:
        return notifier.update(body.url, body.token, body.watchdog, body.cooldown_min,
                               emergency=body.emergency)
    except alerts.AlertError as e:
        raise HTTPException(400, str(e))


@app.post("/api/alerts/test")
async def alerts_test():
    if not notifier.url:
        raise HTTPException(400, "Set an ntfy topic address first")
    if not await notifier.send("Test alert from Squelch. Alerts are working.", title="Squelch test",
                               tags="white_check_mark"):
        raise HTTPException(502, f"Could not reach ntfy: {notifier.last_error}")
    return notifier.settings()


# ── Radio unit names ─────────────────────────────────────────────────────────

class UnitName(BaseModel):
    tag: str


def _units_changed() -> None:
    global _unit_tags
    _unit_tags = store.unit_tags()
    # Also give OP25 the names (it reads them when op25 restarts).
    try:
        if _unit_tags:
            lines = [f"{rid}\t{_sanitize_tsv(tag)}" for rid, tag in sorted(_unit_tags.items())]
            tmp = UNITS_TSV.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n")
            tmp.replace(UNITS_TSV)
        else:
            UNITS_TSV.unlink(missing_ok=True)
    except OSError as e:
        print(f"units: could not write {UNITS_TSV}: {e}", flush=True)


@app.get("/api/units")
async def units_list():
    return store.list_units()


@app.put("/api/units/{rid}")
async def unit_set(rid: int, body: UnitName):
    if not 1 <= rid <= 0xFFFFFF:
        raise HTTPException(400, "Unit IDs are 1 to 16777215")
    tag = _sanitize_tsv(body.tag)[:40]
    store.set_unit(rid, tag)
    _units_changed()
    return {"rid": rid, "tag": tag}


@app.delete("/api/units/{rid}")
async def unit_delete(rid: int):
    store.set_unit(rid, "")
    _units_changed()
    return {"ok": True}


# ── Call log ─────────────────────────────────────────────────────────────────

CallSort = Literal["newest", "oldest", "longest", "shortest"]


ACTIVE_CALL_SYSTEM = "@active"     # ?system= value meaning "the system OP25 runs now"


def _active_system_name() -> Optional[str]:
    """Name of the system OP25 is set up for, as it reports it with each call
    (trunk.tsv Sysname, written from the active saved system's name)."""
    try:
        return op25_config.load_trunk(CONFIG_DIR / "trunk.tsv")["name"]
    except (op25_config.ConfigError, OSError, KeyError):
        return None


def _call_system(system: Optional[str]) -> Optional[str]:
    """?system= on the call log: missing = every system, "@active" = the
    system in use (no system set up: matches nothing), else that name."""
    if system is None:
        return None
    if system == ACTIVE_CALL_SYSTEM:
        name = _active_system_name()
        return name if name is not None else "\x00none"
    return system[:200]


def _with_transcripts(rows: list[dict]) -> list[dict]:
    """Each call's transcript (text, and status: done/empty/error), or none yet."""
    found = store.transcripts_for([r["id"] for r in rows])
    sums = store.summaries_for([r["id"] for r in rows])
    for r in rows:
        t = found.get(r["id"])
        r["transcript"] = t["text"] if t else None
        r["transcript_status"] = t["status"] if t else None
        s = sums.get(r["id"]) or {}
        r["summary"] = s.get("summary") or None
        r["incidents"] = s.get("incidents") or []
    return rows


@app.get("/api/calls")
async def calls_list(tgid: Optional[int] = None, q: str = "", before: Optional[float] = None,
                     kept: bool = False, limit: int = 50, sort: CallSort = "newest",
                     offset: int = 0, system: Optional[str] = None, said: str = "",
                     incident: Optional[int] = None):
    """said: only calls whose transcript has these words ("a phrase", pre*).
    incident: only that incident's calls (any system)."""
    sys_name = _call_system(system)

    def fetch():
        ids = store.incident_call_ids(incident) if incident is not None else None
        return _with_transcripts(store.list_calls(
            tgid, q.strip()[:100], before, None, kept, limit, sort=sort, offset=offset,
            system=None if ids is not None else sys_name, said=said.strip()[:200], ids=ids))
    return await asyncio.to_thread(fetch)


@app.get("/api/calls/talkgroups")
async def calls_talkgroups(system: Optional[str] = None):
    """Talkgroups in the call log, for the talkgroup picker."""
    return await asyncio.to_thread(store.call_talkgroups, _call_system(system))


@app.get("/api/calls/systems")
async def calls_systems():
    """Systems in the call log, and which one OP25 runs now (for the system picker)."""
    rows = await asyncio.to_thread(store.call_systems)
    return {"active": _active_system_name(), "systems": rows}


@app.get("/api/calls/export")
async def calls_export(tgid: Optional[int] = None, q: str = "", kept: bool = False,
                       sort: CallSort = "newest", ids: str = "", format: Literal["zip", "csv"] = "zip",
                       system: Optional[str] = None, said: str = ""):
    """Download calls as a zip (calls.csv + audio/) or just the CSV. Uses the
    same filters as the list, or an explicit comma-separated list of ids."""
    try:
        id_list = [int(i) for i in ids.split(",") if i.strip()] if ids else None
    except ValueError:
        raise HTTPException(400, "Bad call ids")
    sys_name = None if id_list is not None else _call_system(system)

    def build():
        calls = _with_transcripts(store.list_calls(
            tgid, q.strip()[:100], None, None, kept, EXPORT_MAX, sort=sort, ids=id_list,
            max_limit=EXPORT_MAX, system=sys_name, said="" if id_list is not None else said.strip()[:200]))
        return export_rows(calls, store.unit_tags(), call_log.path_of, audio=format == "zip")

    rows = await asyncio.to_thread(build)
    if not rows:
        raise HTTPException(404, "No calls to export")
    stamp = time.strftime("%Y%m%d-%H%M")
    label = f"-tg{tgid}" if tgid is not None else ""
    name = f"squelch-calls-{stamp}{label}.{format}"
    headers = {"Content-Disposition": f'attachment; filename="{name}"'}
    if format == "csv":
        return Response(export_csv(rows), media_type="text/csv; charset=utf-8", headers=headers)
    return StreamingResponse(export_zip(rows), media_type="application/zip", headers=headers)


@app.get("/api/calls/stats")
async def calls_stats(days: int = 1, system: Optional[str] = None):
    """Calls per talkgroup per time slot: hourly for a day, 6-hourly for a week."""
    days = 7 if days >= 7 else 1
    bucket = 3600 if days == 1 else 6 * 3600
    slots = days * 86400 // bucket
    # Align slots to the local clock (whole hours / 00:00, 06:00, ...).
    now = time.time()
    lt = time.localtime(now)
    slot_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                              lt.tm_hour - (lt.tm_hour % (bucket // 3600)), 0, 0, 0, 0, -1))
    since = slot_start - (slots - 1) * bucket
    rows: dict = {}
    for r in await asyncio.to_thread(store.call_stats, since, bucket, _call_system(system)):
        key = r["tgid"] or 0
        row = rows.setdefault(key, {"tgid": r["tgid"], "tag": r["tag"] or "", "calls": 0,
                                    "seconds": 0.0, "slots": [0] * slots})
        if 0 <= r["bucket"] < slots:
            row["slots"][r["bucket"]] += r["calls"]
        row["calls"] += r["calls"]
        row["seconds"] += r["seconds"] or 0
        row["tag"] = row["tag"] or r["tag"] or ""
    out = sorted(rows.values(), key=lambda x: (-x["calls"], x["tgid"] or 0))
    for row in out:
        row["seconds"] = round(row["seconds"])
    return {"since": since, "bucket": bucket, "slots": slots, "talkgroups": out,
            "total_calls": sum(x["calls"] for x in out)}


@app.get("/api/calls/settings")
async def calls_settings():
    return call_log.status()


class CallSettings(BaseModel):
    save_audio: Optional[bool] = None
    keep_days: Optional[float] = None           # 0 = no age limit
    keep_mb: Optional[float] = None
    incidents_keep_days: Optional[float] = None  # 0 = keep until deleted
    archive_days: Optional[float] = None         # 0 = archive off


@app.put("/api/calls/settings")
async def calls_settings_update(body: CallSettings):
    """Save audio, and how long calls and incidents are kept (Settings > Calls).
    A shorter limit takes effect at once: older calls go now."""
    for name, val, lo, hi in (("keep_days", body.keep_days, 0, 3650),
                              ("keep_mb", body.keep_mb, 100, 1_000_000),
                              ("incidents_keep_days", body.incidents_keep_days, 0, 3650),
                              ("archive_days", body.archive_days, 0, 3650)):
        if val is not None and not lo <= val <= hi:
            raise HTTPException(400, f"{name} must be between {lo} and {hi}")
    if body.keep_days is not None and 0 < body.keep_days < 1:
        raise HTTPException(400, "Keep calls for at least a day (or 0 for no age limit)")
    if body.keep_days is not None or body.archive_days is not None:
        keep = call_log.keep_days if body.keep_days is None else body.keep_days
        arch = call_log.archive_days if body.archive_days is None else body.archive_days
        if call_log.archive_dir is not None and keep > 0 and arch > 0 and arch >= keep:
            raise HTTPException(400, f"Calls are deleted after {keep:g} days, so audio would never reach the "
                                     f"archive at {arch:g} days. Archive sooner or keep calls longer.")
    if body.save_audio is not None:
        call_log.save_audio = body.save_audio
    pruned = False
    if body.keep_days is not None:
        call_log.keep_days = body.keep_days; pruned = True
    if body.keep_mb is not None:
        call_log.keep_bytes = int(body.keep_mb * 1024 * 1024); pruned = True
    if body.incidents_keep_days is not None:
        call_log.incidents_keep_days = body.incidents_keep_days; pruned = True
    if body.archive_days is not None:
        call_log.archive_days = body.archive_days; pruned = True
    if pruned:
        await asyncio.to_thread(call_log.prune)
    return await asyncio.to_thread(call_log.status)


@app.get("/api/transcripts")
async def transcripts_status():
    """Whisper on this box: installed? on? how far behind?"""
    return await asyncio.to_thread(transcriber.status)


class TranscriptSettings(BaseModel):
    enabled: Optional[bool] = None
    redo: Optional[Literal["errors", "all"]] = None


@app.put("/api/transcripts")
async def transcripts_update(body: TranscriptSettings):
    """Switch transcripts on/off, or forget some so they are made again."""
    if body.enabled is not None:
        if body.enabled and not transcriber.allowed:
            raise HTTPException(409, "Transcripts aren't set up on this box: add SQUELCH_TRANSCRIBE=1 "
                                     "to squelch.env and run ./update.sh")
        await asyncio.to_thread(transcriber.set_enabled, body.enabled)
    if body.redo:
        await asyncio.to_thread(store.forget_transcripts, "error" if body.redo == "errors" else None)
        transcriber.poke()
    return await asyncio.to_thread(transcriber.status)


@app.get("/api/calls/{call_id}/transcript")
async def call_transcript(call_id: int):
    """A call's transcript with timed segments ([start, end, text])."""
    _call_or_404(call_id)
    t = await asyncio.to_thread(store.get_transcript, call_id)
    if t is None:
        raise HTTPException(404, "No transcript for this call yet")
    return t


# ── Claude summaries and incidents (summarize.py) ──────────────────────────
@app.get("/api/ai")
async def ai_status():
    """Is a key set (never the key itself), is it on, this month's spend."""
    return await asyncio.to_thread(summarizer.status)


class AiSettings(BaseModel):
    enabled: Optional[bool] = None
    cap_usd: Optional[float] = None


@app.put("/api/ai")
async def ai_update(body: AiSettings):
    if body.cap_usd is not None:
        if not 0 <= body.cap_usd <= 1000:
            raise HTTPException(400, "The monthly cap must be between $0 and $1,000")
        await asyncio.to_thread(summarizer.set_cap, body.cap_usd)
    if body.enabled is not None:
        if body.enabled and not summarizer.has_key():
            raise HTTPException(409, "No API key: add ANTHROPIC_API_KEY=... to squelch.env, then "
                                     "sudo systemctl restart op25-web")
        await asyncio.to_thread(summarizer.set_enabled, body.enabled)
    return await asyncio.to_thread(summarizer.status)


@app.get("/api/ai/talkgroups")
async def ai_talkgroups(system: Optional[str] = "@active"):
    """Talkgroups heard, and whether their calls go to Claude."""
    return await asyncio.to_thread(summarizer.talkgroups, _call_system(system))


class AiTalkgroup(BaseModel):
    system: str = ""
    tgid: int
    send: Optional[bool] = None     # None: back to the default (priority)


@app.put("/api/ai/talkgroups")
async def ai_talkgroup_set(body: AiTalkgroup):
    await asyncio.to_thread(store.set_ai_talkgroup, body.system[:200], body.tgid, body.send)
    summarizer.poke()
    return {"ok": True}


def _since(hours: float) -> Optional[float]:
    return time.time() - min(hours, 24 * 3650) * 3600 if hours > 0 else None


@app.get("/api/incidents")
async def incidents_list(system: Optional[str] = "@active", hours: float = 24, status: str = "",
                         view: str = "active", q: str = "", limit: int = 100, offset: int = 0,
                         kind: str = "", priority: str = "", tgid: Optional[int] = None,
                         sort: str = "recent"):
    """Incidents. hours=0: any time. view: a board column (open, saved,
    closed, dismissed), active (not dismissed) or all. q searches titles,
    summaries, notes, talkgroups and what was said in their calls. sort:
    recent, priority or calls."""
    st = status if status in ("open", "closed") else None
    v = view if view in store.INCIDENT_VIEWS else "active"
    sys_name = _call_system(system) if system else None      # "" = every system
    return await asyncio.to_thread(lambda: store.list_incidents(
        sys_name, _since(hours), st, limit, view=v, q=q, offset=offset,
        kind=kind or None, priority=priority if priority in ("low", "normal", "high") else None,
        tgid=tgid, sort=sort))


@app.get("/api/incidents/counts")
async def incidents_counts(system: Optional[str] = "@active", hours: float = 0, q: str = "",
                           kind: str = "", priority: str = "", tgid: Optional[int] = None,
                           new_since: Optional[float] = None):
    """How many incidents each board column holds, filtered like the list
    (hours limits the closed and dismissed columns only). new_since: also
    count incidents made after that time (the tab's badge)."""
    sys_name = _call_system(system) if system else None
    return await asyncio.to_thread(lambda: store.incident_counts(
        sys_name, since=_since(hours), q=q, kind=kind or None,
        priority=priority if priority in ("low", "normal", "high") else None, tgid=tgid,
        new_since=new_since))


@app.get("/api/incidents/facets")
async def incidents_facets(system: Optional[str] = "@active"):
    """Kinds and talkgroups in use, for the board's filter menus."""
    return await asyncio.to_thread(store.incident_facets, _call_system(system) if system else None)


class IncidentFilter(BaseModel):
    view: Literal["open", "saved", "closed", "dismissed"]
    system: Optional[str] = "@active"
    hours: float = 0
    q: str = ""
    kind: str = ""
    priority: str = ""
    tgid: Optional[int] = None


class IncidentBulk(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=500)
    filter: Optional[IncidentFilter] = None      # instead of ids: every incident a board column shows
    action: Literal["save", "unsave", "close", "reopen", "dismiss", "restore", "delete"]


@app.post("/api/incidents/bulk")
async def incidents_bulk(body: IncidentBulk):
    """One action on several incidents (the board's Select mode, Archive all)."""
    def ids() -> list[int]:
        if not body.filter:
            return body.ids
        f = body.filter
        out, offset = [], 0
        while True:
            rows = store.list_incidents(
                _call_system(f.system) if f.system else None,
                _since(f.hours) if f.view in ("closed", "dismissed") else None, None, 500,
                view=f.view, q=f.q, offset=offset, kind=f.kind or None,
                priority=f.priority if f.priority in ("low", "normal", "high") else None, tgid=f.tgid)
            out += [r["id"] for r in rows]
            if len(rows) < 500:
                return out
            offset += 500
    if not body.ids and not body.filter:
        raise HTTPException(422, "Which incidents?")
    fields = {
        "save": {"saved": 1}, "unsave": {"saved": 0},
        "close": {"status": "closed"}, "reopen": {"status": "open"},
        "dismiss": {"dismissed": time.time()}, "restore": {"dismissed": 0},
    }.get(body.action)

    def run() -> int:
        chosen = ids()
        if body.action == "delete":
            return store.delete_incidents(chosen)
        return store.bulk_update_incidents(chosen, **fields)
    return {"ok": True, "changed": await asyncio.to_thread(run)}


class IncidentMerge(BaseModel):
    into: int
    ids: list[int] = Field(..., min_length=1, max_length=100)


@app.post("/api/incidents/merge")
async def incidents_merge(body: IncidentMerge):
    """Fold other incidents (Claude split one event in two) into one."""
    if not await asyncio.to_thread(store.merge_incidents, body.into, body.ids):
        raise HTTPException(404, "Incident not found")
    return store.get_incident(body.into)


def _incident_or_404(incident_id: int) -> dict:
    inc = store.get_incident(incident_id)
    if not inc:
        raise HTTPException(404, "Incident not found")
    return inc


@app.get("/api/incidents/{incident_id}")
async def incident_get(incident_id: int):
    """An incident with its calls (oldest first), their transcripts and summaries."""
    def build():
        inc = _incident_or_404(incident_id)
        ids = store.incident_call_ids(incident_id)
        inc["calls"] = _with_transcripts(store.list_calls(ids=ids, sort="oldest", limit=500)) if ids else []
        return inc
    return await asyncio.to_thread(build)


class IncidentUpdate(BaseModel):
    title: Optional[str] = None
    summary: Optional[str] = None
    priority: Optional[Literal["low", "normal", "high"]] = None
    kind: Optional[Literal["fire", "medical", "police", "traffic", "rescue", "hazmat",
                           "weather", "service", "other"]] = None
    status: Optional[Literal["open", "closed"]] = None
    notes: Optional[str] = None          # yours; never sent to Claude
    saved: Optional[bool] = None        # keep it, and its calls, past retention
    dismissed: Optional[bool] = None    # hide it from the list (kept, can be restored)


@app.patch("/api/incidents/{incident_id}")
async def incident_update(incident_id: int, body: IncidentUpdate):
    _incident_or_404(incident_id)
    title = body.title.strip()[:200] if body.title is not None else None
    if title == "":
        raise HTTPException(400, "A title can't be empty")
    dismissed = None if body.dismissed is None else (time.time() if body.dismissed else 0)
    await asyncio.to_thread(lambda: store.update_incident(
                            incident_id, by_user=True, title=title,
                            summary=body.summary[:1000] if body.summary is not None else None,
                            priority=body.priority, kind=body.kind, status=body.status,
                            notes=body.notes[:4000] if body.notes is not None else None,
                            saved=None if body.saved is None else int(body.saved),
                            dismissed=dismissed))
    return store.get_incident(incident_id)


@app.delete("/api/incidents/{incident_id}/calls/{call_id}")
async def incident_drop_call(incident_id: int, call_id: int):
    """Take a call out of an incident (Claude put it in the wrong one)."""
    if not await asyncio.to_thread(store.unlink_call, incident_id, call_id):
        raise HTTPException(404, "That call isn't in this incident")
    return {"ok": True}


class CallMove(BaseModel):
    to: int


@app.post("/api/incidents/{incident_id}/calls/{call_id}/move")
async def incident_move_call(incident_id: int, call_id: int, body: CallMove):
    """Move a call to another incident (Claude put it in the wrong one)."""
    if not await asyncio.to_thread(store.move_call, incident_id, call_id, body.to):
        raise HTTPException(404, "That call or incident isn't there")
    return {"ok": True}


@app.delete("/api/incidents/{incident_id}")
async def incident_delete(incident_id: int):
    """Forget an incident (its calls stay)."""
    if not await asyncio.to_thread(store.delete_incident, incident_id):
        raise HTTPException(404, "Incident not found")
    return {"ok": True}


RELATED_WINDOW = 600     # seconds either side of a call for "related" calls


def _call_or_404(call_id: int) -> dict:
    call = store.get_call(call_id)
    if not call:
        raise HTTPException(404, "Call not found")
    return call


@app.get("/api/calls/{call_id}/copies")
def call_copies(call_id: int):
    """Every box's copy of a call, the one shown in the list first."""
    copies = store.call_copies(call_id)
    if not copies:
        raise HTTPException(404, "No such call")
    return {"copies": [{k: c.get(k) for k in ("id", "node_id", "quality", "duration", "started", "file",
                                               "size", "dup_of")} for c in copies]}


@app.get("/api/calls/{call_id}/related")
async def call_related(call_id: int, scope: Literal["tg", "all"] = "tg", n: int = 2):
    """A call with the calls just before and after it (within 10 minutes):
    on the same talkgroup, or on any talkgroup."""
    rows = await asyncio.to_thread(store.related_calls, call_id, n, scope == "tg", RELATED_WINDOW)
    if rows is None:
        raise HTTPException(404, "Call not found")
    rows = await asyncio.to_thread(_with_transcripts, rows)
    return {"scope": scope, "window": RELATED_WINDOW, "calls": rows}


@app.get("/api/calls/{call_id}/audio")
async def call_audio(call_id: int):
    path = call_log.path_of(_call_or_404(call_id))
    if not path or not path.exists():
        raise HTTPException(404, "No audio saved for this call")
    return FileResponse(path, media_type="audio/mpeg", filename=path.name)


class CallUpdate(BaseModel):
    keep: bool


@app.patch("/api/calls/{call_id}")
async def call_update(call_id: int, body: CallUpdate):
    if not store.set_call_keep(call_id, body.keep):
        raise HTTPException(404, "Call not found")
    return store.get_call(call_id)


@app.delete("/api/calls/{call_id}")
async def call_delete(call_id: int):
    if not await asyncio.to_thread(call_log.delete, call_id):
        raise HTTPException(404, "Call not found")
    return {"ok": True}


# ── Static web UI (must be last) ──────────────────────────────────────────────
# ── Node role: this box's link to Central (uplink.py) ─────────────────────────
class _UplinkPair(BaseModel):
    central_url: str = Field(min_length=8, max_length=300)
    code: str = Field(min_length=4, max_length=20)
    name: str = Field(min_length=1, max_length=60)


@app.get("/api/uplink")
def uplink_status():
    return uplink.status()


@app.post("/api/uplink/pair")
async def uplink_pair(body: _UplinkPair):
    if not uplink.enabled:
        raise HTTPException(409, "This box isn't a node. Set SQUELCH_ROLE=node in squelch.env first.")
    try:
        await uplink.pair(body.central_url, body.code.strip(), body.name.strip())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    return uplink.status()


@app.post("/api/uplink/unpair")
def uplink_unpair():
    uplink.unpair()
    return uplink.status()


app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="static")
