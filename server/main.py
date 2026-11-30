import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .receivers import router as receivers_router, regenerate_op25_config
from .audio import AudioHub
from .lists import KINDS, TalkgroupLists
from .watchdog import Actions, Watchdog, find_rtl_dongles

OP25_URL       = os.getenv("OP25_URL", "http://127.0.0.1:8080")
WEB_DIR        = Path(__file__).parent.parent / "web"
RECORDINGS_DIR = Path(__file__).parent.parent / "recordings"
LISTS_FILE     = Path(os.getenv("SQUELCH_LISTS_FILE",
                                str(Path(__file__).parent.parent / "config" / "lists.json")))

# Seconds of no upstream audio before the feed is considered stalled and reconnected.
STALL_TIMEOUT  = float(os.getenv("SQUELCH_STALL_TIMEOUT", "15"))
# Minimum seconds between repeated auto-lockout commands for the same talkgroup.
LOCKOUT_REPEAT = 3.0

ws_clients: list[WebSocket] = []

audio_hub = AudioHub(f"{OP25_URL}/feed", stall_timeout=STALL_TIMEOUT)
tg_lists  = TalkgroupLists(LISTS_FILE)

# Recording state (single active recording, fed from the shared audio hub)
_rec_task:  Optional[asyncio.Task] = None
_rec_file:  Optional[str]  = None
_rec_start: Optional[float] = None
_rec_lock   = asyncio.Lock()

# Most recent status seen by the poller, and auto-lockout bookkeeping
_last_tgid: Optional[int] = None
_last_lockout: tuple[Optional[int], float] = (None, 0.0)


async def _fetch_op25_status():
    """
    Status for the watchdog. Tries the REST-style /status.json first (the mock),
    then OP25's own http terminal, which takes a POSTed command list and
    answers with trunk_update / rx_update messages.
    """
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OP25_URL}/status.json", timeout=3.0)
            if r.status_code < 400:
                return r.json()
        except Exception:
            pass
        try:
            r = await client.post(f"{OP25_URL}/",
                                  json=[{"command": "update", "arg1": 0, "arg2": 0}],
                                  timeout=3.0)
            if r.status_code < 400:
                return r.json()
        except Exception:
            pass
    return None


async def _broadcast(payload: str):
    dead = []
    for ws in list(ws_clients):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in ws_clients:
            ws_clients.remove(ws)


async def _watchdog_changed(snapshot: dict):
    await _broadcast(json.dumps(snapshot))


watchdog = Watchdog(Actions(fetch_status=_fetch_op25_status), on_change=_watchdog_changed)


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = [
        asyncio.create_task(_poll_status()),
        asyncio.create_task(watchdog.run()),
    ]
    yield
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    await _stop_recording()
    await audio_hub.shutdown()


# TODO: add token auth middleware if ever exposed beyond a private Tailscale network
app = FastAPI(title="Squelch", lifespan=lifespan)
app.include_router(receivers_router)


def _status_tgid(status: dict) -> Optional[int]:
    tgid = status.get("tgid") or status.get("curr_tgid")
    try:
        tgid = int(tgid)
    except (TypeError, ValueError):
        return None
    return tgid or None


async def _op25_command(client: httpx.AsyncClient, path: str) -> None:
    await client.get(f"{OP25_URL}{path}", timeout=5.0)


async def _maybe_auto_lockout(client: httpx.AsyncClient, tgid: Optional[int]) -> None:
    """Tell OP25 to lock out the current call if its talkgroup is on our list."""
    global _last_lockout
    if not tgid or not tg_lists.has("lockout", tgid):
        return
    last_tgid, last_time = _last_lockout
    now = time.monotonic()
    if last_tgid == tgid and now - last_time < LOCKOUT_REPEAT:
        return
    _last_lockout = (tgid, now)
    try:
        await _op25_command(client, "/lockout")
    except Exception:
        pass


async def _poll_status():
    """
    Poll OP25 status every second. Pushes it to connected WebSocket clients and
    enforces the server-side lockout list, so auto-lockout works with no tab open.
    """
    global _last_tgid
    async with httpx.AsyncClient() as client:
        while True:
            if ws_clients or tg_lists.count("lockout"):
                status = None
                try:
                    r = await client.get(f"{OP25_URL}/status.json", timeout=2.0)
                    payload = r.text
                    status = r.json()
                except Exception:
                    payload = json.dumps({"error": "op25_unavailable"})

                if isinstance(status, dict):
                    _last_tgid = _status_tgid(status)
                    await _maybe_auto_lockout(client, _last_tgid)

                if ws_clients:
                    await _broadcast(payload)

            await asyncio.sleep(1)


# ── OP25 API proxy ────────────────────────────────────────────────────────────

@app.get("/api/status")
async def get_status():
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OP25_URL}/status.json", timeout=5.0)
            return r.json()
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


@app.get("/api/talkgroups")
async def get_talkgroups():
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OP25_URL}/talkgroups", timeout=5.0)
            return r.json()
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


@app.post("/api/hold")
async def hold_current():
    async with httpx.AsyncClient() as client:
        try:
            await client.get(f"{OP25_URL}/hold", timeout=5.0)
            return {"ok": True}
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


@app.post("/api/hold/{tgid}")
async def hold_talkgroup(tgid: int):
    async with httpx.AsyncClient() as client:
        try:
            await client.get(f"{OP25_URL}/hold?tgid={tgid}", timeout=5.0)
            return {"ok": True}
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


@app.post("/api/skip")
async def skip_call():
    async with httpx.AsyncClient() as client:
        try:
            await client.get(f"{OP25_URL}/skip", timeout=5.0)
            return {"ok": True}
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


@app.post("/api/lockout")
async def lockout_call():
    async with httpx.AsyncClient() as client:
        try:
            await client.get(f"{OP25_URL}/lockout", timeout=5.0)
            return {"ok": True}
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


@app.post("/api/scan")
async def resume_scan():
    async with httpx.AsyncClient() as client:
        try:
            await client.get(f"{OP25_URL}/scan", timeout=5.0)
            return {"ok": True}
        except Exception:
            raise HTTPException(503, detail="OP25 not available")


# ── Audio stream ──────────────────────────────────────────────────────────────

@app.get("/stream")
async def audio_stream():
    """
    Live MP3 stream (iOS Safari plays it natively). Every listener shares one
    upstream OP25 connection and one ffmpeg encoder; see server/audio.py.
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
    return json.dumps({"type": "lists", **tg_lists.snapshot()})


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise HTTPException(404, "Unknown list")


async def _lists_changed() -> dict:
    await _broadcast(_lists_message())
    return tg_lists.snapshot()


@app.get("/api/lists")
async def get_lists():
    return tg_lists.snapshot()


@app.put("/api/lists/{kind}/{tgid}")
async def list_add(kind: str, tgid: int, entry: ListEntry):
    _check_kind(kind)
    tg_lists.add(kind, tgid, entry.tag or "")
    if kind == "lockout" and tgid == _last_tgid:
        # Locked out the talkgroup that is on the air right now: act immediately.
        async with httpx.AsyncClient() as client:
            await _maybe_auto_lockout(client, tgid)
    return await _lists_changed()


@app.delete("/api/lists/{kind}/{tgid}")
async def list_remove(kind: str, tgid: int):
    _check_kind(kind)
    tg_lists.remove(kind, tgid)
    return await _lists_changed()


@app.delete("/api/lists/{kind}")
async def list_clear(kind: str):
    _check_kind(kind)
    tg_lists.clear(kind)
    return await _lists_changed()


@app.post("/api/lists/import")
async def list_import(data: ListImport):
    """Merge lists a browser kept in localStorage before they moved server-side."""
    tg_lists.merge("mute", data.mute)
    tg_lists.merge("lockout", data.lockout)
    return await _lists_changed()


# ── WebSocket ─────────────────────────────────────────────────────────────────

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    ws_clients.append(websocket)
    try:
        await websocket.send_text(_lists_message())
        # Send current status immediately on connect
        async with httpx.AsyncClient() as client:
            try:
                r = await client.get(f"{OP25_URL}/status.json", timeout=3.0)
                await websocket.send_text(r.text)
            except Exception:
                await websocket.send_text(json.dumps({"error": "op25_unavailable"}))
        await websocket.send_text(json.dumps(watchdog.snapshot()))

        while True:
            # Keep socket open; client sends pings
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if websocket in ws_clients:
            ws_clients.remove(websocket)


# ── RadioReference lookup ─────────────────────────────────────────────────────

RR_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
    "Accept": "text/html,application/xhtml+xml",
}

@app.get("/api/rr/lookup")
async def rr_lookup(url: str):
    """
    Fetch a RadioReference trunking system page and extract:
      - system name
      - NAC (hex)
      - WACN / System ID
      - control channel frequencies (MHz)
    """
    host = urlparse(url).hostname or ""
    if host != "radioreference.com" and not host.endswith(".radioreference.com"):
        raise HTTPException(400, "URL must be a radioreference.com link")

    async with httpx.AsyncClient(follow_redirects=True, headers=RR_HEADERS) as client:
        try:
            r = await client.get(url, timeout=15.0)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise HTTPException(502, f"RadioReference returned {e.response.status_code}")
        except Exception as e:
            raise HTTPException(502, f"Failed to fetch page: {e}")

    soup = BeautifulSoup(r.text, "lxml")

    # ── System name ───────────────────────────────────────────────────────────
    name = ""
    h1 = soup.find("h1")
    if h1:
        name = h1.get_text(strip=True)
    if not name:
        title = soup.find("title")
        if title:
            name = title.get_text(strip=True).split("|")[0].strip()

    # ── Scrape all table cells for known fields ────────────────────────────────
    nac = ""
    wacn = ""
    sysid = ""
    control_channels: list[str] = []

    # Frequencies: any cell that looks like NNN.NNNN MHz in the 806-869 band
    freq_pattern = re.compile(r'\b(7\d{2}|8[0-6]\d|86[0-9])\.\d{3,4}\b')

    for row in soup.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in row.find_all(["td", "th"])]
        if not cells:
            continue
        key = cells[0].lower()

        if "nac" in key and len(cells) > 1:
            m = re.search(r'0x[0-9a-fA-F]+|\b[0-9a-fA-F]{3,4}\b', cells[1])
            if m:
                nac = m.group(0)

        if "wacn" in key and len(cells) > 1:
            m = re.search(r'[0-9a-fA-F]+', cells[1])
            if m:
                wacn = m.group(0)

        if ("system id" in key or "sys id" in key) and len(cells) > 1:
            m = re.search(r'[0-9a-fA-F]+', cells[1])
            if m:
                sysid = m.group(0)

        # Control channel rows typically have "Control Channel" or "CC" in first cell
        if re.search(r'\bcc\b|control.?chan', key, re.I):
            for cell in cells[1:]:
                for m in freq_pattern.finditer(cell):
                    f = m.group(0)
                    if f not in control_channels:
                        control_channels.append(f)

    # Fallback: scrape every frequency on the page that looks like a CC range
    if not control_channels:
        for m in freq_pattern.finditer(r.text):
            f = m.group(0)
            if f not in control_channels:
                control_channels.append(f)
        # Limit fallback to first 20 to avoid pulling voice freqs
        control_channels = control_channels[:20]

    return {
        "name": name,
        "nac": nac,
        "wacn": wacn,
        "sysid": sysid,
        "control_channels": control_channels,
    }


# ── Save config to trunk.tsv ──────────────────────────────────────────────────

class TrunkConfig(BaseModel):
    name: str
    control_channels: list[str]
    nac: Optional[str] = "0"
    wacn: Optional[str] = "0"
    sysid: Optional[str] = "0"


def _sanitize_tsv(value: str) -> str:
    """Strip characters that would corrupt a TSV field."""
    return value.replace("\t", " ").replace("\r", "").replace("\n", " ").strip()


@app.post("/api/config")
async def save_config(cfg: TrunkConfig):
    tsv_path = Path(__file__).parent.parent / "config" / "trunk.tsv"
    tsv_path.parent.mkdir(exist_ok=True)

    # Convert NAC/WACN/SYSID to decimal for OP25.
    # Accepts "0x293" (explicit hex) or "659" (plain decimal).
    def to_dec(val: str) -> str:
        val = val.strip()
        if not val:
            return "0"
        try:
            if val.lower().startswith("0x"):
                return str(int(val, 16))
            return str(int(val, 10))
        except ValueError:
            return "0"

    nac_dec  = to_dec(cfg.nac)   if cfg.nac   else "0"
    wacn_dec = to_dec(cfg.wacn)  if cfg.wacn  else "0"
    sys_dec  = to_dec(cfg.sysid) if cfg.sysid else "0"

    # Sanitize all user-supplied strings before writing to TSV
    safe_name = _sanitize_tsv(cfg.name)
    safe_freqs = ",".join(_sanitize_tsv(f) for f in cfg.control_channels if f.strip())

    header = "Sys Name\tControl Channel List\tOffset\tNAC\tWACN\tSYSID\tSites File\tUnit Id File\tWhitelist\tBlacklist\tCenter Frequency"
    row    = f"{safe_name}\t{safe_freqs}\t0\t{nac_dec}\t{wacn_dec}\t{sys_dec}"

    tsv_path.write_text(f"{header}\n{row}\n")
    # Keep the multi_rx config (config/op25.json) in step with trunk.tsv
    op25_err = regenerate_op25_config()
    return {"ok": True, "path": str(tsv_path), "op25_config_error": op25_err}


# ── Service status & control ──────────────────────────────────────────────────

_KNOWN_SERVICES = ("op25", "op25-web")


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
    op25_api = False
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{OP25_URL}/status.json", timeout=2.0)
            op25_api = r.status_code < 400
        except Exception:
            pass

    # RTL-SDR on the USB bus? (read from sysfs; no lsusb needed)
    rtlsdr = bool(find_rtl_dongles())

    return {
        "services": svc_statuses,
        "op25_api": op25_api,
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "audio": audio_hub.status(),
        "rtlsdr": rtlsdr,
        "watchdog": watchdog.snapshot(),
        "recording": _rec_file is not None,
        "recording_file": _rec_file,
        "recording_duration": int(time.time() - _rec_start) if _rec_start else 0,
    }


@app.post("/api/services/{name}/restart")
async def restart_service(name: str):
    if name not in _KNOWN_SERVICES:
        raise HTTPException(400, "Unknown service")
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None,
            lambda: subprocess.run(
                ["sudo", "systemctl", "restart", name],
                capture_output=True, text=True, timeout=15,
            ),
        )
        return {"ok": result.returncode == 0, "output": result.stderr.strip()}
    except Exception as e:
        raise HTTPException(500, str(e))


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

async def _record_to(filepath: Path, queue: asyncio.Queue) -> None:
    try:
        with open(filepath, "wb") as f:
            while True:
                f.write(await queue.get())
    finally:
        audio_hub.unsubscribe(queue)


async def _stop_recording() -> Optional[str]:
    global _rec_task, _rec_file, _rec_start
    async with _rec_lock:
        task, saved = _rec_task, _rec_file
        _rec_task = _rec_file = _rec_start = None
    if task:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    return saved


@app.post("/api/record/start")
async def record_start():
    global _rec_task, _rec_file, _rec_start
    async with _rec_lock:
        if _rec_task is not None:
            raise HTTPException(400, "Already recording")

        RECORDINGS_DIR.mkdir(exist_ok=True)
        ts       = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"squelch_{ts}.mp3"
        filepath = RECORDINGS_DIR / filename

        _rec_task  = asyncio.create_task(_record_to(filepath, audio_hub.subscribe()))
        _rec_file  = filename
        _rec_start = time.time()

    return {"ok": True, "file": filename}


@app.post("/api/record/stop")
async def record_stop():
    if _rec_task is None:
        raise HTTPException(400, "Not recording")
    saved = await _stop_recording()
    return {"ok": True, "file": saved}


@app.get("/api/record/list")
async def record_list():
    RECORDINGS_DIR.mkdir(exist_ok=True)
    files = sorted(
        RECORDINGS_DIR.glob("*.mp3"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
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


# ── Static web UI (must be last) ──────────────────────────────────────────────
app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="static")
