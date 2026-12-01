"""
Decode-quality meter.

RTL-SDR dongles don't report a real signal level, so instead of RSSI we show
how well OP25 is decoding the control channel, which is what actually tells
you whether the antenna is in a good spot:

  - TSBK rate: control-channel messages decoded per second. OP25 multi_rx
    puts a running count in trunk_update's "top_line" ("... tsbks 12345");
    older rx.py builds and the mock may send an integer "tsbks" field.
  - Silence: seconds since the last decoded message ("last_tsbk").
  - Tuning error: the control receiver's FLL frequency error in Hz
    (channel_update "error"), when multi_rx is tracking it.

A busy, clean P25 Phase 1 control channel decodes roughly 30-40 TSBKs/s.
The default thresholds can be tuned per site with SQUELCH_SIGNAL_GOOD and
SQUELCH_SIGNAL_FAIR (TSBKs per second) in squelch.env.

With one dongle, OP25 leaves the control channel to follow voice calls, so
the rate drops to zero during every call. The meter holds its last reading
("paused") while that happens instead of flashing red. The first reading
back on the control channel is only a baseline: last_tsbk still dates from
before the call then, so it would read as "no control channel".
"""

from __future__ import annotations

import os
import re
import time
from collections import deque
from typing import Any, Optional

from . import op25_client

_TSBKS_IN_TEXT = re.compile(r"\btsbks\s+(\d+)")


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


GOOD_RATE = _env_float("SQUELCH_SIGNAL_GOOD", 25.0)
FAIR_RATE = _env_float("SQUELCH_SIGNAL_FAIR", 10.0)
FULL_SCALE = max(40.0, GOOD_RATE * 1.4)   # rate that fills the bar
SILENT_AFTER = 3.0        # seconds with no TSBK => no control channel
TUNING_WARN_HZ = 1200     # FLL error beyond this downgrades good -> fair

RATE_WINDOW = 5.0         # seconds of samples the rate is computed over
HISTORY_STEP = 10.0       # one history point every 10 s
HISTORY_POINTS = 360      # one hour


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def tsbk_count(update: Optional[list]) -> Optional[int]:
    """Running count of decoded control-channel messages, or None."""
    sys_ = op25_client.p25_system(update)
    if not sys_:
        return None
    if _num(sys_.get("tsbks")):
        return int(sys_["tsbks"])
    m = _TSBKS_IN_TEXT.search(str(sys_.get("top_line") or ""))
    return int(m.group(1)) if m else None


def last_tsbk(update: Optional[list]) -> Optional[float]:
    sys_ = op25_client.p25_system(update) or {}
    v = sys_.get("last_tsbk")
    return float(v) if _num(v) and v > 0 else None


def control_receiver(update: Optional[list]) -> Optional[dict]:
    """The receiver decoding the control channel right now, if any."""
    chans = op25_client.channels(update)
    for ch in chans:
        if ch.get("tag") == op25_client.CONTROL_TAG:
            return ch
    if len(chans) == 1 and not chans[0].get("tgid"):
        return chans[0]       # single dongle, parked on the control channel
    return None


def control_paused(update: Optional[list]) -> bool:
    """True when the only receiver has left the control channel for a call."""
    chans = op25_client.channels(update)
    return bool(chans) and control_receiver(update) is None


def classify(rate: Optional[float], silent_for: Optional[float],
             error_hz: Optional[float]) -> str:
    """'good' | 'fair' | 'poor' | 'none' (no data yet)."""
    if silent_for is not None and silent_for > SILENT_AFTER:
        return "poor"
    if rate is None:
        return "none"
    if rate >= GOOD_RATE:
        level = "good"
    elif rate >= FAIR_RATE:
        level = "fair"
    else:
        level = "poor"
    if level == "good" and error_hz is not None and abs(error_hz) > TUNING_WARN_HZ:
        level = "fair"
    return level


class SignalMeter:
    """Turns successive multi_rx update replies into a decode-quality reading."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._samples: deque = deque()          # (t, tsbk count)
        self._last: dict = self._empty()
        self._bucket: list[float] = []           # rates since the last history point
        self._bucket_levels: list[str] = []
        self._next_point: Optional[float] = None
        self._resuming = False                   # first sample after a pause
        self.history: deque = deque(maxlen=HISTORY_POINTS)

    @staticmethod
    def _empty() -> dict:
        return {"level": "none", "rate": None, "pct": 0, "silent_for": None,
                "error_hz": None, "ppm": None, "paused": False, "at": None}

    def reset(self) -> None:
        self._samples.clear()

    def update(self, update: Optional[list]) -> dict:
        now = self._clock()
        if update is None:
            self.reset()
            reading = dict(self._empty(), level="none", at=now, offline=True)
            self._last = reading
            self._record(now, None, "none")
            return reading

        if control_paused(update):
            # One dongle, off on a voice call: keep the last reading.
            self.reset()
            self._resuming = True
            reading = dict(self._last, paused=True, at=now)
            self._last = reading
            return reading

        count = tsbk_count(update)
        if self._resuming:
            # Back on the control channel: take this sample as the baseline
            # and keep showing "paused" until the next poll.
            self._resuming = False
            if count is not None:
                self._samples.append((now, count))
            reading = dict(self._last, paused=True, at=now)
            self._last = reading
            return reading
        if count is not None:
            if self._samples and count < self._samples[-1][1]:
                self._samples.clear()            # OP25 restarted
            self._samples.append((now, count))
            while len(self._samples) > 2 and now - self._samples[0][0] > RATE_WINDOW:
                self._samples.popleft()

        rate = None
        if len(self._samples) >= 2:
            (t0, c0), (t1, c1) = self._samples[0], self._samples[-1]
            if t1 - t0 >= 0.8:
                rate = round((c1 - c0) / (t1 - t0), 1)

        last = last_tsbk(update)
        silent_for = round(max(0.0, now - last), 1) if last else None

        rx = control_receiver(update) or {}
        error_hz = rx.get("error") if _num(rx.get("error")) else None
        ppm = rx.get("ppm") if _num(rx.get("ppm")) else None

        level = classify(rate, silent_for, error_hz)
        if level == "poor" and silent_for is not None and silent_for > SILENT_AFTER:
            rate = 0.0
        pct = 0 if rate is None else max(0, min(100, round(100 * rate / FULL_SCALE)))
        reading = {"level": level, "rate": rate, "pct": pct, "silent_for": silent_for,
                   "error_hz": error_hz, "ppm": ppm, "paused": False, "at": now}
        self._last = reading
        self._record(now, rate, level)
        return reading

    @property
    def current(self) -> dict:
        return self._last

    def _record(self, now: float, rate: Optional[float], level: str) -> None:
        """Fold readings into one history point per HISTORY_STEP seconds."""
        if self._next_point is None:
            self._next_point = now + HISTORY_STEP
        if rate is not None:
            self._bucket.append(rate)
        self._bucket_levels.append(level)
        if now < self._next_point:
            return
        order = ["none", "poor", "fair", "good"]
        # A point shows the average rate and the worst level seen in its step,
        # so a short dropout still shows up on the graph.
        known = [lv for lv in self._bucket_levels if lv != "none"]
        worst = min(known, key=order.index) if known else "none"
        avg = round(sum(self._bucket) / len(self._bucket), 1) if self._bucket else None
        self.history.append({"t": round(self._next_point), "rate": avg, "level": worst})
        self._bucket, self._bucket_levels = [], []
        # Skip ahead over any gap (no polls) rather than emitting empty points.
        while self._next_point <= now:
            self._next_point += HISTORY_STEP

    def snapshot(self) -> dict:
        return {
            "current": self._last,
            "history": list(self.history),
            "step": HISTORY_STEP,
            "thresholds": {"good": GOOD_RATE, "fair": FAIR_RATE, "full_scale": FULL_SCALE,
                           "silent_after": SILENT_AFTER, "tuning_warn_hz": TUNING_WARN_HZ},
        }
