"""
DMR calls while they are still on the air, from SDRTrunk's call event logs.

SDRTrunk only uploads a call once it ends (sdrtrunk.py), and it has no live
API. But with call event logging turned on in the playlist it appends a CSV
row to <home>/SDRTrunk/event_logs/<time>_<Hz>_Hz_<channel>_call_events.log
every time a call's details update (several times a second while someone is
talking, flushed at once), all rows of one call sharing an EVENT_ID:

    TIMESTAMP,DURATION_MS,PROTOCOL,EVENT,FROM,TO,CHANNEL_NUMBER,FREQUENCY,TIMESLOT,DETAILS,EVENT_ID

Tailing those files gives Monitor a live "DMR on air" line, and Status the
time SDRTrunk last decoded anything (the closest thing to OP25's decode meter:
SDRTrunk reports no decode quality). A call counts as over once its rows stop
for END_AFTER seconds. Old log files are pruned.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

log = logging.getLogger("squelch.sdrtrunk_live")

END_AFTER = 2.0              # s without a row = the call is over
POLL = 0.5
KEEP_DAYS = 2                # event logs older than this are deleted
MAX_READ = 256 * 1024        # per file per poll (a backlog after a pause is skipped)
VOICE_EVENTS = {"call", "group call", "patch call", "unit to unit call", "telephone call",
                "encrypted call", "encrypted group call", "encrypted patch call",
                "encrypted unit to unit call", "encrypted telephone call"}
_LAST_NUM = re.compile(r"(\d+)\D*$")


def _num(cell: str) -> Optional[int]:
    """'[AA Ops 110] (110)' -> 110, '4021' -> 4021, '' -> None."""
    m = _LAST_NUM.search(cell or "")
    return int(m.group(1)) if m else None


def parse_row(row: list[str]) -> Optional[dict]:
    """One CSV row -> {event_id, tgid, src, freq, slot, encrypted}, or None if
    it isn't a voice call (data, registrations, the header)."""
    if len(row) < 11:
        return None
    event = row[3].strip().lower()
    if event not in VOICE_EVENTS:
        return None
    tgid = _num(row[5])
    if not tgid:
        return None
    try:
        freq = int(round(float(row[7]) * 1e6)) if row[7].strip() else None
    except ValueError:
        freq = None
    return {"event_id": row[10].strip() or f"{row[0]}|{tgid}", "tgid": tgid, "src": _num(row[4]),
            "freq": freq, "slot": row[8].strip(), "encrypted": event.startswith("encrypted"),
            "group": "group" in event or "patch" in event}


def system_for_file(name: str, systems: list[str]) -> Optional[str]:
    """Which DMR system a log file belongs to: its channel is named after the
    system (sdrtrunk.build_playlist). With one system, everything is its."""
    rest = name.split("_Hz_", 1)[-1]
    for s in systems:
        if rest.startswith(_fs_name(s)):
            return s
    return systems[0] if len(systems) == 1 else None


def _fs_name(s: str) -> str:
    # SDRTrunk's StringUtils.replaceIllegalCharacters, near enough.
    return re.sub(r'[\\/:*?"<>|#%&{}$!\'@+`=]', "-", s)


class LiveCalls:
    def __init__(self, log_dir: Path, systems: Callable[[], list[str]],
                 on_change: Optional[Callable[[list[dict]], Awaitable[None]]] = None,
                 tag: Callable[[str, int], tuple[str, bool]] = lambda sys_, tg: ("", False),
                 clock: Callable[[], float] = time.monotonic):
        """tag(system, tgid) -> (name, hidden): hidden calls (locked out or
        muted in sdrtrunk.json) are left out of the live list."""
        self.dir = log_dir
        self.systems = systems
        self.on_change = on_change
        self.tag = tag
        self.clock = clock
        self._offsets: dict[Path, int] = {}
        self._calls: dict[str, dict] = {}
        self._shown: list = []
        self.last_activity: Optional[float] = None      # wall time of the newest row
        self.rows = 0
        self._last_prune = 0.0

    def current(self) -> list[dict]:
        return [{k: v for k, v in c.items() if k != "seen"} for c in
                sorted(self._calls.values(), key=lambda c: c["since"])]

    def status(self) -> dict:
        return {"on_air": self.current(), "last_activity": self.last_activity, "rows": self.rows}

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.poll)
                await self._maybe_notify()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("sdrtrunk live calls")
            await asyncio.sleep(POLL)

    def poll(self) -> None:
        now = self.clock()
        systems = self.systems()
        try:
            files = [p for p in self.dir.glob("*_call_events.log")] if self.dir.is_dir() else []
        except OSError:
            files = []
        for p in files:
            try:
                st = p.stat()
            except OSError:
                continue
            if p not in self._offsets:
                # A file we haven't seen: start at its end unless it is brand new,
                # so an old backlog doesn't replay as "on air".
                self._offsets[p] = st.st_size if time.time() - st.st_mtime > END_AFTER else 0
            off = self._offsets[p]
            if st.st_size < off:
                off = 0                                   # replaced
            if st.st_size == off:
                continue
            if st.st_size - off > MAX_READ:
                off = st.st_size - MAX_READ
            with p.open("rb") as f:
                f.seek(off)
                chunk = f.read(st.st_size - off)
            end = chunk.rfind(b"\n") + 1                  # whole lines only
            self._offsets[p] = off + end
            system = system_for_file(p.name, systems)
            if system is None:
                continue
            self._read(chunk[:end].decode("utf-8", "replace"), system, now)
        for k in [k for k, c in self._calls.items() if now - c["seen"] > END_AFTER]:
            del self._calls[k]
        self._offsets = {p: o for p, o in self._offsets.items() if p in files}
        if now - self._last_prune > 3600:
            self._last_prune = now
            self.prune()

    def _read(self, text: str, system: str, now: float) -> None:
        for row in csv.reader(io.StringIO(text)):
            self.rows += 1
            self.last_activity = time.time()
            c = parse_row(row)
            if not c:
                continue
            name, hidden = self.tag(system, c["tgid"])
            if hidden:
                continue
            key = f"{system}|{c['event_id']}"
            prev = self._calls.get(key)
            c.update(system=system, tag=name, seen=now, since=prev["since"] if prev else time.time())
            c.pop("event_id")
            self._calls[key] = c

    async def _maybe_notify(self) -> None:
        shown = [(c["system"], c["tgid"], c["src"], c["freq"]) for c in self.current()]
        if shown != self._shown:
            self._shown = shown
            if self.on_change:
                await self.on_change(self.current())

    def prune(self) -> None:
        cutoff = time.time() - KEEP_DAYS * 86400
        try:
            for p in self.dir.glob("*.log"):
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
        except OSError:
            pass
