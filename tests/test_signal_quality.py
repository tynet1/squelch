"""Decode-quality meter: rate from OP25's tsbk counter, levels, pauses, history."""
import asyncio
import importlib
import time

import httpx
from fastapi.testclient import TestClient

from server import signal_quality as sq
from tests.test_op25_live import mock_op25  # noqa: F401  (fixture)


def upd(tsbks, last_tsbk, *, error=None, cc=True, call_tgid=None, single=False, as_field=False):
    sys_ = {"type": "p25", "system": "Metro", "rxchan": 851012500, "last_tsbk": last_tsbk}
    if as_field:
        sys_["tsbks"] = tsbks
        sys_["top_line"] = "P25  NAC 293"
    else:
        sys_["top_line"] = f"P25  System BEE00-293  NAC 293  CC 851.012500  tsbks {tsbks}"
    if single:
        ch0 = {"name": "Voice", "freq": 851012500, "tgid": call_tgid,
               "tag": "PD Main" if call_tgid else "Control Channel", "error": error}
        chans = {"json_type": "channel_update", "channels": ["0"], "0": ch0}
    else:
        chans = {"json_type": "channel_update", "channels": ["0", "1"],
                 "0": {"name": "Control", "tag": "Control Channel" if cc else "", "tgid": None,
                       "error": error, "ppm": 1.5},
                 "1": {"name": "Voice", "tag": "Idle", "tgid": call_tgid}}
    return [{"json_type": "trunk_update", "0": sys_, "nac": 0}, chans]


class Clock:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def feed(meter, clock, rate, seconds, start_count=0, **kw):
    count = start_count
    for _ in range(int(seconds)):
        clock.t += 1
        count += rate
        r = meter.update(upd(count, clock.t - 0.1, **kw))
    return r, count


def test_tsbk_count_sources():
    assert sq.tsbk_count(upd(123, 1.0)) == 123
    assert sq.tsbk_count(upd(77, 1.0, as_field=True)) == 77
    assert sq.tsbk_count(None) is None
    assert sq.tsbk_count([{"json_type": "trunk_update"}]) is None


def test_levels_follow_rate():
    clock = Clock()
    m = sq.SignalMeter(clock)
    r = m.update(upd(0, clock.t))
    assert r["level"] == "none" and r["rate"] is None
    r, n = feed(m, clock, 34, 6)
    assert r["level"] == "good" and 33 <= r["rate"] <= 35 and r["pct"] > 70
    assert r["ppm"] == 1.5
    r, n = feed(m, clock, 15, 8, n)
    assert r["level"] == "fair"
    r, n = feed(m, clock, 3, 8, n)
    assert r["level"] == "poor"


def test_silence_is_poor_and_tuning_error_downgrades():
    clock = Clock()
    m = sq.SignalMeter(clock)
    _, n = feed(m, clock, 34, 6)
    clock.t += 10
    r = m.update(upd(n, clock.t - 10))
    assert r["level"] == "poor" and r["rate"] == 0 and r["silent_for"] >= 9.9

    m2 = sq.SignalMeter(Clock())
    r, _ = feed(m2, m2._clock, 34, 6, error=2000)
    assert r["level"] == "fair" and r["error_hz"] == 2000


def test_counter_reset_after_op25_restart():
    clock = Clock()
    m = sq.SignalMeter(clock)
    _, n = feed(m, clock, 34, 6, start_count=50_000)
    r, _ = feed(m, clock, 30, 3, start_count=0)
    assert r["rate"] == 30


def test_single_dongle_pauses_during_calls():
    clock = Clock()
    m = sq.SignalMeter(clock)
    r, n = feed(m, clock, 34, 6, single=True)
    assert r["level"] == "good"
    clock.t += 8      # off on a voice call: no TSBKs, but don't go red
    r = m.update(upd(n, clock.t - 8, single=True, call_tgid=2101))
    assert r["paused"] and r["level"] == "good"
    r, _ = feed(m, clock, 34, 3, n, single=True)
    assert not r["paused"] and r["level"] == "good"


def test_offline_and_history():
    clock = Clock()
    m = sq.SignalMeter(clock)
    _, n = feed(m, clock, 34, 25)
    for _ in range(20):
        clock.t += 1
        m.update(None)
    snap = m.snapshot()
    assert snap["current"]["offline"] and snap["current"]["level"] == "none"
    pts = snap["history"]
    assert len(pts) == 4
    assert pts[2]["level"] == "good"   # partly offline: worst *known* level
    assert pts[0]["level"] == "good" and pts[0]["rate"] > 30
    assert pts[-1]["rate"] is None and pts[-1]["level"] == "none"
    assert pts[1]["t"] - pts[0]["t"] == sq.HISTORY_STEP


def test_history_skips_gaps_and_is_bounded():
    clock = Clock()
    m = sq.SignalMeter(clock)
    feed(m, clock, 34, 12)
    clock.t += 600    # nobody polled for 10 min
    feed(m, clock, 34, 12)
    pts = m.snapshot()["history"]
    assert all(b["t"] > a["t"] for a, b in zip(pts, pts[1:]))
    feed(m, clock, 34, int(sq.HISTORY_STEP * (sq.HISTORY_POINTS + 5)))
    assert len(m.snapshot()["history"]) == sq.HISTORY_POINTS


def test_mock_reports_decode_rate(mock_op25):  # noqa: F811
    url, _ = mock_op25

    async def run():
        m = sq.SignalMeter()
        async with httpx.AsyncClient() as c:
            from server import op25_client
            for _ in range(8):
                r = m.update(await op25_client.fetch_update(c, url))
                await asyncio.sleep(0.25)
            assert r["level"] == "good" and 25 < r["rate"] < 45
            assert r["error_hz"] is not None
            (await c.get(url + "/_mock/signal", params={"rate": "5"})).raise_for_status()
            m.reset()
            await asyncio.sleep(0.3)
            for _ in range(8):
                r = m.update(await op25_client.fetch_update(c, url))
                await asyncio.sleep(0.25)
            assert r["level"] == "poor" and r["rate"] < 8
            (await c.get(url + "/_mock/signal", params={"rate": "34"})).raise_for_status()

    asyncio.run(run())


def test_status_and_signal_api(monkeypatch):
    import server.main as main
    main = importlib.reload(main)
    count = {"n": 0}

    async def fake_fetch(client, url, timeout=3.0):
        count["n"] += 40
        return upd(count["n"], time.time())

    monkeypatch.setattr(main.op25_client, "fetch_update", fake_fetch)
    with TestClient(main.app) as c:
        s = c.get("/api/status").json()
        assert s["signal"]["level"] == "none"
        snap = c.get("/api/signal").json()
        assert set(snap) >= {"current", "history", "thresholds", "step"}
        assert snap["thresholds"]["good"] == sq.GOOD_RATE


def test_first_sample_after_a_call_is_a_baseline():
    """Review round 3: back on the CC, last_tsbk still predates the call, so
    the first poll used to read "no control channel" and paint history red."""
    clock = Clock()
    m = sq.SignalMeter(clock)
    _, n = feed(m, clock, 34, 12, single=True)
    stale = clock.t - 0.1
    for _ in range(20):                       # a 20 s call on the only dongle
        clock.t += 1
        m.update(upd(n, stale, single=True, call_tgid=2101))
    clock.t += 1
    r = m.update(upd(n, stale, single=True))  # back on CC, last_tsbk not refreshed yet
    assert r["paused"] and r["level"] == "good"
    r, _ = feed(m, clock, 34, 3, n, single=True)
    assert not r["paused"] and r["level"] == "good"
    assert all(p["level"] != "poor" for p in m.history)
