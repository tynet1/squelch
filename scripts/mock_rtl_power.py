#!/usr/bin/env python3
"""
Stand-in for rtl_power when developing learn mode against the mock OP25
(no dongle needed). Accepts the arguments Squelch passes
(-d -f lo:hi:step -i secs -e secs [-p ppm] [-g gain] -) and prints the same
CSV rtl_power does, one pass every -i seconds, with carriers at:

  851.0125  the mock's control channel (always on, strong)
  851.2625  its secondary control channel (always on)
  852.0125  an adjacent site's control channel (always on, weak)
  852.7625  a pager (always on: the OP25 check rules it out)
  852.3375  a voice channel (on now and then)
  770.15625 a 700 MHz carrier OP25 can't decode

Use: RTL_POWER_BIN=/path/to/squelch/scripts/mock_rtl_power.py (it is run
directly, so it must stay executable).
"""
import argparse
import random
import sys
import time

CARRIERS = [(851_012_500, 28, 1.0), (851_262_500, 22, 1.0), (852_012_500, 13, 1.0),
            (852_762_500, 30, 1.0), (852_337_500, 20, 0.3), (770_156_250, 18, 1.0)]

ap = argparse.ArgumentParser()
ap.add_argument("-d"); ap.add_argument("-f"); ap.add_argument("-i", type=float, default=2)
ap.add_argument("-e", default="10s"); ap.add_argument("-p"); ap.add_argument("-g")
ap.add_argument("out", nargs="?", default="-")
a = ap.parse_args()
lo, hi, step = a.f.split(":")
lo, hi = float(lo.rstrip("M")) * 1e6, float(hi.rstrip("M")) * 1e6
step = int(float(step.rstrip("k")) * (1000 if step.endswith("k") else 1))
passes = max(1, round(float(a.e.rstrip("s")) / a.i))
hop = 2_000_000
for p in range(passes):
    stamp = time.strftime("%Y-%m-%d, %H:%M:%S")
    on = [(f, db) for f, db, duty in CARRIERS if random.random() < duty]
    low = lo
    while low < hi:
        top = min(low + hop, hi)
        dbs = []
        f = low
        while f < top:
            db = -32 + random.uniform(-1.5, 1.5)
            for cf, boost in on:
                if abs(f - cf) < step:
                    db += boost * (1 if abs(f - cf) < step / 2 else 0.5)
            dbs.append(f"{db:.2f}")
            f += step
        print(f"{stamp}, {int(low)}, {int(top)}, {step:.2f}, 1024, " + ", ".join(dbs), flush=True)
        time.sleep(a.i / max(1, (hi - lo) / hop))
        low = top
