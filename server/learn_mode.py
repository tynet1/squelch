"""
Learn mode: take the dongles off OP25 to find P25 systems and sites you
haven't set up.

It is an exclusive mode, like analog listening with a shared dongle:
starting it stops op25.service (after writing config/.learn_active, so the
watchdog shows "paused" instead of fighting it), and when it ends, by Stop,
the time limit, finishing, or an error, OP25 is started again on the saved
system. If the web server dies mid-learn, recover_after_crash() at the next
start sees the marker and gives OP25 back.

The work itself is done by an engine (learn_engine.py: sweep with
rtl_power, check candidates with OP25, harvest what it decodes). This module
owns only the takeover, the time limit and the status everyone sees.

Dongles: the ones OP25 owns in config/sdr.json. With two ("dual"), one
sweeps while the other checks candidates; with one, the stages take turns.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .paths import ANALOG_MARKER, LEARN_MARKER, RADIOS_MARKER

log = logging.getLogger("squelch.learn")

OP25_SERVICE = "op25"

# P25 bands (downlink, MHz) learn mode can sweep. 700 and 800 hold most
# P25 trunked systems in the US, so they are checked by default.
BANDS: dict[str, dict] = {
    "700": {"label": "700 MHz", "lo": 769.0, "hi": 775.0, "default": True},
    "800": {"label": "800 MHz", "lo": 851.0, "hi": 869.0, "default": True},
    "uhf": {"label": "UHF 450-470", "lo": 450.0, "hi": 470.0, "default": False},
    "vhf": {"label": "VHF 150-174", "lo": 150.0, "hi": 174.0, "default": False},
}

DEFAULT_MINUTES = 30
MAX_MINUTES = 240
LAST_RUN_KEY = "learn_last_run"
SECONDS_PER_MINUTE = 60          # tests shrink this


async def _systemctl(action: str) -> bool:
    if os.getenv("SQUELCH_LEARN_FAKE_SYSTEMCTL") == "1":
        return True          # development against the mock: there is no op25.service
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "systemctl", action, OP25_SERVICE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return await asyncio.wait_for(proc.wait(), timeout=30) == 0
    except Exception:
        return False


def learn_dongles() -> list[dict]:
    """The dongles learn mode may use: OP25's, control first. [{serial, ppm, gain}]"""
    from . import op25_config
    try:
        sdr = op25_config.load_sdr()
    except Exception:
        sdr = op25_config.normalize_sdr(None)
    roles = ["control"] + (["voice"] if sdr["mode"] == "dual" else [])
    return [{"role": r, "serial": sdr[r]["serial"], "ppm": sdr[r]["ppm"], "gain": sdr[r]["gain"]}
            for r in roles]


class LearnError(RuntimeError):
    pass


class LearnAbort(RuntimeError):
    """Raised by the engine to end a run that can't do anything useful
    (e.g. its OP25 can't start); the message says why."""


@dataclass
class LearnRun:
    """One learn mode run, as the UI sees it. Engines update it in place and
    call changed() so the status goes out."""
    id: str
    bands: list[str]
    minutes: int
    started: float
    deadline: float
    dongles: list[dict]
    stage: str = "starting"          # starting | sweeping | checking | tracking | listening | done
    message: str = ""
    # Per band: {"done": 0..1, "passes": n}
    sweep: dict = field(default_factory=dict)
    # [{"freq_mhz", "power_db", "duty", "verdict", "lsys_id", "detail"}]
    candidates: list[dict] = field(default_factory=list)
    # learned system ids found this run
    systems: list[int] = field(default_factory=list)
    notify: Optional[Callable[[], None]] = None

    def changed(self) -> None:
        if self.notify:
            self.notify()

    def view(self) -> dict:
        return {
            "id": self.id, "bands": self.bands, "minutes": self.minutes,
            "started": self.started, "deadline": self.deadline,
            "seconds_left": max(0, round(self.deadline - time.time())),
            "dongles": [d.get("serial") or "rtl=0" for d in self.dongles],
            "stage": self.stage, "message": self.message, "sweep": self.sweep,
            "candidates": self.candidates[:200], "systems": self.systems,
        }


def summarize_cut_short(cands: list[dict], reason: str) -> str:
    """The result line for a run that the time limit or Stop ended before the
    engine could write its own summary."""
    def n(count: int, word: str) -> str:
        return f"{count} {word}{'s' if count != 1 else ''}"
    why = "Stopped at the time limit" if reason == "time limit" else "Stopped"
    if not cands:
        return f"{why} before the sweep found any always-on carriers."
    checked = [c for c in cands if c.get("verdict") and c.get("verdict") != "error"]
    if not checked:
        return f"{why} before any checks: the sweep found {n(len(cands), 'always-on carrier')}."
    count = {v: sum(1 for c in checked if c.get("verdict") == v) for v in ("p25_cc", "smartnet_cc", "voice")}
    found = [n(count["p25_cc"], "P25 control channel")]
    if count["smartnet_cc"]:
        found.append(n(count["smartnet_cc"], "SmartNet control channel"))
    if count["voice"]:
        found.append(n(count["voice"], "voice channel") + " of found systems")
    return f"{why}: checked {len(checked)} of {n(len(cands), 'candidate')}, found " + ", ".join(found) + "."


Engine = Callable[[LearnRun], Awaitable[None]]


async def idle_engine(run: LearnRun) -> None:
    """Stand-in until the sweeper exists: holds the dongles until stopped."""
    run.stage = "waiting"
    run.message = "The sweeper isn't installed yet. Stop learn mode to give the dongles back to OP25."
    run.changed()
    await asyncio.Event().wait()


class LearnMode:
    def __init__(self, store, engine: Optional[Engine] = None,
                 on_change: Optional[Callable[[dict], Awaitable[None]]] = None,
                 analog_busy: Optional[Callable[[], bool]] = None,
                 preflight: Optional[Callable[[], Optional[str]]] = None):
        self.store = store
        self.engine = engine or idle_engine
        self.on_change = on_change
        self.analog_busy = analog_busy or (lambda: ANALOG_MARKER.exists())
        self.preflight = preflight      # returns why a run can't start, or None
        self.run: Optional[LearnRun] = None
        self.task: Optional[asyncio.Task] = None
        self.lock = asyncio.Lock()
        self.op25_stopped = False
        self.give_back_error: Optional[str] = None   # OP25 would not start again

    @property
    def active(self) -> bool:
        return self.run is not None

    def last_run(self) -> Optional[dict]:
        raw = self.store.get_setting(LAST_RUN_KEY)
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def status(self) -> dict:
        return {
            "type": "learn",
            "active": self.active,
            "run": self.run.view() if self.run else None,
            "last": self.last_run(),
            "bands": [{"id": k, **v} for k, v in BANDS.items()],
            "default_minutes": DEFAULT_MINUTES,
            "max_minutes": MAX_MINUTES,
            "dongles": len(learn_dongles()),
            "op25_error": self.give_back_error,
        }

    def _notify(self) -> None:
        if self.on_change:
            try:
                asyncio.get_running_loop().create_task(self.on_change(self.status()))
            except RuntimeError:
                pass

    async def start(self, bands: list[str], minutes: int) -> dict:
        bands = [b for b in dict.fromkeys(bands) if b in BANDS]
        if not bands:
            raise LearnError("Pick at least one band")
        if not 1 <= minutes <= MAX_MINUTES:
            raise LearnError(f"The time limit must be 1 to {MAX_MINUTES} minutes")
        async with self.lock:
            if self.active:
                raise LearnError("Learn mode is already running")
            if RADIOS_MARKER.exists():
                raise LearnError("The radios are released. Turn them back on first (Status → Radios).")
            if self.analog_busy():
                raise LearnError("Stop analog listening first: it is using a dongle")
            problem = self.preflight() if self.preflight else None
            if problem:
                raise LearnError(problem)
            now = time.time()
            run = LearnRun(id=time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4], bands=bands,
                           minutes=minutes, started=now, deadline=now + minutes * SECONDS_PER_MINUTE,
                           dongles=learn_dongles(), notify=self._notify)
            # Marker first, so the watchdog never sees OP25 stopped without it.
            LEARN_MARKER.parent.mkdir(parents=True, exist_ok=True)
            LEARN_MARKER.write_text(json.dumps({"pid": os.getpid(), "run": run.id}))
            if not await _systemctl("stop"):
                LEARN_MARKER.unlink(missing_ok=True)
                raise LearnError("Couldn't stop OP25 to free the dongles (sudo systemctl stop op25 failed)")
            self.op25_stopped = True
            self.give_back_error = None
            await asyncio.sleep(1.0)      # let libusb release the dongles
            self.run = run
            self.task = asyncio.create_task(self._supervise(run))
        self._notify()
        return self.status()

    async def stop(self, reason: str = "stopped") -> dict:
        task = self.task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.run is not None:      # cancelled before _supervise could finish
            await self._finish(self.run, reason)
        return self.status()

    async def _supervise(self, run: LearnRun) -> None:
        reason = "finished"
        try:
            await asyncio.wait_for(self.engine(run), timeout=max(1.0, run.deadline - time.time()))
        except asyncio.TimeoutError:
            reason = "time limit"
        except asyncio.CancelledError:
            reason = "stopped"
            await self._finish(run, reason)
            raise
        except LearnAbort as e:
            log.warning("learn mode stopped: %s", e)
            reason = "OP25 couldn't start"
            run.message = str(e)
        except Exception as e:
            log.exception("learn mode engine")
            reason = f"error: {e}"
        await self._finish(run, reason)

    async def _finish(self, run: LearnRun, reason: str) -> None:
        async with self.lock:
            if self.run is not run:
                return
            if reason in ("time limit", "stopped"):
                # The engine was cut off mid-step: replace its in-progress line
                # ("Checking 773.3875 MHz with OP25.") with what the run found.
                run.message = summarize_cut_short(run.candidates, reason)
            run.stage = "done"
            summary = {
                "id": run.id, "bands": run.bands, "started": run.started, "ended": time.time(),
                "reason": reason, "message": run.message, "candidates": len(run.candidates),
                "control_channels": sum(1 for c in run.candidates if c.get("verdict") == "p25_cc"),
                "smartnet": sum(1 for c in run.candidates if c.get("verdict") == "smartnet_cc"),
                "systems": run.systems,
            }
            try:
                self.store.set_setting(LAST_RUN_KEY, json.dumps(summary))
            except Exception:
                log.exception("learn mode: saving the run summary")
            self.run = None
            self.task = None
            await self._give_back()
        self._notify()

    async def _give_back(self) -> None:
        """Start OP25 again (on the saved system), then drop the marker."""
        if self.op25_stopped:
            from . import handback
            if RADIOS_MARKER.exists():
                pass                      # released meanwhile: OP25 stays off
            elif not await handback.start_op25(_systemctl, "learn mode"):
                self.give_back_error = handback.FAILED_MESSAGE
            self.op25_stopped = False
        LEARN_MARKER.unlink(missing_ok=True)

    async def recover_after_crash(self) -> None:
        """The server died mid-learn: OP25 is still stopped. Give it back."""
        if not LEARN_MARKER.exists():
            return
        try:
            info = json.loads(LEARN_MARKER.read_text())
        except (OSError, ValueError):
            info = {}
        from . import handback
        if not await handback.start_op25(_systemctl, "learn mode (after a restart)"):
            self.give_back_error = handback.FAILED_MESSAGE
        LEARN_MARKER.unlink(missing_ok=True)
        self.store.set_setting(LAST_RUN_KEY, json.dumps({
            "id": info.get("run", ""), "ended": time.time(), "reason": "interrupted (Squelch restarted)",
            "bands": [], "candidates": 0, "control_channels": 0, "systems": []}))
