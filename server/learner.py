"""
Passive learning: keep what OP25 already decodes during normal scanning.

Every status poll hands the learner OP25's multi_rx update reply. From it the
learner keeps, per system (WACN + system ID):

  - the system itself, linked to the saved system OP25 is running
  - the site OP25 is decoding (RFSS, site, control channel, secondary CCs)
  - the other sites its control channel announces (adjacent_data): fallback
    control channels for the watchdog, without any sweeping
  - every talkgroup that gets a voice grant, with call counts, first and last
    heard, busiest hours, and whether its calls were encrypted
  - the radio units heard on those calls

Talkgroups come from two places in the update: the receiver following a call
(channel_update: tgid, srcaddr, encrypted) and the grants OP25 sees on the
control channel for calls it isn't following (trunk_update frequency_data,
tgids per voice frequency, shown for about a second after each grant
update). So a single dongle still learns talkgroups it never plays.

Nothing here talks to OP25 or blocks for long: observe() is fed from the
status poller (in a worker thread) and writes a row when a call starts or
ends, plus the system/site at most once a minute.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from . import op25_client

HANG_SECONDS = 4.0          # a talkgroup unseen this long has ended its call
SYSTEM_EVERY = 60.0         # refresh system/site rows at most this often
CURRENT_FOR = 300.0         # "current system" goes stale after this


def _int(v: Any) -> int:
    """OP25 sends ids as ints, tgids in frequency_data as strings ("" = none)."""
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return 0


def _mhz(hz: Any) -> Optional[float]:
    f = _int(hz) if not isinstance(hz, float) else hz
    if not f or f <= 0:
        return None
    return round(f / 1e6, 6)


@dataclass
class _Live:
    """A talkgroup with a call in progress."""
    started: float
    last: float
    followed: bool = False
    encrypted: bool = False
    units: set = field(default_factory=set)


def identity(sys_: Optional[dict]) -> Optional[tuple[int, int, int]]:
    """(wacn, sysid, nac) from a trunk_update p25 entry, once OP25 knows them."""
    if not isinstance(sys_, dict):
        return None
    wacn, sysid, nac = _int(sys_.get("wacn")), _int(sys_.get("sysid")), _int(sys_.get("nac"))
    if not wacn or not sysid:
        return None
    return wacn, sysid, nac


def site_of(sys_: dict) -> Optional[dict]:
    """The site OP25 is decoding: RFSS, site, control channel, secondaries."""
    cc = _mhz(sys_.get("rxchan"))
    if not cc:
        return None
    alt = []
    for f in sys_.get("secondary") or []:
        m = _mhz(f)
        if m and m != cc and m not in alt:
            alt.append(m)
    return {"rfss": _int(sys_.get("rfid")), "site": _int(sys_.get("stid")), "cc": cc, "alt": sorted(alt),
            "nac": _int(sys_.get("nac"))}


def adjacent_sites(sys_: dict) -> list[dict]:
    """Other sites the control channel announces (tk_p25 adjacent_data, keyed
    by control channel frequency in Hz; JSON makes the keys strings)."""
    out = []
    data = sys_.get("adjacent_data")
    if not isinstance(data, dict):
        return out
    for freq, d in data.items():
        cc = _mhz(freq)
        if not cc or not isinstance(d, dict):
            continue
        out.append({"rfss": _int(d.get("rfid")), "site": _int(d.get("stid")), "cc": cc})
    return sorted(out, key=lambda x: (x["rfss"], x["site"], x["cc"]))


def grants(update: Optional[list]) -> dict[int, dict]:
    """Talkgroups on the air right now: {tgid: {"followed", "encrypted", "units"}}."""
    out: dict[int, dict] = {}

    def note(tgid: int, unit: int = 0, followed: bool = False, encrypted: bool = False):
        if tgid <= 0:
            return
        g = out.setdefault(tgid, {"followed": False, "encrypted": False, "units": set()})
        g["followed"] |= followed
        g["encrypted"] |= encrypted
        if unit > 0:
            g["units"].add(unit)

    for ch in op25_client.channels(update):
        if ch.get("tag") == op25_client.CONTROL_TAG:
            continue
        note(_int(ch.get("tgid")), _int(ch.get("srcaddr")), True, bool(ch.get("encrypted")))

    sys_ = op25_client.p25_system(update) or {}
    fdata = sys_.get("frequency_data")
    if isinstance(fdata, dict):
        for entry in fdata.values():
            if not isinstance(entry, dict) or entry.get("type") not in (None, "voice"):
                continue
            tgids = entry.get("tgids") or []
            srcs = entry.get("srcaddrs") or []
            for i, t in enumerate(tgids if isinstance(tgids, list) else []):
                unit = _int(srcs[i]) if isinstance(srcs, list) and i < len(srcs) else 0
                note(_int(t), unit)
    return out


class Learner:
    def __init__(self, store, enabled: Optional[bool] = None):
        self.store = store
        self.enabled = (os.getenv("SQUELCH_LEARN", "1") != "0") if enabled is None else enabled
        self.lsys_id: Optional[int] = None
        self._ident: Optional[tuple] = None
        self._seen_at = 0.0
        self._system_at = 0.0
        self._site_key: Optional[tuple] = None
        self._adjacent_key: Optional[tuple] = None
        self._live: dict[int, _Live] = {}
        self._link_to: Optional[int] = None

    @property
    def current(self) -> Optional[int]:
        """The learned system OP25 was decoding within the last few minutes."""
        if self.lsys_id is None or time.time() - self._seen_at > CURRENT_FOR:
            return None
        return self.lsys_id

    def observe(self, update: Optional[list], now: Optional[float] = None,
                link_to: Optional[int] = None, source: str = "passive",
                decode_rate: Optional[float] = None) -> None:
        """Take in one multi_rx update reply. link_to is the saved system OP25
        is running, so a newly seen system can be tied to it."""
        if not self.enabled or not update:
            return
        now = time.time() if now is None else now
        sys_ = op25_client.p25_system(update)
        ident = identity(sys_)
        if ident is None:
            self._end_stale(now, force=False)
            return
        if ident != self._ident:
            # Different system (learn mode retuned, or a new saved system):
            # close out calls from the old one first.
            self._end_stale(now, force=True)
            self._ident = ident
            self.lsys_id = None
            self._site_key = None
        self._seen_at = now

        if self.lsys_id is None or now - self._system_at >= SYSTEM_EVERY or link_to != self._link_to:
            self._link_to = link_to
            self.lsys_id = self.store.learned_system(*ident, now=now, source=source, link_to=link_to)
            self._system_at = now
            self._site_key = None
            self._adjacent_key = None
        site = site_of(sys_)
        if site:
            key = (site["rfss"], site["site"], site["cc"], tuple(site["alt"]), site["nac"])
            if key != self._site_key:
                self.store.learned_site(self.lsys_id, site["rfss"], site["site"], site["cc"], site["alt"],
                                        "decoded", now=now, verified=True, decode_rate=decode_rate,
                                        nac=site["nac"])
                self._site_key = key
        adjacent = [a for a in adjacent_sites(sys_)
                    if not site or (a["rfss"], a["site"]) != (site["rfss"], site["site"])]
        key = tuple((a["rfss"], a["site"], a["cc"]) for a in adjacent)
        if key != self._adjacent_key:
            for a in adjacent:
                self.store.learned_site(self.lsys_id, a["rfss"], a["site"], a["cc"], [], "adjacent", now=now)
            self._adjacent_key = key

        hour = time.localtime(now).tm_hour
        for tgid, g in grants(update).items():
            live = self._live.get(tgid)
            if live is None:
                live = self._live[tgid] = _Live(started=now, last=now)
                self.store.learned_call(self.lsys_id, tgid, now, hour)
            live.last = now
            live.followed |= g["followed"]
            live.encrypted |= g["encrypted"]
            live.units |= g["units"]
        self._end_stale(now, force=False)

    def flush(self) -> None:
        """Close out every call in progress (OP25 is about to go away)."""
        self._end_stale(time.time(), force=True)

    def _end_stale(self, now: float, force: bool) -> None:
        for tgid, live in list(self._live.items()):
            if force or now - live.last >= HANG_SECONDS:
                del self._live[tgid]
                if self.lsys_id is not None:
                    self.store.learned_call_end(self.lsys_id, tgid, live.last,
                                                live.encrypted if live.followed else None,
                                                sorted(live.units))
