#!/usr/bin/env python3
"""
Stand-in for rtl_fm in local dev. Writes s16le mono PCM to stdout: a short
tone burst every few seconds (pitch follows the tuned frequency) and nothing
in between, like rtl_fm with squelch closed.

    RTL_FM_BIN=scripts/mock_rtl_fm.py uvicorn server.main:app --port 8888
"""
import math
import struct
import sys
import time

args = sys.argv[1:]
freq = int(args[args.index("-f") + 1]) if "-f" in args else 146_520_000
rate = 32000 if "wbfm" in args else 12000
if "-d" in args and args[args.index("-d") + 1] == "busy":
    print("usb_claim_interface error -6", file=sys.stderr)
    print("Failed to open rtlsdr device #0.", file=sys.stderr)
    sys.exit(1)

print(f"Mock rtl_fm tuned to {freq} Hz, {rate} S/s", file=sys.stderr, flush=True)
tone = 300 + (freq // 1000) % 900
out = sys.stdout.buffer
block = rate // 10
n = 0
try:
    while True:
        cycle = time.time() % 5
        if cycle < 2:                                   # 2s "transmission"
            out.write(b"".join(
                struct.pack("<h", int(6000 * math.sin(2 * math.pi * tone * (n + i) / rate)))
                for i in range(block)))
            out.flush()
            n += block
        time.sleep(0.1)
except (BrokenPipeError, KeyboardInterrupt):
    pass
