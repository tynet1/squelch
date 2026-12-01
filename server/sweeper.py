"""
Sweeper: find always-on carriers with rtl_power (learn mode, stage 1).

rtl_power hops across a band and prints one CSV line per hop:

    date, time, Hz low, Hz high, Hz step, samples, dB, dB, dB, ...

Every hop of one pass carries the same date/time, so a new timestamp (or a
hop that starts below the previous one) begins the next pass.

A P25 control channel transmits without a break, while voice channels and
analog talk come and go. So a candidate is a narrow carrier that stands
well above the band's noise floor in nearly every pass:

  - per pass, the noise floor is the median of all bins
  - a bin is "on" when it is at least ON_DB above that floor
  - neighbouring "on" bins merge into one peak; peaks wider than MAX_WIDTH_HZ
    (broadband junk, a TV or LTE carrier) are dropped
  - each peak snaps to the nearest RASTER_HZ channel
  - a channel's duty is the share of passes it was on in; DUTY_MIN or more
    makes it a candidate, strongest margin first

The dongle's ppm correction from sdr.json is passed to rtl_power, so the
frequencies already line up with what OP25 will tune.
"""

from __future__ import annotations

import asyncio
import os
import re
import statistics
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

RTL_POWER_BIN = os.getenv("RTL_POWER_BIN", "rtl_power")

BIN_HZ = 6250            # rtl_power bin width
RASTER_HZ = 6250         # P25 channels sit on a 6.25 kHz raster
ON_DB = 10.0             # above the pass's noise floor
MAX_WIDTH_HZ = 25000     # wider peaks are not a P25 channel
DUTY_MIN = 0.8           # on in at least this share of passes
MIN_PASSES = 3


@dataclass
class Pass:
    """One sweep across the band: {bin centre Hz: dB}."""
    stamp: str
    bins: dict[int, float] = field(default_factory=dict)


@dataclass
class Candidate:
    freq_hz: int
    margin_db: float          # mean dB above the floor while on
    power_db: float           # mean absolute dB while on
    duty: float               # share of passes on
    width_hz: int

    @property
    def freq_mhz(self) -> float:
        return round(self.freq_hz / 1e6, 6)

    def as_dict(self) -> dict:
        return {"freq_mhz": self.freq_mhz, "power_db": round(self.power_db, 1),
                "margin_db": round(self.margin_db, 1), "duty": round(self.duty, 2),
                "width_khz": round(self.width_hz / 1000, 2)}


def parse_line(line: str) -> Optional[tuple[str, int, int, float, list[float]]]:
    """(stamp, low Hz, high Hz, step Hz, [dB...]) or None for junk."""
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 7:
        return None
    try:
        low, high, step = int(float(parts[2])), int(float(parts[3])), float(parts[4])
        dbs = [float(x) for x in parts[6:] if x not in ("", "nan", "-nan")]
    except ValueError:
        return None
    if step <= 0 or not dbs:
        return None
    return f"{parts[0]} {parts[1]}", low, high, step, dbs


class PassCollector:
    """Feeds rtl_power lines in, hands out finished passes."""

    def __init__(self):
        self.current: Optional[Pass] = None
        self.last_low: Optional[int] = None
        self.passes: list[Pass] = []

    def feed(self, line: str) -> Optional[Pass]:
        """Returns a pass when this line starts the next one."""
        parsed = parse_line(line)
        if not parsed:
            return None
        stamp, low, high, step, dbs = parsed
        done = None
        if self.current is not None and (stamp != self.current.stamp or
                                         (self.last_low is not None and low <= self.last_low)):
            done = self.finish()
        if self.current is None:
            self.current = Pass(stamp)
        self.last_low = low
        for i, db in enumerate(dbs):
            centre = int(round(low + i * step))     # rtl_power: bin i sits at low + i*step
            self.current.bins[centre] = db
        return done

    def finish(self) -> Optional[Pass]:
        done, self.current, self.last_low = self.current, None, None
        if done and done.bins:
            self.passes.append(done)
            return done
        return None

    def progress(self, lo_hz: float, hi_hz: float) -> float:
        """How far through the band the pass in progress is, 0..1."""
        if not self.current or not self.current.bins or hi_hz <= lo_hz:
            return 0.0
        return max(0.0, min(1.0, (max(self.current.bins) - lo_hz) / (hi_hz - lo_hz)))


def parse_csv(lines: Iterable[str]) -> list[Pass]:
    c = PassCollector()
    for line in lines:
        c.feed(line)
    c.finish()
    return c.passes


def _peaks(p: Pass) -> tuple[float, list[tuple[int, int, float]]]:
    """(noise floor, [(centre Hz, width Hz, peak dB)]) for one pass."""
    freqs = sorted(p.bins)
    if not freqs:
        return 0.0, []
    floor = statistics.median(p.bins.values())
    peaks: list[tuple[int, int, float]] = []
    run: list[int] = []

    def close():
        if run:
            top = max(run, key=lambda x: p.bins[x])
            peaks.append((top, run[-1] - run[0] + BIN_HZ, p.bins[top]))
            run.clear()

    for f in freqs:
        if p.bins[f] < floor + ON_DB:
            close()
            continue
        if run and f - run[-1] > BIN_HZ * 1.5:
            close()
        run.append(f)
    close()
    return floor, peaks


def snap(hz: float, raster: int = RASTER_HZ) -> int:
    return int(round(hz / raster) * raster)


def find_candidates(passes: list[Pass], duty_min: float = DUTY_MIN) -> list[Candidate]:
    """Narrow carriers on in nearly every pass, strongest first."""
    if len(passes) < MIN_PASSES:
        duty_min = 1.0           # too few passes to tolerate a miss
    seen: dict[int, list[tuple[float, float, int]]] = {}
    for p in passes:
        floor, peaks = _peaks(p)
        hits = {}
        for centre, width, db in peaks:
            if width > MAX_WIDTH_HZ:
                continue
            ch = snap(centre)
            if ch not in hits or db > hits[ch][1]:
                hits[ch] = (db - floor, db, width)
        for ch, hit in hits.items():
            seen.setdefault(ch, []).append(hit)
    out = []
    n = len(passes) or 1
    for ch, hits in seen.items():
        duty = len(hits) / n
        if duty + 1e-9 < duty_min:
            continue
        out.append(Candidate(ch, statistics.mean(h[0] for h in hits), statistics.mean(h[1] for h in hits),
                             duty, max(h[2] for h in hits)))
    # A carrier sitting right between two raster points can show up on both;
    # keep the stronger of channels closer than one raster step apart.
    out.sort(key=lambda c: -c.margin_db)
    kept: list[Candidate] = []
    for c in out:
        if all(abs(c.freq_hz - k.freq_hz) > RASTER_HZ for k in kept):
            kept.append(c)
    return kept


def gain_db(gain: str) -> Optional[float]:
    """sdr.json gain ("LNA:39", "40", "") as rtl_power's -g dB, None = auto."""
    m = re.search(r"(\d+(?:\.\d+)?)", str(gain or ""))
    return float(m.group(1)) if m else None


def rtl_power_cmd(device: str, lo_mhz: float, hi_mhz: float, passes: int, ppm: float = 0,
                  gain: Optional[float] = None, interval: int = 2) -> list[str]:
    cmd = [RTL_POWER_BIN, "-d", device or "0", "-f", f"{lo_mhz}M:{hi_mhz}M:{BIN_HZ}",
           "-i", str(interval), "-e", f"{passes * interval}s"]
    if ppm:
        cmd += ["-p", str(int(round(ppm)))]
    if gain is not None:
        cmd += ["-g", f"{gain:g}"]
    return cmd + ["-"]


async def sweep(device: str, lo_mhz: float, hi_mhz: float, passes: int, ppm: float = 0,
                gain: Optional[float] = None,
                on_progress: Optional[Callable[[float, int], None]] = None,
                save_to: Optional[str] = None, interval: int = 2) -> list[Pass]:
    """Run rtl_power over one band and return its passes. on_progress(done,
    passes) is called as hops come in. save_to keeps the raw CSV."""
    cmd = rtl_power_cmd(device, lo_mhz, hi_mhz, passes, ppm, gain, interval)
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    collector = PassCollector()
    raw = open(save_to, "w") if save_to else None
    lo_hz, hi_hz = lo_mhz * 1e6, hi_mhz * 1e6
    try:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode(errors="replace")
            if raw:
                raw.write(text)
            collector.feed(text)
            if on_progress:
                on_progress(collector.progress(lo_hz, hi_hz), len(collector.passes))
        collector.finish()
        rc = await proc.wait()
        if rc != 0 and not collector.passes:
            err = (await proc.stderr.read()).decode(errors="replace").strip().splitlines() if proc.stderr else []
            raise RuntimeError(f"rtl_power failed ({rc}): {err[-1] if err else 'no output'}")
        if on_progress:
            on_progress(1.0, len(collector.passes))
        return collector.passes
    finally:
        if raw:
            raw.close()
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
