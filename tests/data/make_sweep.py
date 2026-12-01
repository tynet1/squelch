"""Writes tests/data/sweep_800.csv, a small rtl_power capture with known
contents (rerun to regenerate; seeded so it never changes):

  851.0125  P25 control channel, always on, +25 dB
  851.5125  second control channel, weak (+12 dB), missed in 1 of 8 passes
  852.0000  voice channel, on in 3 of 8 passes
  852.3000-852.4000  100 kHz wide junk, always on
  852.7625  narrow pager-like carrier on in every pass, +30 dB
  noise floor around -30 dB, +-1.5 dB

Replace with a real gobox capture from the learn-mode spike when there is one.
"""
import random
from pathlib import Path

random.seed(25)
LO, HI, STEP, HOP = 851_000_000, 853_000_000, 6250, 500_000
lines = []
for p in range(8):
    stamp = f"2026-12-01, 19:{20 + p:02d}:00"
    for low in range(LO, HI, HOP):
        dbs = []
        for i in range(HOP // STEP):
            f = low + i * STEP
            db = -30 + random.uniform(-1.5, 1.5)
            if abs(f - 851_012_500) <= STEP:
                db += 25 - (6 if abs(f - 851_012_500) > STEP / 2 else 0)
            if abs(f - 851_512_500) <= STEP / 2 and p != 4:
                db += 12
            if abs(f - 852_000_000) <= STEP and p in (1, 2, 6):
                db += 20
            if 852_300_000 <= f <= 852_400_000:
                db += 15
            if abs(f - 852_762_500) <= STEP / 2:
                db += 30
            dbs.append(f"{db:.2f}")
        lines.append(f"{stamp}, {low}, {low + HOP}, {STEP:.2f}, 1024, " + ", ".join(dbs))
Path(__file__).with_name("sweep_800.csv").write_text("\n".join(lines) + "\n")
