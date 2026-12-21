"""
Analog (conventional) receiver for Squelch.

Tunes one RTL-SDR with `rtl_fm`, encodes its PCM output to MP3 with ffmpeg,
and fans the MP3 bytes out to every browser listening on /stream/analog.

Pipeline:  rtl_fm (s16le mono) ─► pump ─► ffmpeg (mp3) ─► fan-out ─► browsers

Dongle sharing
--------------
rtl_fm needs exclusive use of a dongle. Two set-ups are supported, chosen in
config/analog.json (editable from the Analog tab):

* share_with_op25 = true  (single-dongle box)
    Starting analog stops the `op25` service to free the dongle, and stopping
    analog starts it again. P25 is offline while you listen to analog.
* share_with_op25 = false (dedicated dongle)
    `device` names a dongle OP25 does not use (index or serial, e.g. "2" or
    "00000003"). P25 keeps running; analog runs alongside it.

Retuning restarts the pipeline but keeps listeners attached, so the browser
stream does not drop when you change frequency.

Idle timeout
------------
Nobody may be left to tap STOP (iPad locked, Safari closed), and with
share_with_op25 that would leave P25 off for good. So analog stops itself,
and hands the dongle back to OP25, IDLE_TIMEOUT seconds (default 60,
SQUELCH_ANALOG_IDLE) after the last listener leaves, or after a tune that
nobody starts listening to.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from array import array
from collections import deque
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from .paths import ANALOG_JSON as CONFIG_PATH, ANALOG_MARKER as PAUSE_MARKER
# PAUSE_MARKER exists only while analog has stopped OP25 to borrow its dongle.
# Anything that auto-restarts OP25 (watchdogs) leaves it alone while present.
RTL_FM_BIN  = os.getenv("RTL_FM_BIN", "rtl_fm")
RTL_TEST_BIN = os.getenv("RTL_TEST_BIN", "rtl_test")
OP25_SERVICE = "op25"

# mode -> (rtl_fm args, output sample rate, mp3 bitrate)
MODES: dict[str, tuple[list[str], int, str]] = {
    "nbfm": (["-M", "fm", "-s", "12k"],                 12000, "48k"),
    "am":   (["-M", "am", "-s", "12k", "-E", "dc"],     12000, "48k"),
    "wfm":  (["-M", "wbfm"],                            32000, "96k"),
    "usb":  (["-M", "usb", "-s", "12k", "-E", "dc"],    12000, "48k"),
    "lsb":  (["-M", "lsb", "-s", "12k", "-E", "dc"],    12000, "48k"),
}

try:
    IDLE_TIMEOUT = float(os.getenv("SQUELCH_ANALOG_IDLE", "60"))
except ValueError:
    IDLE_TIMEOUT = 60.0

FREQ_MIN_MHZ = 24.0     # R820T/R860 tuner range
FREQ_MAX_MHZ = 1766.0
SILENCE_GAP  = 0.25     # seconds without PCM before we feed silence to ffmpeg


# ── Persistence ───────────────────────────────────────────────────────────────

DEFAULT_CONFIG = {
    "settings": {"device": "0", "share_with_op25": True, "ppm": 0},
    "presets": [],
}


def _load() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    settings = data.get("settings", {})
    if isinstance(settings, dict):
        cfg["settings"].update(settings)
    presets = data.get("presets", [])
    cfg["presets"] = [p for p in presets if isinstance(p, dict)] if isinstance(presets, list) else []
    return cfg


def check_shape(raw) -> None:
    """Raise ValueError unless `raw` looks like an analog.json (used by restore)."""
    if not isinstance(raw, dict):
        raise ValueError("analog.json must be an object")
    if not isinstance(raw.get("settings", {}), dict):
        raise ValueError("analog.json: settings must be an object")
    presets = raw.get("presets", [])
    if not isinstance(presets, list) or not all(isinstance(p, dict) for p in presets):
        raise ValueError("analog.json: presets must be a list of objects")


def _save(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(CONFIG_PATH)


def _op25_serials() -> Optional[list[str]]:
    """Serials OP25 owns, from the dual-SDR config. None if unknown.
    An empty serial means OP25 opens the first dongle (index 0)."""
    try:
        from .op25_config import owned_serials
        return list(owned_serials())
    except Exception:
        pass
    try:
        sdr = json.loads((CONFIG_PATH.parent / "sdr.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    owned = [sdr.get("control", {}).get("serial", "")]
    if sdr.get("mode") == "dual":
        owned.append(sdr.get("voice", {}).get("serial", ""))
    return owned


def collides_with_op25(device: str) -> Optional[bool]:
    owned = _op25_serials()
    if owned is None:
        return None
    return any(device == s or (s == "" and device == "0") for s in owned)


# ── Models ────────────────────────────────────────────────────────────────────

class TuneRequest(BaseModel):
    freq_mhz: float
    mode: str = "nbfm"
    squelch: int = Field(0, ge=0, le=1000)
    gain: Optional[float] = Field(None, ge=0, le=60)   # None = auto

    @field_validator("freq_mhz")
    @classmethod
    def _freq(cls, v):
        if not FREQ_MIN_MHZ <= v <= FREQ_MAX_MHZ:
            raise ValueError(f"frequency must be {FREQ_MIN_MHZ:g}–{FREQ_MAX_MHZ:g} MHz")
        return round(v, 6)

    @field_validator("mode")
    @classmethod
    def _mode(cls, v):
        v = v.lower()
        if v not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        return v


class Preset(TuneRequest):
    name: str = Field(..., min_length=1, max_length=60)
    group: str = Field("", max_length=40)


class Settings(BaseModel):
    device: str = Field("0", min_length=1, max_length=32)
    share_with_op25: bool = True
    ppm: int = Field(0, ge=-200, le=200)

    @field_validator("device")
    @classmethod
    def _device(cls, v):
        v = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", v):
            raise ValueError("device must be an index or serial number")
        return v


# ── Tuner ─────────────────────────────────────────────────────────────────────

async def _systemctl(action: str) -> bool:
    """Start/stop the OP25 service. Returns True on success."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "systemctl", action, OP25_SERVICE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return await asyncio.wait_for(proc.wait(), timeout=20) == 0
    except Exception:
        return False


class AnalogTuner:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.listeners: set[asyncio.Queue] = set()
        self.rtl: Optional[asyncio.subprocess.Process] = None
        self.enc: Optional[asyncio.subprocess.Process] = None
        self.tasks: list[asyncio.Task] = []
        self.tuned: Optional[TuneRequest] = None
        self.op25_paused = False
        self.error: Optional[str] = None
        self.level = 0.0          # 0..1 RMS of last audio block
        self.last_audio = 0.0     # time.time() of last non-silent block
        self.stderr_tail: deque[str] = deque(maxlen=20)
        # Recent MP3 bytes, replayed to a new listener so the browser has
        # enough to start decoding at once instead of buffering for seconds.
        self.backlog: deque[bytes] = deque()
        self.backlog_bytes = 0
        self.backlog_max = 8000
        self.device = "0"
        self.pause_failed = False
        self.idle_timeout = IDLE_TIMEOUT
        self._idle_handle: Optional[asyncio.TimerHandle] = None
        self.stopped_idle = False   # last stop was the idle timeout (shown in the UI)

    @property
    def running(self) -> bool:
        return self.rtl is not None and self.rtl.returncode is None

    def status(self) -> dict:
        t = self.tuned
        return {
            "running":     self.running,
            "freq_mhz":    t.freq_mhz if t else None,
            "mode":        t.mode if t else None,
            "squelch":     t.squelch if t else None,
            "gain":        t.gain if t else None,
            "device":      self.device,
            "op25_paused": self.op25_paused,
            "listeners":   len(self.listeners),
            "level":       round(self.level, 3),
            "signal":      self.running and (time.time() - self.last_audio) < 0.6,
            "error":       self.error,
            "stopped_idle": self.stopped_idle,
            "idle_timeout": self.idle_timeout,
        }

    # ── listeners and the idle timeout ────────────────────────────────────────

    def add_listener(self, q: asyncio.Queue) -> None:
        self.listeners.add(q)
        self._cancel_idle()

    def remove_listener(self, q: asyncio.Queue) -> None:
        self.listeners.discard(q)
        if not self.listeners:
            self._arm_idle()

    def _cancel_idle(self) -> None:
        if self._idle_handle:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _arm_idle(self) -> None:
        self._cancel_idle()
        if self.tuned is None or self.idle_timeout <= 0:
            return
        loop = asyncio.get_running_loop()
        self._idle_handle = loop.call_later(self.idle_timeout, self._idle_fired)

    def _idle_fired(self) -> None:
        self._idle_handle = None
        if not self.listeners and self.tuned is not None:
            asyncio.create_task(self._stop_idle())

    async def _stop_idle(self) -> None:
        if self.listeners or self.tuned is None:
            return
        await self.stop()
        self.stopped_idle = True

    # ── lifecycle ─────────────────────────────────────────────────────────────

    async def tune(self, req: TuneRequest, settings: dict) -> None:
        async with self.lock:
            await self._teardown()
            self.error = None
            self.stderr_tail.clear()
            self.device = settings["device"]
            self.pause_failed = False
            self.stopped_idle = False

            if settings["share_with_op25"] and not self.op25_paused:
                # Marker first, so a watchdog never sees OP25 stopped without it.
                PAUSE_MARKER.parent.mkdir(exist_ok=True)
                PAUSE_MARKER.write_text(str(os.getpid()))
                if await _systemctl("stop"):
                    self.op25_paused = True
                    await asyncio.sleep(1.0)   # let libusb release the dongle
                else:
                    PAUSE_MARKER.unlink(missing_ok=True)
                    self.pause_failed = True
            elif not settings["share_with_op25"]:
                await self._restore_op25()      # sharing was just turned off

            demod, rate, bitrate = MODES[req.mode]
            rtl_cmd = [RTL_FM_BIN, "-d", settings["device"],
                       "-f", f"{int(round(req.freq_mhz * 1e6))}", *demod]
            if req.gain is not None:
                rtl_cmd += ["-g", f"{req.gain:g}"]
            if settings.get("ppm"):
                rtl_cmd += ["-p", str(settings["ppm"])]
            if req.squelch:
                rtl_cmd += ["-l", str(req.squelch)]
            rtl_cmd.append("-")

            try:
                self.rtl = await asyncio.create_subprocess_exec(
                    *rtl_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError:
                self.error = "rtl_fm not found — install the rtl-sdr package"
                await self._restore_op25()
                raise HTTPException(500, self.error)

            self.enc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-loglevel", "quiet",
                "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0",
                "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
                "-f", "mp3", "-ar", "22050", "-b:a", bitrate,   # fixed rate: retunes splice cleanly
                "-id3v2_version", "0", "-write_xing", "0", "-flush_packets", "1",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self.tuned = req
            self.backlog_max = int(bitrate.rstrip("k")) * 1000 // 8 * 3   # ~3 s
            rtl = self.rtl
            self.tasks = [
                asyncio.create_task(self._pump_pcm(self.rtl, self.enc, rate)),
                asyncio.create_task(self._pump_mp3(self.enc)),
                asyncio.create_task(self._drain_stderr(self.rtl)),
            ]

        # Surface immediate failures (device busy, bad serial) to the caller.
        await asyncio.sleep(0.8)
        if rtl.returncode is not None:
            await asyncio.sleep(0.1)          # let _pump_pcm record the reason
            raise HTTPException(409, self.error or "rtl_fm exited")
        if not self.listeners and self.rtl is rtl:
            self._arm_idle()    # tuned, but nobody has opened the stream yet

    async def stop(self) -> None:
        self._cancel_idle()
        async with self.lock:
            self.stopped_idle = False
            await self._teardown()
            self.tuned = None
            await self._restore_op25()
            self._end_listeners()

    def _end_listeners(self) -> None:
        for q in list(self.listeners):
            while q.full():
                q.get_nowait()
            q.put_nowait(None)

    async def _restore_op25(self) -> None:
        if self.op25_paused:
            from . import handback
            from .paths import RADIOS_MARKER
            # Released meanwhile: OP25 stays off. Otherwise the pause is over
            # either way: the handback marker tells the watchdog OP25 is down
            # by accident and should come back.
            if not RADIOS_MARKER.exists() and not await handback.start_op25(_systemctl, "analog"):
                self.error = handback.FAILED_MESSAGE
            PAUSE_MARKER.unlink(missing_ok=True)
            self.op25_paused = False

    async def _teardown(self) -> None:
        for t in self.tasks:
            t.cancel()
        # rtl_fm gets a clean SIGTERM so it releases the dongle; the encoder
        # has nothing worth flushing, so it is simply killed.
        if self.rtl and self.rtl.returncode is None:
            try:
                self.rtl.terminate()
                await asyncio.wait_for(self.rtl.wait(), timeout=3)
            except ProcessLookupError:
                pass
            except asyncio.TimeoutError:
                self.rtl.kill()
                await self.rtl.wait()
        if self.enc and self.enc.returncode is None:
            try:
                self.enc.kill()
                await self.enc.wait()
            except ProcessLookupError:
                pass
        self.tasks, self.rtl, self.enc = [], None, None
        self.level = 0.0
        self.backlog.clear()
        self.backlog_bytes = 0

    # ── pumps ─────────────────────────────────────────────────────────────────

    async def _pump_pcm(self, rtl, enc, rate: int) -> None:
        """Copy PCM from rtl_fm to ffmpeg; pad gaps (squelch closed) with silence
        so the browser stream keeps flowing."""
        silence = bytes(int(rate * SILENCE_GAP) * 2)
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(rtl.stdout.read(4096), SILENCE_GAP)
                except asyncio.TimeoutError:
                    self.level = 0.0
                    enc.stdin.write(silence)
                    await enc.stdin.drain()
                    continue
                if not chunk:
                    break
                if len(chunk) % 2:
                    chunk = chunk[:-1]
                samples = array("h", chunk)
                if samples:
                    rms = (sum(s * s for s in samples[::8]) / len(samples[::8])) ** 0.5
                    self.level = min(1.0, rms / 8000)
                    if rms > 300:
                        self.last_audio = time.time()
                enc.stdin.write(chunk)
                await enc.stdin.drain()
        except (asyncio.CancelledError, BrokenPipeError, ConnectionResetError):
            return
        # rtl_fm exited on its own — record why and give the dongle back.
        await rtl.wait()
        self.error = self._explain_exit()
        asyncio.create_task(self._on_crash(rtl))

    async def _on_crash(self, rtl) -> None:
        async with self.lock:
            if self.rtl is not rtl:      # already retuned/stopped
                return
            await self._teardown()
            await self._restore_op25()
        self._end_listeners()

    def _explain_exit(self) -> str:
        tail = "\n".join(self.stderr_tail)
        if ("usb_claim_interface" in tail or "Failed to open" in tail) and self.pause_failed:
            return ("Couldn't pause OP25 to free the dongle. Re-run install.sh so "
                    "the web service may stop/start op25, or use a spare dongle.")
        if "usb_claim_interface" in tail or "Failed to open" in tail:
            return ("Dongle busy or missing. If OP25 is using it, turn on "
                    "'Pause P25 while listening' or pick another device.")
        if "No supported devices" in tail:
            return "No RTL-SDR found"
        last = [l for l in self.stderr_tail if l.strip()]
        return f"rtl_fm stopped: {last[-1] if last else 'unknown error'}"

    async def _pump_mp3(self, enc) -> None:
        try:
            while True:
                chunk = await enc.stdout.read(4096)
                if not chunk:
                    return
                self.backlog.append(chunk)
                self.backlog_bytes += len(chunk)
                while self.backlog_bytes > self.backlog_max and len(self.backlog) > 1:
                    self.backlog_bytes -= len(self.backlog.popleft())
                for q in list(self.listeners):
                    if q.full():
                        try:
                            q.get_nowait()     # drop oldest for slow clients
                        except asyncio.QueueEmpty:
                            pass
                    q.put_nowait(chunk)
        except asyncio.CancelledError:
            return

    async def _drain_stderr(self, rtl) -> None:
        try:
            while True:
                line = await rtl.stderr.readline()
                if not line:
                    return
                self.stderr_tail.append(line.decode(errors="replace").rstrip())
        except asyncio.CancelledError:
            return


tuner = AnalogTuner()
router = APIRouter()


async def recover_after_crash() -> None:
    """If the web server died while analog had borrowed OP25's dongle, the
    marker is still there and OP25 is still stopped. Hand it back."""
    if PAUSE_MARKER.exists():
        from . import handback
        await handback.start_op25(_systemctl, "analog (after a restart)")
        PAUSE_MARKER.unlink(missing_ok=True)


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/api/analog/status")
async def analog_status():
    return tuner.status()


@router.post("/api/analog/tune")
async def analog_tune(req: TuneRequest):
    from . import learn_mode
    if learn_mode.LEARN_MARKER.exists():
        raise HTTPException(409, "Learn mode is using the dongles. Stop it first.")
    from .paths import RADIOS_MARKER
    if RADIOS_MARKER.exists():
        raise HTTPException(409, "The radios are released. Turn them back on first (Status → Radios).")
    settings = _load()["settings"]
    if not settings["share_with_op25"] and collides_with_op25(settings["device"]):
        raise HTTPException(409, f"Device {settings['device']} is in use by OP25. "
                                 "Pick another dongle or turn on 'Pause P25 while listening'.")
    await tuner.tune(req, settings)
    return tuner.status()


@router.post("/api/analog/stop")
async def analog_stop():
    await tuner.stop()
    return tuner.status()


@router.get("/stream/analog")
async def analog_stream():
    # The UI starts playback in the same tap that tunes (iOS needs a user
    # gesture), so give a tune that is still starting a few seconds.
    for _ in range(40):
        if tuner.running:
            break
        await asyncio.sleep(0.25)
    else:
        raise HTTPException(409, "Analog receiver is not tuned")
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    primer = b"".join(tuner.backlog)
    tuner.add_listener(q)

    async def gen():
        try:
            if primer:
                yield primer
            while True:
                chunk = await q.get()
                if chunk is None:
                    return
                yield chunk
        finally:
            tuner.remove_listener(q)

    return StreamingResponse(gen(), media_type="audio/mpeg", headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "X-Content-Type-Options": "nosniff",
    })


def _settings_view(settings: dict) -> dict:
    return {**settings, "collides_with_op25": collides_with_op25(settings["device"])}


@router.get("/api/analog/settings")
async def get_settings():
    return _settings_view(_load()["settings"])


@router.put("/api/analog/settings")
async def put_settings(s: Settings):
    cfg = _load()
    cfg["settings"] = s.model_dump()
    _save(cfg)
    return _settings_view(cfg["settings"])


@router.get("/api/analog/devices")
async def list_devices():
    """Best-effort RTL-SDR list via `rtl_test -d 9999` (lists, then fails
    without claiming any dongle)."""
    if not shutil.which(RTL_TEST_BIN):
        return []
    loop = asyncio.get_running_loop()
    try:
        r = await loop.run_in_executor(None, lambda: subprocess.run(
            [RTL_TEST_BIN, "-d", "9999"], capture_output=True, text=True, timeout=5))
    except Exception:
        return []
    out = []
    for m in re.finditer(r"^\s*(\d+):\s+(.*?),\s*(.*?),\s*SN:\s*(\S+)", r.stderr + r.stdout, re.M):
        out.append({"index": m.group(1), "vendor": m.group(2),
                    "product": m.group(3), "serial": m.group(4)})
    return out


@router.get("/api/analog/presets")
async def list_presets():
    return _load()["presets"]


@router.post("/api/analog/presets")
async def add_preset(p: Preset):
    cfg = _load()
    item = {"id": uuid.uuid4().hex[:8], **p.model_dump()}
    cfg["presets"].append(item)
    _save(cfg)
    return item


@router.put("/api/analog/presets/{pid}")
async def update_preset(pid: str, p: Preset):
    cfg = _load()
    for i, item in enumerate(cfg["presets"]):
        if item["id"] == pid:
            cfg["presets"][i] = {"id": pid, **p.model_dump()}
            _save(cfg)
            return cfg["presets"][i]
    raise HTTPException(404, "Preset not found")


@router.delete("/api/analog/presets/{pid}")
async def delete_preset(pid: str):
    cfg = _load()
    before = len(cfg["presets"])
    cfg["presets"] = [p for p in cfg["presets"] if p["id"] != pid]
    if len(cfg["presets"]) == before:
        raise HTTPException(404, "Preset not found")
    _save(cfg)
    return {"ok": True}
