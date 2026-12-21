"""
Giving the dongles back to OP25 after analog listening or learn mode.

Starting OP25 can fail (a dongle still settling after rtl_fm let go of it, a
slow USB bus). Try a few times; if it still won't start, leave
HANDBACK_MARKER so the watchdog knows OP25 is down by accident, not because
someone stopped it, and keeps trying (see Watchdog._start_after_handback).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Awaitable, Callable

from . import paths

log = logging.getLogger("squelch.handback")

RETRY_DELAYS = (2.0, 5.0)      # after the first try
FAILED_MESSAGE = ("OP25 didn't start again. The watchdog keeps trying; "
                  "if it can't, the Status tab says what to do.")


async def start_op25(systemctl: Callable[[str], Awaitable[bool]], who: str,
                     sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> bool:
    """Start OP25, retrying a little. True once it started."""
    for delay in (0.0, *RETRY_DELAYS):
        if delay:
            await sleep(delay)
        if await systemctl("start"):
            paths.HANDBACK_MARKER.unlink(missing_ok=True)
            return True
    log.warning("%s: OP25 would not start again after %d tries", who, 1 + len(RETRY_DELAYS))
    try:
        paths.HANDBACK_MARKER.parent.mkdir(parents=True, exist_ok=True)
        paths.HANDBACK_MARKER.write_text(json.dumps({"who": who, "at": time.time()}))
    except OSError as e:
        log.error("could not write %s: %s", paths.HANDBACK_MARKER, e)
    return False
