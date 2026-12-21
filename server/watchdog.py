"""
OP25 / RTL-SDR watchdog.

Notices when OP25 stops decoding or the P25 dongle drops off the USB bus,
and walks a recovery ladder:

    1. restart the op25 service
    2. stop op25, USB-reset the P25 dongle, start op25
    3. give up and ask for a physical replug

"Decoding" is judged by a progress counter in OP25's status JSON (the
control-channel TSBK count, which climbs several times a second on a
healthy trunked system). The stall detector only arms after progress has
been seen once, so an OP25 that never answers does not cause a restart loop.

Before the hardware rung (USB reset) it asks whether the radio itself is
still alive: OP25's API answers and a receiver's frequency-error estimate
(channel_update "error", computed from the samples) keeps moving. If so the
dongle is fine and the control channel is what's missing (site down, control
channel moved, signal faded), so it reports "lost control channel" and leaves
the hardware alone until either decoding returns or the samples stop too.

When the control channel is lost, it first tries control channels learned
over the air (secondary CCs and adjacent sites, see learner.py) by handing
OP25 a longer control channel list to hunt through, once per outage.

Dongle presence is read straight from sysfs, so no lsusb is needed.
"""

import asyncio
import fcntl
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .paths import ANALOG_MARKER, HANDBACK_MARKER, LEARN_MARKER, RADIOS_MARKER, SDR_JSON

RTL_VENDOR   = "0bda"
RTL_PRODUCTS = ("2832", "2838", "2840")
SYSFS_USB    = Path("/sys/bus/usb/devices")
USBDEVFS_RESET = 0x5514   # _IO('U', 20)
RESET_HELPER = "/usr/local/sbin/squelch-usb-reset"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


# ── Dongle discovery ──────────────────────────────────────────────────────────

@dataclass
class Dongle:
    sysname: str            # sysfs name, e.g. "1-1.2"
    product: str            # "2838"
    serial:  str
    busnum:  int
    devnum:  int

    @property
    def devnode(self) -> str:
        return f"/dev/bus/usb/{self.busnum:03d}/{self.devnum:03d}"


def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def find_rtl_dongles(root: Path = SYSFS_USB) -> list[Dongle]:
    found = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return found
    for d in entries:
        if ":" in d.name:          # interface, not a device
            continue
        if _read(d / "idVendor") != RTL_VENDOR:
            continue
        product = _read(d / "idProduct")
        if product not in RTL_PRODUCTS:
            continue
        try:
            busnum = int(_read(d / "busnum"))
            devnum = int(_read(d / "devnum"))
        except ValueError:
            continue
        found.append(Dongle(d.name, product, _read(d / "serial"), busnum, devnum))
    return found


@dataclass
class DongleCheck:
    present: list[Dongle]          # P25 dongles on the bus
    missing: list[str]             # serials expected but not found ("" = any)
    ambiguous: bool = False        # several RTL dongles, none configured

    @property
    def ok(self) -> bool:
        return not self.missing

    def describe_missing(self) -> str:
        named = [s for s in self.missing if s]
        if named:
            return "Dongle " + ", ".join(named) + (" is" if len(named) == 1 else " are") + " not on the USB bus."
        return "The P25 dongle is not on the USB bus."


def check_p25_dongles(dongles: list[Dongle], serials: list[str]) -> DongleCheck:
    """
    With serials configured, exactly those dongles are the P25 ones and all of
    them must be present. Without any, a single RTL dongle is assumed to be the
    P25 one; with several we refuse to guess, so we never reset someone's
    ADS-B dongle.
    """
    if serials:
        by_serial = {d.serial: d for d in dongles}
        return DongleCheck(
            present=[by_serial[s] for s in serials if s in by_serial],
            missing=[s for s in serials if s not in by_serial],
        )
    if not dongles:
        return DongleCheck([], [""])
    return DongleCheck(dongles, [], ambiguous=len(dongles) > 1)


def configured_serials(sdr_json: Path) -> list[str]:
    """
    Serials of the dongles OP25 owns. SQUELCH_SDR_SERIAL (comma-separated)
    wins; otherwise config/sdr.json decides: control.serial, plus voice.serial
    only in "dual" mode. An empty serial means "rtl=0", i.e. not pinned, and is
    skipped. No serials at all means "assume a lone RTL dongle is ours".
    """
    env = os.getenv("SQUELCH_SDR_SERIAL", "")
    if env.strip():
        return [s.strip() for s in env.split(",") if s.strip()]
    try:
        from .op25_config import owned_serials   # the two-SDR config module, when present
        return [s for s in owned_serials(sdr_json) if s]
    except Exception:
        pass
    try:
        cfg = json.loads(sdr_json.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(cfg, dict):
        return []
    roles = ["control"] + (["voice"] if cfg.get("mode") == "dual" else [])
    out = []
    for role in roles:
        entry = cfg.get(role)
        serial = entry.get("serial") if isinstance(entry, dict) else None
        if isinstance(serial, str) and serial.strip():
            out.append(serial.strip())
    return list(dict.fromkeys(out))


# ── Decode progress ───────────────────────────────────────────────────────────

_TSBKS_IN_TEXT = re.compile(r"\btsbks\s+(\d+)")


def extract_progress(status: Any) -> Optional[float]:
    """
    A number that moves while the control channel is being decoded.

    In order of preference:
      - the newest "last_tsbk" timestamp (OP25 multi_rx trunk_update)
      - the sum of integer "tsbks" counters (the mock, older rx.py builds)
      - the sum of "tsbks N" found inside strings such as OP25's "top_line"
    Returns None when the payload carries none of these.
    """
    last_tsbk: list[float] = []
    counters: list[int] = []
    in_text: list[int] = []

    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "last_tsbk" and num(v):
                    last_tsbk.append(float(v))
                elif k == "tsbks" and num(v):
                    counters.append(int(v))
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str):
            in_text.extend(int(m) for m in _TSBKS_IN_TEXT.findall(node))

    walk(status)
    if last_tsbk:
        return max(last_tsbk)
    if counters:
        return float(sum(counters))
    if in_text:
        return float(sum(in_text))
    return None


def extract_rx_activity(status: Any) -> Optional[tuple]:
    """
    Per-receiver values that only change while samples are flowing: the
    frequency-error estimate multi_rx puts in each channel_update entry.
    Returns None when the payload has none (OP25 not multi_rx, all idle).
    """
    out = []
    msgs = status if isinstance(status, list) else [status]
    for msg in msgs:
        if not isinstance(msg, dict) or msg.get("json_type") != "channel_update":
            continue
        for rid in msg.get("channels", []):
            ch = msg.get(str(rid))
            if isinstance(ch, dict) and isinstance(ch.get("error"), (int, float)) \
                    and not isinstance(ch.get("error"), bool):
                out.append((str(rid), float(ch["error"])))
    return tuple(sorted(out)) or None


# ── Default actions (real system) ─────────────────────────────────────────────

def _run(cmd: list[str], timeout: float = 20) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stderr or r.stdout).strip()
    except Exception as e:
        return False, str(e)


async def systemctl(action: str, unit: str = "op25") -> tuple[bool, str]:
    cmd = ["systemctl", action, unit] if action == "is-active" else ["sudo", "-n", "systemctl", action, unit]
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _run, cmd)


def service_generation(unit: str = "op25") -> Optional[str]:
    """systemd's id for the unit's current run: it changes every time the
    service starts (restart, crash and respawn, reboot). None when systemd
    can't say (a dev box, the service not running)."""
    try:
        r = subprocess.run(["systemctl", "show", "-p", "InvocationID", "--value", unit],
                           capture_output=True, text=True, timeout=3)
    except Exception:
        return None
    out = (r.stdout or "").strip() if r.returncode == 0 else ""
    return out if len(out) >= 16 and out.isalnum() else None


async def service_state(unit: str = "op25") -> str:
    loop = asyncio.get_running_loop()
    try:
        r = await loop.run_in_executor(
            None,
            lambda: subprocess.run(["systemctl", "is-active", unit],
                                   capture_output=True, text=True, timeout=3),
        )
        return r.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def parse_start_skipped(show_output: str) -> bool:
    """`systemctl show -p Result -p ConditionResult` output: True when the last
    start was skipped by ExecCondition= (Result=exec-condition) or a
    Condition*= line (ConditionResult=no)."""
    props = dict(line.split("=", 1) for line in show_output.splitlines() if "=" in line)
    return props.get("Result") == "exec-condition" or props.get("ConditionResult") == "no"


async def start_skipped(unit: str = "op25") -> bool:
    loop = asyncio.get_running_loop()
    try:
        r = await loop.run_in_executor(
            None,
            lambda: subprocess.run(["systemctl", "show", unit, "-p", "Result", "-p", "ConditionResult"],
                                   capture_output=True, text=True, timeout=3),
        )
        return parse_start_skipped(r.stdout)
    except Exception:
        return False


def usb_reset(dongle: Dongle) -> tuple[bool, str]:
    """
    Try a USBDEVFS_RESET ioctl first (works unprivileged thanks to the 0666
    udev rule). If that is refused, fall back to the root helper, which
    de-authorizes and re-authorizes the device in sysfs: a harder reset that
    also unwedges RTL2832U chips the ioctl can't reach.
    """
    try:
        fd = os.open(dongle.devnode, os.O_WRONLY)
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
            return True, "ioctl"
        finally:
            os.close(fd)
    except OSError as e:
        ioctl_err = f"ioctl: {e.strerror or e}"

    if not re.fullmatch(r"\d+-[\d.]+", dongle.sysname):
        return False, ioctl_err
    ok, out = _run(["sudo", "-n", RESET_HELPER, dongle.sysname], timeout=20)
    return (True, "sysfs") if ok else (False, f"{ioctl_err}; helper: {out or 'failed'}")


# ── Watchdog ──────────────────────────────────────────────────────────────────

# States shown to the UI
OK            = "ok"             # decoding
WAITING       = "waiting"        # never seen a decode yet; only watching USB
STALLED       = "stalled"        # decoding stopped, recovery about to run
RECOVERING    = "recovering"     # a recovery step ran; waiting for decode
REPLUG        = "replug_needed"  # dongle gone, or nothing helped
LOST_CC       = "lost_control"   # radio receiving fine, but no control channel
STOPPED       = "op25_stopped"   # op25 deliberately stopped; hands off
PAUSED        = "paused"         # something else has the dongle on purpose; hands off
DISABLED      = "disabled"

ANALOG_DETAIL = "Analog listening borrowed the dongle. OP25 comes back when it stops."
GATED_DETAIL = ("OP25's start check said no, so another program has the dongle "
                "(for example a radio-mode switch). The watchdog leaves it alone until OP25 runs again.")

MESSAGES = {
    OK:         "Decoding normally.",
    WAITING:    "Waiting for OP25 to start decoding.",
    STALLED:    "OP25 stopped decoding. Recovering.",
    RECOVERING: "Recovering OP25.",
    STOPPED:    "OP25 is stopped. Start it from the Status tab.",
    PAUSED:     "OP25 is paused.",
    LOST_CC:    "Lost the control channel.",
    DISABLED:   "Watchdog disabled.",
}


@dataclass
class WatchdogConfig:
    enabled:        bool  = os.getenv("SQUELCH_WATCHDOG", "1") != "0"
    poll_seconds:   float = _env_float("SQUELCH_WD_POLL", 5)
    stall_seconds:  float = _env_float("SQUELCH_WD_STALL", 45)
    settle_seconds: float = _env_float("SQUELCH_WD_SETTLE", 60)
    sdr_json:       Path  = SDR_JSON
    # Present while analog listening has stopped OP25 to borrow its dongle.
    analog_marker:  Path  = ANALOG_MARKER
    # Present while learn mode has stopped OP25 and holds the dongles.
    learn_marker:   Path  = LEARN_MARKER
    # Present while the radios are released (radios.py): OP25 is meant to be off.
    radios_marker:  Path  = RADIOS_MARKER
    # Present when analog/learn gave the dongles back but OP25 didn't start.
    handback_marker: Path = HANDBACK_MARKER
    # Seconds between the watchdog's own tries to start it after that.
    handback_delays: tuple = (0, 30, 60, 120, 300)


@dataclass
class Actions:
    """Everything the watchdog touches in the outside world; swapped out in tests."""
    fetch_status:  Callable[[], Awaitable[Optional[Any]]]
    service_state: Callable[[], Awaitable[str]]          = service_state
    restart:       Callable[[], Awaitable[tuple[bool, str]]] = lambda: systemctl("restart")
    stop:          Callable[[], Awaitable[tuple[bool, str]]] = lambda: systemctl("stop")
    start:         Callable[[], Awaitable[tuple[bool, str]]] = lambda: systemctl("start")
    find_dongles:  Callable[[], list[Dongle]]            = find_rtl_dongles
    # True when op25 is inactive because a start check said no (see _tick).
    start_skipped: Callable[[], Awaitable[bool]]         = start_skipped
    usb_reset:     Callable[[Dongle], tuple[bool, str]]  = usb_reset
    sleep:         Callable[[float], Awaitable[None]]    = asyncio.sleep
    clock:         Callable[[], float]                   = time.monotonic
    # Point OP25 at control channels learned over the air (other sites of the
    # system, secondary CCs) and restart it. Returns what it tried, or None
    # when there is nothing to try.
    try_fallback:  Optional[Callable[[], Awaitable[Optional[str]]]] = None


class Watchdog:
    LADDER = ("restart", "usb_reset")

    def __init__(self, actions: Actions, config: Optional[WatchdogConfig] = None,
                 on_change: Optional[Callable[[dict], Awaitable[None]]] = None):
        self.a = actions
        self.cfg = config or WatchdogConfig()
        self.on_change = on_change

        self.state = WAITING if self.cfg.enabled else DISABLED
        self.detail = ""
        self.armed = False                 # seen decode progress at least once
        self.last_progress: Optional[float] = None
        self.last_progress_at: Optional[float] = None
        self.step = 0                      # next rung of LADDER to try
        self.settle_until = 0.0
        self.dongles: Optional[DongleCheck] = None
        self.last_activity: Optional[tuple] = None      # see extract_rx_activity
        self.last_activity_at: Optional[float] = None
        self.history: list[dict] = []      # recent recovery events
        self.fallback_tried = False        # learned control channels tried this outage
        self.handback_tries = 0            # starts tried after a failed hand-back
        self.handback_next = 0.0
        self._lock = asyncio.Lock()

    # ── public ────────────────────────────────────────────────────────────────

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    def snapshot(self) -> dict:
        now = self.a.clock()
        since = None if self.last_progress_at is None else int(now - self.last_progress_at)
        d = self.dongles
        return {
            "type": "watchdog",
            "state": self.state,
            "message": self._message(),
            "detail": self.detail,
            "dongle_present": None if d is None else d.ok,
            "dongles": [] if d is None else [
                {"serial": x.serial, "usb": x.sysname, "present": True} for x in d.present
            ] + [{"serial": s, "usb": None, "present": False} for s in d.missing],
            "dongles_ambiguous": bool(d and d.ambiguous),
            "seconds_since_decode": since if self.armed else None,
            "next_step": self.LADDER[self.step] if self.step < len(self.LADDER) else None,
            "history": self.history[-10:],
        }

    async def run(self):
        if not self.cfg.enabled:
            return
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:      # never let the watchdog die
                self._log("error", str(e))
            await self.a.sleep(self.cfg.poll_seconds)

    async def retry(self):
        """Manual retry from the UI: start the ladder over and run it now."""
        async with self._lock:
            self.step = 0
            self.fallback_tried = False
            self._log("manual_retry", "")
            await self._recover("manual retry")

    async def tick(self):
        async with self._lock:
            await self._tick()

    # ── core ──────────────────────────────────────────────────────────────────

    def _check_dongles(self) -> DongleCheck:
        return check_p25_dongles(self.a.find_dongles(), configured_serials(self.cfg.sdr_json))

    async def _tick(self):
        now = self.a.clock()
        prev_state = self.state

        # 0. Radios released, or analog listening borrowed the dongle (and
        #    stopped OP25). Hands off.
        if self.cfg.radios_marker.exists():
            await self._set(PAUSED, "The radios are released. Turn them back on from the Status tab.")
            return
        if self.cfg.analog_marker.exists():
            await self._set(PAUSED, ANALOG_DETAIL)
            return
        if self.cfg.learn_marker.exists():
            await self._set(PAUSED, "Learn mode is using the dongles. OP25 comes back when it ends.")
            return

        # 1. P25 dongle(s) on the bus?
        check = self._check_dongles()
        was_ok = None if self.dongles is None else self.dongles.ok
        self.dongles = check

        if not check.ok:
            if was_ok is not False:
                self._log("dongle_lost", ", ".join(s for s in check.missing if s))
            await self._set(REPLUG, check.describe_missing())
            return

        if was_ok is False:
            # Replugged: start OP25 fresh and re-run the ladder from the top.
            self._log("dongle_back", ", ".join(d.sysname for d in check.present))
            self.step = 0
            ok, out = await self.a.restart()
            self._log("restart", "after replug" if ok else f"after replug; failed: {out}")
            self._after_action()
            await self._set(RECOVERING, "Dongle is back. Restarted OP25. Waiting for decode.")
            return

        # 2. Did someone stop OP25 on purpose? Hands off.
        svc = await self.a.service_state()
        if svc == "inactive":
            # A start check (ExecCondition=, Condition*=) said no: something
            # outside Squelch, such as a radio-mode switch, gave the dongle to
            # another program. Not a manual stop, and nothing to recover.
            if await self.a.start_skipped():
                await self._set(PAUSED, GATED_DETAIL)
            elif self.cfg.handback_marker.exists():
                # Analog or learn mode couldn't start it again: not a manual stop.
                await self._start_after_handback(now)
            else:
                await self._set(STOPPED, "")
            return
        if svc == "active" and (self.handback_tries or self.cfg.handback_marker.exists()):
            self.handback_tries = 0
            self.cfg.handback_marker.unlink(missing_ok=True)

        # 3. Decode progress
        status = await self.a.fetch_status()
        progress = extract_progress(status) if status is not None else None
        self._note_activity(status, now)

        if progress is not None and progress != self.last_progress:
            # The first sample after startup or a recovery step is only a
            # baseline; a change from it is real decoding.
            baseline = self.last_progress is None
            self.last_progress = progress
            if not baseline:
                self.last_progress_at = now
                if not self.armed:
                    self._log("armed", "")
                self.armed = True
                if self.state != OK:
                    if self.state in (RECOVERING, STALLED, REPLUG, LOST_CC):
                        self._log("recovered", "")
                    self.step = 0
                    self.settle_until = 0.0
                self.fallback_tried = False
                await self._set(OK, "")
                return

        if not self.armed:
            await self._set(WAITING, "")
            return

        if prev_state in (STOPPED, PAUSED):
            # OP25 came back from a manual stop: give it time to lock on.
            self._after_action()
            await self._set(RECOVERING, "OP25 started. Waiting for decode.")
            return

        if now < self.settle_until:
            return                       # still giving the last step time

        stalled_for = now - (self.last_progress_at or now)
        if stalled_for < self.cfg.stall_seconds:
            return

        if self.state == REPLUG:
            return                       # already gave up; wait for replug/retry

        await self._recover(f"no decode for {int(stalled_for)}s"
                            + ("" if svc == "active" else f", op25 {svc}"))

    async def _start_after_handback(self, now: float) -> None:
        delays = self.cfg.handback_delays
        if self.handback_tries >= len(delays):
            await self._set(STOPPED, "OP25 didn't start again after analog listening or learn mode "
                                     f"(tried {self.handback_tries} times). Check its log "
                                     "(journalctl -u op25 -n 50), then start it from the Status tab.")
            return
        if self.handback_tries and now < self.handback_next:
            return
        self.handback_tries += 1
        if self.handback_tries < len(delays):
            self.handback_next = now + delays[self.handback_tries]
        ok, out = await self.a.start()
        self._log("start", "after hand-back" + ("" if ok else f"; failed: {out}"))
        if ok:
            self.cfg.handback_marker.unlink(missing_ok=True)
            self.handback_tries = 0
            self._after_action()
            await self._set(RECOVERING, "Started OP25 again. Waiting for decode.")
        else:
            await self._set(RECOVERING, "OP25 didn't start again after analog listening or learn mode. "
                                        f"Trying again ({self.handback_tries} of {len(delays)}).")

    async def _recover(self, reason: str):
        check = self._check_dongles()
        self.dongles = check
        if not check.ok:
            await self._set(REPLUG, check.describe_missing())
            return

        if self.step >= len(self.LADDER):
            self._log("gave_up", reason)
            await self._set(REPLUG, "Restarting OP25 and resetting the dongle didn't bring decoding back. "
                                    "Unplug the dongle and plug it back in. If it still fails, check the antenna.")
            return

        action = self.LADDER[self.step]
        if action == "usb_reset" and self._radio_alive():
            # Samples are flowing, so the dongle isn't stuck: the control
            # channel is gone. Resetting hardware won't help. Try the control
            # channels learned over the air once, then keep watching.
            if self.a.try_fallback and not self.fallback_tried:
                self.fallback_tried = True
                tried = await self.a.try_fallback()
                if tried:
                    self._log("fallback_cc", tried)
                    await self._set(RECOVERING, f"Lost the control channel. Trying control channels learned "
                                                f"over the air ({tried}). Waiting for decode.")
                    self._after_action()
                    return
            if self.state != LOST_CC:
                self._log("lost_control", reason)
            await self._set(LOST_CC, "OP25 is running and the dongle is receiving, but there is no control "
                                     "channel (site down, control channel moved, or weak signal). "
                                     "Squelch will not reset the dongle while it is still receiving.")
            return
        self.step += 1
        await self._set(STALLED, reason)

        if action == "restart":
            ok, out = await self.a.restart()
            self._log("restart", reason if ok else f"{reason}; failed: {out}")
            await self._set(RECOVERING, "Restarted OP25. Waiting for decode.")
            self._after_action()
            return

        if check.ambiguous:
            # Several RTL dongles and none configured: don't reset the wrong one.
            self._log("usb_reset_skipped", "several RTL-SDR dongles and no serial configured")
            self.step = len(self.LADDER)
            await self._set(REPLUG, "Several RTL-SDR dongles are plugged in and none is configured as the P25 one, "
                                    "so Squelch won't reset one on its own. Replug the P25 dongle, "
                                    "or set SQUELCH_SDR_SERIAL.")
            return

        await self.a.stop()
        results = [(d, *self.a.usb_reset(d)) for d in check.present]
        for d, ok, how in results:
            self._log("usb_reset", f"{d.sysname} {d.serial}: " + (how if ok else f"failed: {how}"))
        await self.a.sleep(3)
        await self.a.start()
        all_ok = all(ok for _, ok, _ in results)
        if not all_ok:
            self.step = len(self.LADDER)   # nothing automated left to try
        await self._set(RECOVERING, "Reset the dongle and restarted OP25. Waiting for decode." if all_ok
                                    else "Couldn't reset the dongle; restarted OP25. Waiting for decode.")
        self._after_action()

    def _after_action(self):
        # OP25 restarted, so its counter restarts too: take a fresh baseline.
        self.settle_until = self.a.clock() + self.cfg.settle_seconds
        self.last_progress_at = self.a.clock()
        self.last_progress = None
        self.last_activity = None
        self.last_activity_at = None

    def _note_activity(self, status: Any, now: float):
        act = extract_rx_activity(status) if status is not None else None
        if act is None:
            return
        if self.last_activity is not None and act != self.last_activity:
            self.last_activity_at = now
        self.last_activity = act

    def _radio_alive(self) -> bool:
        """Receiver data moved within the stall window: samples are flowing."""
        if self.last_activity_at is None:
            return False
        return self.a.clock() - self.last_activity_at < self.cfg.stall_seconds

    # ── helpers ───────────────────────────────────────────────────────────────

    def _message(self) -> str:
        if self.state == REPLUG:
            return "Replug the P25 dongle."
        if self.state == PAUSED:
            if self.detail.startswith("Learn mode"):
                return "Learn mode is using the dongles."
            if self.detail == ANALOG_DETAIL:
                return "Analog listening is using the dongle."
            if self.detail.startswith("The radios are released"):
                return "The radios are released."
            if self.detail == GATED_DETAIL:
                return "OP25 is switched off on this box."
        return MESSAGES.get(self.state, "")

    def _log(self, event: str, detail: str):
        self.history.append({"t": time.time(), "event": event, "detail": detail})
        del self.history[:-50]

    async def _set(self, state: str, detail: str):
        changed = (state, detail) != (self.state, self.detail)
        self.state, self.detail = state, detail
        if changed and self.on_change:
            try:
                await self.on_change(self.snapshot())
            except Exception:
                pass
