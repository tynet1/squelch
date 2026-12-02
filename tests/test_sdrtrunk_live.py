import asyncio
import os
import time

from server import sdrtrunk, sdrtrunk_live
from server.sdrtrunk_live import LiveCalls, parse_row, system_for_file

HEADER = "TIMESTAMP,DURATION_MS,PROTOCOL,EVENT,FROM,TO,CHANNEL_NUMBER,FREQUENCY,TIMESLOT,DETAILS,EVENT_ID\n"


def row(event="Group Call", to="[AA Ops 110] (110)", frm="4021", freq="856.237500", eid="7"):
    return f'"2026:12:02:10:00:00","1200","DMR","{event}","{frm}","{to}","LSN 3","{freq}","TS1","","{eid}"\n'


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_parse_row():
    import csv, io
    r = next(csv.reader(io.StringIO(row())))
    assert parse_row(r) == {"event_id": "7", "tgid": 110, "src": 4021, "freq": 856237500, "slot": "TS1",
                            "encrypted": False, "group": True}
    assert parse_row(next(csv.reader(io.StringIO(row(event="Data Call"))))) is None
    assert parse_row(next(csv.reader(io.StringIO(HEADER)))) is None


def test_system_for_file():
    name = "20261202_100000_856237500_Hz_American Airlines_call_events.log"
    assert system_for_file(name, ["Other", "American Airlines"]) == "American Airlines"
    assert system_for_file("x_Hz_weird_call_events.log", ["Only"]) == "Only"
    assert system_for_file("x_Hz_weird_call_events.log", ["A", "B"]) is None


def test_live_call_starts_updates_and_ends(tmp_path):
    clock = Clock()
    seen = []

    async def on_change(calls):
        seen.append(calls)

    live = LiveCalls(tmp_path, systems=lambda: ["American Airlines"], on_change=on_change,
                     tag=lambda s, tg: ("AA Ops 110", False), clock=clock)
    f = tmp_path / "20261202_100000_0_Hz_American Airlines_call_events.log"
    f.write_text(HEADER + row())
    live.poll()
    asyncio.run(live._maybe_notify())
    (c,) = live.current()
    assert c["tgid"] == 110 and c["tag"] == "AA Ops 110" and c["system"] == "American Airlines"
    assert live.last_activity and len(seen) == 1

    clock.t += 1.0
    with f.open("a") as fh:
        fh.write(row())                          # same call, still talking
        fh.write('"partial')                     # half a line: wait for the rest
    live.poll()
    assert len(live.current()) == 1
    clock.t += sdrtrunk_live.END_AFTER + 0.1
    live.poll()
    asyncio.run(live._maybe_notify())
    assert live.current() == [] and seen[-1] == []


def test_locked_out_calls_hidden_and_old_backlog_skipped(tmp_path):
    live = LiveCalls(tmp_path, systems=lambda: ["A"], tag=lambda s, tg: ("", tg == 110), clock=Clock())
    f = tmp_path / "x_Hz_A_call_events.log"
    f.write_text(HEADER + row() + row(to="(120)", eid="8"))
    live.poll()
    assert [c["tgid"] for c in live.current()] == [120]

    old = tmp_path / "y_Hz_A_call_events.log"
    old.write_text(HEADER + row(to="(130)", eid="9"))
    t = time.time() - 600
    os.utime(old, (t, t))
    live2 = LiveCalls(tmp_path, systems=lambda: ["A"], clock=Clock())
    f.unlink()
    live2.poll()
    assert live2.current() == []


def test_playlist_turns_on_call_event_logs():
    import json, xml.etree.ElementTree as ET
    raw = json.loads(sdrtrunk.EXAMPLE_FILE.read_text())
    raw["api_key"] = "k" * 32
    root = ET.fromstring(sdrtrunk.build_playlist(sdrtrunk.normalize(raw), 8888).split("\n", 1)[1])
    ch = root.find("channel")
    assert ch.get("name") == "American Airlines"
    assert [e.text for e in ch.find("event_log_configuration")] == ["CALL_EVENT", "TRAFFIC_CALL_EVENT"]
