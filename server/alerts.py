"""
Push alerts through ntfy (https://ntfy.sh, or your own ntfy server).

  * A talkgroup on the "alert" list goes active (at most once per
    talkgroup per cooldown, default 5 minutes, so a busy talkgroup
    doesn't buzz your phone every few seconds).
  * Any P25 emergency call, watched or not, as an urgent push (on unless
    turned off in ⚙ → Alerts; per-talkgroup cooldown as above).
  * The watchdog needs you: "replug the dongle" or "lost the control
    channel", and again when it is back to normal.

Settings live in the database (⚙ → Alerts) so they survive restarts and go
into backups. SQUELCH_NTFY_URL / SQUELCH_NTFY_TOKEN in squelch.env are used
when nothing is set in the UI.

A go box with no internet can't reach ntfy.sh; failures are counted and
shown in the UI, never fatal. A self-hosted ntfy on the go box's own network
still works.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
from typing import Optional
from urllib.parse import urlsplit

import httpx

from . import secrets_env

log = logging.getLogger("squelch.alerts")

KEY_URL = "alerts_url"
KEY_TOKEN = "alerts_token"
KEY_WATCHDOG = "alerts_watchdog"
KEY_COOLDOWN = "alerts_cooldown_min"
KEY_EMERGENCY = "alerts_emergency"
DEFAULT_COOLDOWN_MIN = 5

WATCHDOG_ALERTS = {
    "replug_needed": ("Replug the P25 dongle", "warning,electric_plug", "high"),
    "lost_control": ("Lost the control channel", "warning,satellite_antenna", "high"),
}


def header_text(value: str) -> str:
    """HTTP headers are ASCII. ntfy decodes RFC 2047 encoded-words, so a
    talkgroup name like "Bomberos – Peña Blanca" goes as =?UTF-8?B?...?=."""
    value = " ".join(value.split())        # no CR/LF in a header
    try:
        value.encode("ascii")
        return value
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


class AlertError(ValueError):
    pass


def check_url(url: str) -> str:
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or not parts.path.strip("/"):
        raise AlertError("Use the full topic address, like https://ntfy.sh/my-squelch-topic")
    return url


class Notifier:
    def __init__(self, store, send=None, clock=time.monotonic):
        self.store = store
        self._send_override = send
        self.clock = clock
        self._last_tg: dict[int, float] = {}
        self._last_emergency: dict[int, float] = {}
        self._wd_state: Optional[str] = None
        self._wd_outstanding = False    # an alarm went out and no all-clear yet
        self.sent = 0
        self.failed = 0
        self.last_error: Optional[str] = None
        self.last_sent_at: Optional[float] = None   # unix time

    # ── settings ──────────────────────────────────────────────────────────────
    @property
    def url(self) -> str:
        return self.store.get_setting(KEY_URL) or os.getenv("SQUELCH_NTFY_URL", "")

    @property
    def token(self) -> str:
        return self.store.get_setting(KEY_TOKEN) or secrets_env.get("SQUELCH_NTFY_TOKEN")

    @property
    def watchdog_on(self) -> bool:
        return self.store.get_setting(KEY_WATCHDOG) != "0"

    @property
    def emergency_on(self) -> bool:
        return self.store.get_setting(KEY_EMERGENCY) != "0"

    @property
    def cooldown(self) -> float:
        try:
            return max(0.0, float(self.store.get_setting(KEY_COOLDOWN) or DEFAULT_COOLDOWN_MIN)) * 60
        except ValueError:
            return DEFAULT_COOLDOWN_MIN * 60

    def settings(self) -> dict:
        return {
            "url": self.url,
            "token_set": bool(self.token),
            "watchdog": self.watchdog_on,
            "emergency": self.emergency_on,
            "cooldown_min": self.cooldown / 60,
            "sent": self.sent,
            "failed": self.failed,
            "last_error": self.last_error,
            "last_sent_at": self.last_sent_at,
        }

    def update(self, url: Optional[str] = None, token: Optional[str] = None,
               watchdog: Optional[bool] = None, cooldown_min: Optional[float] = None,
               emergency: Optional[bool] = None) -> dict:
        if url is not None:
            self.store.set_setting(KEY_URL, check_url(url) if url.strip() else None)
        if token is not None:
            self.store.set_setting(KEY_TOKEN, token.strip() or None)
        if watchdog is not None:
            self.store.set_setting(KEY_WATCHDOG, "1" if watchdog else "0")
        if emergency is not None:
            self.store.set_setting(KEY_EMERGENCY, "1" if emergency else "0")
        if cooldown_min is not None:
            if not 0 <= cooldown_min <= 1440:
                raise AlertError("Cooldown must be 0 to 1440 minutes")
            self.store.set_setting(KEY_COOLDOWN, str(cooldown_min))
        return self.settings()

    # ── sending ───────────────────────────────────────────────────────────────
    async def send(self, message: str, title: str = "Squelch", tags: str = "",
                   priority: str = "default") -> bool:
        url = self.url
        if not url:
            return False
        headers = {"Title": header_text(title), "Priority": priority}
        if tags:
            headers["Tags"] = tags
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            if self._send_override:
                await self._send_override(url, message, headers)
            else:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    r = await client.post(url, content=message.encode(), headers=headers)
                    r.raise_for_status()
        except Exception as e:
            self.failed += 1
            self.last_error = f"{type(e).__name__}: {e}"[:200]
            log.warning("alert not sent: %s", self.last_error)
            return False
        self.sent += 1
        self.last_error = None
        self.last_sent_at = time.time()
        return True

    async def talkgroup(self, tgid: int, tag: str = "", system: str = "") -> bool:
        now = self.clock()
        last = self._last_tg.get(tgid)
        if last is not None and now - last < self.cooldown:
            return False
        self._last_tg[tgid] = now
        name = tag or f"Talkgroup {tgid}"
        where = f" on {system}" if system else ""
        return await self.send(f"{name} (TG {tgid}) is active{where}.", title=name,
                               tags="loudspeaker", priority="high")

    async def emergency(self, tgid: int, tag: str = "", system: str = "",
                        src: Optional[int] = None, src_tag: str = "") -> bool:
        """A call with the P25 emergency bit set: urgent push, watched or not."""
        if not self.emergency_on:
            return False
        now = self.clock()
        last = self._last_emergency.get(tgid)
        if last is not None and now - last < self.cooldown:
            return False
        self._last_emergency[tgid] = now
        name = tag or f"Talkgroup {tgid}"
        who = ""
        if src:
            who = f" from {src_tag} ({src})" if src_tag else f" from unit {src}"
        where = f" on {system}" if system else ""
        return await self.send(f"Emergency on {name} (TG {tgid}){who}{where}.",
                               title=f"EMERGENCY: {name}", tags="rotating_light,sos",
                               priority="urgent")

    async def watchdog(self, snapshot: dict) -> bool:
        state = snapshot.get("state")
        prev, self._wd_state = self._wd_state, state
        if state == prev or not self.watchdog_on:
            return False
        if state in WATCHDOG_ALERTS:
            title, tags, prio = WATCHDOG_ALERTS[state]
            msg = snapshot.get("message") or title
            if snapshot.get("detail"):
                msg += f"\n{snapshot['detail']}"
            self._wd_outstanding = True
            return await self.send(msg, title=f"Squelch: {title}", tags=tags, priority=prio)
        # Recovery passes through other states (replug_needed → recovering →
        # ok), so remember the alarm rather than looking at the last state.
        if state == "ok" and self._wd_outstanding:
            self._wd_outstanding = False
            return await self.send("OP25 is decoding again.", title="Squelch: back to normal",
                                   tags="white_check_mark")
        return False


def fire(coro) -> None:
    """Send in the background; alerts must never hold up the status poller."""
    task = asyncio.ensure_future(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


_pending: set = set()
