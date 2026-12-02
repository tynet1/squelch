"""
One switch for the whole box: release both radios, or put them back to work.

Released means OP25 and SDRTrunk are stopped (and learn mode and analog
listening with them), so every dongle is free for something else. While the
marker config/.radios_released exists:
  * op25.service and squelch-sdrtrunk.service skip their start (ExecCondition
    runs `python -m server.radios check`), so a reboot keeps them released;
  * the OP25 watchdog keeps its hands off;
  * learn mode, analog listening and service restarts from the UI refuse.
Turning the radios back on removes the marker and starts both services
(SDRTrunk's own check still skips it if it is turned off or has no dongle).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from typing import Awaitable, Callable, Optional

from .paths import RADIOS_MARKER

log = logging.getLogger("squelch.radios")

OP25_SERVICE = "op25"
SDRTRUNK_SERVICE = "squelch-sdrtrunk"
RELEASED_MSG = "The radios are released. Turn them back on first (Status → Radios)."


def released() -> bool:
    return RADIOS_MARKER.exists()


def released_since() -> Optional[float]:
    try:
        return float(json.loads(RADIOS_MARKER.read_text()).get("at") or 0) or None
    except (OSError, ValueError, AttributeError):
        return None


async def systemctl(action: str, unit: str) -> tuple[bool, str]:
    if os.getenv("SQUELCH_LEARN_FAKE_SYSTEMCTL") == "1":
        return True, ""          # development against the mock: there are no services
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "systemctl", action, unit,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), timeout=30)
        return proc.returncode == 0, err.decode(errors="replace").strip()
    except Exception as e:
        return False, str(e)


class Radios:
    def __init__(self, *, before_release: Optional[Callable[[], Awaitable[None]]] = None,
                 on_change: Optional[Callable[[dict], Awaitable[None]]] = None,
                 systemctl: Callable[[str, str], Awaitable[tuple[bool, str]]] = systemctl):
        """before_release: stop whatever else holds a dongle (learn mode,
        analog listening). It runs after the marker is written, so nothing it
        stops starts OP25 again behind our back."""
        self.before_release = before_release
        self.on_change = on_change
        self.systemctl = systemctl
        self.lock = asyncio.Lock()
        self.last_error: Optional[str] = None

    def status(self) -> dict:
        return {"type": "radios", "released": released(), "since": released_since(),
                "last_error": self.last_error}

    async def release(self) -> dict:
        async with self.lock:
            self.last_error = None
            RADIOS_MARKER.parent.mkdir(parents=True, exist_ok=True)
            if not released():
                RADIOS_MARKER.write_text(json.dumps({"at": time.time()}))
            if self.before_release:
                try:
                    await self.before_release()
                except Exception as e:
                    log.exception("radios: stopping learn/analog")
                    self.last_error = f"stopping learn mode / analog: {e}"
            errors = []
            for unit in (SDRTRUNK_SERVICE, OP25_SERVICE):
                ok, out = await self.systemctl("stop", unit)
                if not ok:
                    errors.append(f"{unit}: {out or 'stop failed'}")
            if errors:
                self.last_error = "; ".join(errors)
            await asyncio.sleep(0.5)          # let libusb let go of the dongles
        await self._changed()
        return self.status()

    async def resume(self) -> dict:
        async with self.lock:
            self.last_error = None
            RADIOS_MARKER.unlink(missing_ok=True)
            errors = []
            # OP25 first: SDRTrunk's start check looks at which dongles OP25 owns.
            for unit in (OP25_SERVICE, SDRTRUNK_SERVICE):
                ok, out = await self.systemctl("start", unit)
                if not ok:
                    errors.append(f"{unit}: {out or 'start failed'}")
            if errors:
                self.last_error = "; ".join(errors)
        await self._changed()
        return self.status()

    async def _changed(self) -> None:
        if self.on_change:
            try:
                await self.on_change(self.status())
            except Exception:
                log.exception("radios: on_change")


def main(argv: list[str]) -> int:
    """check: exit 0 unless the radios are released (the services' ExecCondition)."""
    cmd = argv[1] if len(argv) > 1 else "check"
    if cmd == "check":
        if released():
            print("Radios are released (Status → Radios); not starting.", file=sys.stderr)
            return 1
        return 0
    print("usage: python -m server.radios check", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
