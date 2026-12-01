"""Tracker: candidates checked with a (fake) OP25, systems harvested,
announced control channels settled or queued."""
import asyncio

from server import tracker as tr
from server.learn_engine import Engine
from server.learn_mode import LearnRun
from server.store import Store

WACN, SYSID = 0xBEE00, 0x1A3


class FakeOP25:
    """Decodes only on `ccs` {Hz: site}; elsewhere messages never move."""

    def __init__(self, ccs, adjacent=None, secondary=()):
        self.ccs, self.adjacent, self.secondary = ccs, adjacent or {}, secondary
        self.t = 0.0
        self.freq = None
        self.launched = []
        self.stopped = 0
        self.tsbk = 1.0

    async def launch(self, cfg, freq_mhz, workdir):
        self.launched.append((freq_mhz, cfg["channels"][0]["demod_type"], cfg["devices"][0]["args"],
                              cfg["trunking"]["chans"][0]["nac"], cfg["terminal"]["terminal_type"]))
        self.freq = int(round(freq_mhz * 1e6))
        return object()

    async def stop(self, proc):
        self.stopped += 1

    async def sleep(self, s):
        self.t += s

    def clock(self):
        return self.t

    async def fetch(self):
        site = self.ccs.get(self.freq)
        if site is None:
            return [{"json_type": "trunk_update", "0": {"type": "p25", "wacn": 0, "sysid": 0, "last_tsbk": 5.0}}]
        self.tsbk += 1
        sys_ = {"type": "p25", "wacn": WACN, "sysid": SYSID, "nac": 0x293, "rfid": site[0], "stid": site[1],
                "rxchan": self.freq, "secondary": list(self.secondary), "last_tsbk": self.tsbk,
                "adjacent_data": self.adjacent,
                "frequency_data": {"852500000": {"type": "voice", "tgids": ["300", "300"], "srcaddrs": [7, 7]}}}
        return [{"json_type": "trunk_update", "0": sys_},
                {"json_type": "channel_update", "channels": ["0"],
                 "0": {"name": "Voice", "tag": "Control Channel", "freq": self.freq}}]


def make_run(cands, dongles=1):
    run = LearnRun(id="r1", bands=["800"], minutes=30, started=0, deadline=1e12,
                   dongles=[{"serial": f"S{i}", "ppm": 0.5, "gain": "LNA:30"} for i in range(dongles)])
    run.candidates = [dict(c, verdict="") for c in cands]
    return run


def make_tracker(store, op, tmp_path, **kw):
    return tr.Tracker(store, workdir=lambda run: tmp_path, launch=op.launch, stop=op.stop, fetch=op.fetch,
                      sleep=op.sleep, clock=op.clock, lock_seconds=10, harvest_seconds=5, sample_rate=1000000,
                      **kw)


def test_learn_config():
    cfg = tr.learn_config(851.0125, {"serial": "ABC", "gain": "LNA:30", "ppm": -1.5})
    assert cfg["devices"][0]["args"] == "rtl=ABC" and cfg["devices"][0]["ppm"] == -1.5
    assert cfg["trunking"]["chans"][0]["control_channel_list"] == "851.0125"
    assert cfg["trunking"]["chans"][0]["nac"] == "0"
    assert cfg["terminal"]["terminal_type"] == "http:127.0.0.1:8090"
    assert cfg["channels"][0]["destination"] == "udp://127.0.0.1:23457"
    assert tr.learn_config(851.0125, {"serial": ""}, c4fm=True)["channels"][0]["demod_type"] == "fsk4"


def test_check_finds_and_harvests(tmp_path):
    store = Store(tmp_path / "squelch.db")
    op = FakeOP25({851012500: (1, 3)}, secondary=[851262500],
                  adjacent={"852012500": {"rfid": 1, "stid": 4}, "860012500": {"rfid": 2, "stid": 1}})
    found = []

    async def on_system(run, lsys, new):
        found.append((lsys, new))
    t = make_tracker(store, op, tmp_path, on_system=on_system)
    run = make_run([{"freq_mhz": 851.0125, "margin_db": 25}, {"freq_mhz": 851.2625, "margin_db": 20},
                    {"freq_mhz": 852.0125, "margin_db": 12}])
    more = asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    c = {x["freq_mhz"]: x for x in run.candidates}
    assert c[851.0125]["verdict"] == "p25_cc" and "BEE00-1A3, site 1-3" in c[851.0125]["detail"]
    assert c[851.2625]["verdict"] == "p25_cc"                 # its secondary: settled, no check
    assert c[852.0125]["verdict"] == "" and "site 1-4" in c[852.0125]["detail"]   # other site: still checked
    assert [m["freq_mhz"] for m in more] == [860.0125]        # announced, never swept
    assert op.launched[0][1:] == ("cqpsk", "rtl=S0", "0", "http:127.0.0.1:8090") and op.stopped == 1
    lsys = run.systems[0]
    assert found == [(lsys, True)]
    assert store.get_learned_system(lsys)["source"] == "learn"
    assert {s["site"] for s in store.list_learned_sites(lsys)} == {3, 4, 1}
    assert [x["tgid"] for x in store.learned_talkgroups(lsys)] == [300]


def test_check_rules_out_weak_and_retries_strong_as_c4fm(tmp_path):
    store = Store(tmp_path / "squelch.db")
    op = FakeOP25({})
    t = make_tracker(store, op, tmp_path)
    run = make_run([{"freq_mhz": 852.7625, "margin_db": 30}, {"freq_mhz": 853.1, "margin_db": 12}])
    asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    asyncio.run(t(run, run.candidates[1], run.dongles[0]))
    assert [c["verdict"] for c in run.candidates] == ["undecodable", "not_p25"]
    assert [x[1] for x in op.launched] == ["cqpsk", "fsk4", "cqpsk"]
    assert op.stopped == 3 and run.systems == []


def test_engine_with_tracker_checks_announced_sites(tmp_path):
    store = Store(tmp_path / "squelch.db")
    op = FakeOP25({851012500: (1, 3), 860012500: (2, 1)},
                  adjacent={"860012500": {"rfid": 2, "stid": 1}})

    async def sweep(device, lo, hi, n, **kw):
        return []
    t = make_tracker(store, op, tmp_path)
    engine = Engine(store, sweep=sweep, check=t, sweep_dir=tmp_path / "learn")

    async def fake_sweep_band(run, band, dongle, folder, queue):
        for c in run.candidates:
            await queue.put(c)
    engine._sweep_band = fake_sweep_band
    run = make_run([{"freq_mhz": 851.0125, "margin_db": 25}])
    asyncio.run(engine(run))
    c = {x["freq_mhz"]: x for x in run.candidates}
    assert c[860.0125]["verdict"] == "p25_cc" and c[860.0125]["source"] == "announced"
    assert [x[0] for x in op.launched] == [851.0125, 860.0125]
    assert len(run.systems) == 1                               # same system, two sites
    assert {r["freq_mhz"]: r["verdict"] for r in store.list_candidates("r1")} == {860.0125: "p25_cc"}
    assert "2 P25 control channels" in run.message
