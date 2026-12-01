#!/usr/bin/env python3
"""
Mock of boatbod OP25 multi_rx.py for local development, speaking the same
protocols Squelch uses against the real thing:

  HTTP  POST /   JSON command list (the http terminal):
                 update -> [trunk_update, channel_update]
                 hold / skip / lockout / reload -> [{"json_type": "ok"}]
        GET  *   404, like multi_rx (it only serves static files)
  UDP   voice audio to udp://127.0.0.1:23456 while a call is up: one datagram
        per 20 ms (320 bytes of s16le 8 kHz mono), then a 2-byte DRAIN flag
        (0x0000) when the call ends. Same framing as op25_audio.cc.

Calls follow a dual-dongle layout: receiver 0 is pinned to the control
channel, receiver 1 hops to voice. A call lasts 5-9 s, with 2-4 s idle between.

Run: python3 scripts/mock_op25.py [--http-port 8080] [--audio udp://127.0.0.1:23456]

Watchdog testing:
  GET /_mock/hang     freeze the control channel (last_tsbk stops advancing)
  GET /_mock/unhang   resume decoding

Signal meter testing (control-channel decode rate, TSBKs per second):
  GET /_mock/signal?rate=34      steady rate (34/s is a clean channel)
  GET /_mock/signal?rate=wander  drift between poor and good over ~2 minutes
  or start with --signal 12 / --signal wander

Emergency testing:
  GET /_mock/emergency   the current call (or the next one) is an emergency call
"""

import argparse
import json
import math
import random
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TALKGROUPS = [
    (11001, "Fire Dispatch"),
    (11002, "Fire TAC 1"),
    (11003, "Fire TAC 2"),
    (21001, "Police Main"),
    (21002, "Police TAC 1"),
    (21003, "Detective Ops"),
    (31001, "EMS Dispatch"),
    (31002, "EMS TAC"),
    (41001, "Public Works"),
    # Not in any tags file: they show up under Groups → Unknown.
    (51001, None),
    (51002, None),
    (61001, None),          # always encrypted
]
TAGS = {tg: tag for tg, tag in TALKGROUPS if tag}
ENCRYPTED = {61001}

SYSNAME  = "Demo County P25"
CC_FREQ  = 851012500
VOICE_FREQS = [852337500, 853112500, 854587500]
NAC, WACN, SYSID = 0x293, 0xBEE00, 0x293
RFSS, SITE = 1, 3
SECONDARY_CC = 851262500
# Other sites of the system, as the control channel announces them
# (OP25's adjacent_data: keyed by control channel frequency in Hz).
ADJACENT = {
    852012500: {"rfid": 1, "stid": 4, "uplink": 807012500, "table": 0},
    853587500: {"rfid": 2, "stid": 1, "uplink": 808587500, "table": 0},
}

FRAME_SAMPLES = 160                 # 20 ms @ 8 kHz, as OP25 sends
FRAME_SECONDS = FRAME_SAMPLES / 8000
DRAIN = struct.pack("<h", 0)

lock = threading.Lock()
state = {
    "hung": False,
    "last_tsbk": time.time(),
    "tsbks": 0,
    "tsbk_acc": 0.0,       # fractional TSBKs not yet counted
    "tsbk_t": time.time(),
    "signal": 34.0,        # TSBKs/s, or "wander"
    "error_hz": 0.0,       # control receiver's FLL error, random walk
    "call": None,          # {"tgid", "freq", "src", "until"}
    "idle_until": time.time() + 1,
    "hold_tgid": None,
    "blacklist": set(),
    "emergency_next": False,   # flag the next call as a P25 emergency
    "bg": None,            # a call OP25 sees granted but doesn't follow
}


def _pick_tgid():
    if state["hold_tgid"]:
        return state["hold_tgid"]
    choices = [tg for tg, _ in TALKGROUPS if tg not in state["blacklist"]]
    return random.choice(choices) if choices else None


def tick():
    """Advance the simulated system to now. Call with `lock` held."""
    now = time.time()
    dt, state["tsbk_t"] = now - state["tsbk_t"], now
    if not state["hung"]:
        state["tsbk_acc"] += max(0.0, signal_rate(now)) * dt
        n = int(state["tsbk_acc"])
        if n:
            state["tsbk_acc"] -= n
            state["tsbks"] += n
            state["last_tsbk"] = now - random.uniform(0, 0.05)
    state["error_hz"] = max(-900.0, min(900.0, state["error_hz"] + random.gauss(0, 40) * dt))
    call = state["call"]
    if call and (now >= call["until"] or state["hung"]):
        end_call(now)
    elif call is None and now >= state["idle_until"] and not state["hung"]:
        tgid = _pick_tgid()
        if tgid:
            state["call"] = {
                "tgid": tgid,
                "freq": random.choice(VOICE_FREQS),
                "src": random.randint(1000000, 9999999),
                "until": now + random.uniform(5, 9),
                "emergency": state["emergency_next"],
            }
            state["emergency_next"] = False
    bg = state["bg"]
    if bg and now >= bg["until"]:
        state["bg"] = None
    elif bg is None and not state["hung"] and random.random() < 0.02:
        choices = [tg for tg, _ in TALKGROUPS if tg not in state["blacklist"]]
        state["bg"] = {"tgid": random.choice(choices), "freq": random.choice(VOICE_FREQS),
                       "src": random.randint(1000000, 9999999), "until": now + random.uniform(3, 6)}


def signal_rate(now):
    """TSBKs per second the simulated control channel decodes right now."""
    sig = state["signal"]
    if sig == "wander":
        # Slow swing from ~4/s (antenna in a bad spot) to ~38/s.
        base = 21 + 17 * math.sin(2 * math.pi * now / 120)
    else:
        base = float(sig)
    return base * random.uniform(0.9, 1.1) if base > 0 else 0.0


def end_call(now=None):
    state["call"] = None
    state["idle_until"] = (now or time.time()) + random.uniform(2, 4)


def multi_rx_update():
    with lock:
        tick()
        call = state["call"]
        hold = state["hold_tgid"]
        trunk = {
            "json_type": "trunk_update",
            "0": {
                "type": "p25", "system": SYSNAME, "rxchan": CC_FREQ,
                "nac": NAC, "wacn": WACN, "sysid": SYSID, "syid": SYSID,
                "rfid": RFSS, "stid": SITE, "txchan": CC_FREQ - 45000000,
                "secondary": [SECONDARY_CC],
                "last_tsbk": state["last_tsbk"],
                "top_line": f"P25  System {WACN:X}-{SYSID:X}  Site {RFSS}.{SITE}  NAC {NAC:X}  "
                            f"CC {CC_FREQ/1e6:f}  tsbks {state['tsbks']}",
                "frequency_data": frequency_data(call),
                "adjacent_data": {str(f): d for f, d in ADJACENT.items()},
            },
            "nac": 0,
        }
        voice_tgid = hold or (call["tgid"] if call else None)
        chans = {
            "json_type": "channel_update",
            "channels": ["0", "1"],
            "0": {"name": "Control", "freq": CC_FREQ, "tdma": None, "tgid": None,
                  "tag": "Control Channel", "system": SYSNAME, "srcaddr": 0, "srctag": "",
                  "encrypted": 0, "emergency": 0, "hold_tgid": 0, "msgqid": 0,
                  "error": int(state["error_hz"]), "ppm": 0.0},
            "1": {"name": "Voice", "freq": call["freq"] if call else 0, "tdma": None,
                  "tgid": voice_tgid,
                  "tag": TAGS.get(voice_tgid, f"Talkgroup {voice_tgid}") if voice_tgid else "Idle",
                  "system": SYSNAME, "srcaddr": call["src"] if call else 0, "srctag": "",
                  "encrypted": 1 if call and call["tgid"] in ENCRYPTED else 0,
                  "emergency": 1 if call and call.get("emergency") else 0,
                  "hold_tgid": hold or 0, "msgqid": 1,
                  "error": int(state["error_hz"] * 0.8) if call else None, "ppm": 0.0},
        }
        return [trunk, chans]


def frequency_data(call):
    """Grants on the control channel, like tk_p25: tgids as strings, "" idle."""
    out = {str(CC_FREQ): {"type": "control", "tgids": [], "srcaddrs": []}}
    for c in (call, state["bg"]):
        if c:
            out[str(c["freq"])] = {"type": "voice", "tgids": [str(c["tgid"]), str(c["tgid"])],
                                   "srcaddrs": [c["src"], c["src"]], "last_activity": "  Now"}
    return out


def ui_command(cmd, arg1):
    with lock:
        call = state["call"]
        if cmd == "hold":
            if arg1 > 0:
                state["hold_tgid"] = arg1
                if call and call["tgid"] != arg1:
                    end_call()
            elif state["hold_tgid"] is None:
                if call:
                    state["hold_tgid"] = call["tgid"]
            else:
                state["hold_tgid"] = None
        elif cmd == "skip":
            if call:
                end_call()
        elif cmd == "lockout":
            tgid = arg1 or (call["tgid"] if call else 0)
            if tgid:
                state["blacklist"].add(tgid)
                if call and call["tgid"] == tgid:
                    end_call()
        elif cmd == "reload":
            # Like squelch_tk_p25: runtime lockouts go, the blacklist file stays.
            state["blacklist"] = read_blacklist(state.get("blacklist_file"))


def read_blacklist(path):
    """Talkgroups in an OP25 blacklist file (tgid, or tgid<TAB>end of range)."""
    out = set()
    if not path:
        return out
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split("\t")
        try:
            lo = int(parts[0])
            hi = int(parts[1]) if len(parts) > 1 and int(parts[1]) > lo else lo
        except ValueError:
            continue
        out.update(range(lo, hi + 1))
    return out


def audio_sender(host, port):
    """Send tone frames while a call is up, then DRAIN — like op25_audio."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    phase = 0
    was_in_call = False
    next_t = time.monotonic()
    while True:
        with lock:
            tick()
            call = state["call"]
        if call:
            # A different pitch per talkgroup so call changes are audible.
            hz = 400 + (call["tgid"] % 7) * 100
            frame = b"".join(
                struct.pack("<h", int(4000 * math.sin(2 * math.pi * hz * (phase + i) / 8000)))
                for i in range(FRAME_SAMPLES))
            phase += FRAME_SAMPLES
            try:
                sock.sendto(frame, (host, port))
            except OSError:
                pass
            was_in_call = True
        elif was_in_call:
            try:
                sock.sendto(DRAIN, (host, port))
            except OSError:
                pass
            was_in_call = False
        next_t += FRAME_SECONDS
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()


class MockOP25Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/_mock/hang", "/_mock/unhang"):
            with lock:
                state["hung"] = path == "/_mock/hang"
                self._send_json({"hung": state["hung"]})
        elif path == "/_mock/signal":
            val = (parse_qs(urlparse(self.path).query).get("rate") or ["34"])[0]
            with lock:
                state["signal"] = set_signal(val)
                self._send_json({"signal": state["signal"]})
        elif path == "/_mock/emergency":
            with lock:
                if state["call"]:
                    state["call"]["emergency"] = True
                else:
                    state["emergency_next"] = True
                self._send_json({"emergency": True})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        if urlparse(self.path).path != "/":
            self.send_response(404)
            self.end_headers()
            return
        try:
            cmds = json.loads(body)
            assert isinstance(cmds, list)
        except Exception:
            self._send_json([])
            return
        reply = []
        for c in cmds:
            cmd = c.get("command")
            if cmd == "update":
                reply = multi_rx_update()
            elif cmd in ("hold", "skip", "lockout", "reload", "whitelist"):
                ui_command(cmd, int(c.get("arg1", 0) or 0))
                reply = [{"json_type": "ok"}]
        self._send_json(reply)


def set_signal(val):
    if val == "wander":
        return "wander"
    try:
        return max(0.0, float(val))
    except ValueError:
        return 34.0


def main():
    ap = argparse.ArgumentParser(description="Mock OP25 multi_rx (http terminal + UDP audio)")
    ap.add_argument("--http-port", type=int, default=8080)
    ap.add_argument("--audio", default="udp://127.0.0.1:23456", help="UDP audio destination")
    ap.add_argument("--signal", default="34",
                    help="control-channel TSBKs per second, or 'wander' (default 34)")
    ap.add_argument("--learn-cc", type=int, default=0,
                    help="learn mode: act as OP25 tuned to this control channel (Hz). Decodes only on the "
                         "mock system's channels (851.0125, its secondary 851.2625, site 1-4 on 852.0125)")
    ap.add_argument("--blacklist", default="",
                    help="OP25 blacklist file, re-read on reload (e.g. config/squelch_blacklist.tsv)")
    args = ap.parse_args()
    global CC_FREQ, SITE, WACN, SYSID, NAC
    if args.learn_cc:
        sites = {851012500: 3, SECONDARY_CC: 3, 852012500: 4}
        if args.learn_cc in sites:
            CC_FREQ, SITE = args.learn_cc, sites[args.learn_cc]
        else:
            # Nothing decodes here: no messages, no identity (like a pager or noise).
            CC_FREQ = args.learn_cc
            WACN = SYSID = NAC = 0
            state["hung"] = True
    state["blacklist_file"] = args.blacklist
    state["blacklist"] = read_blacklist(args.blacklist)
    state["signal"] = set_signal(args.signal)
    dest = urlparse(args.audio)
    threading.Thread(target=audio_sender, args=(dest.hostname, dest.port), daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", args.http_port), MockOP25Handler)
    print(f"Mock OP25 multi_rx: http terminal on :{args.http_port}, audio to {args.audio}")
    server.serve_forever()


if __name__ == "__main__":
    main()
