"""Tracker: candidates checked with a (fake) OP25, systems harvested,
announced control channels settled or queued."""
import asyncio
import importlib
import time

from fastapi.testclient import TestClient

from server import tracker as tr
from server.learn_engine import Engine
from server.learn_mode import LearnRun
from server.store import Store

WACN, SYSID = 0xBEE00, 0x1A3


class FakeOP25:
    """Decodes only on `ccs` {Hz: site}; elsewhere messages never move."""

    def __init__(self, ccs, adjacent=None, secondary=(), smartnet=None, voice=("852500000",)):
        self.ccs, self.adjacent, self.secondary = ccs, adjacent or {}, secondary
        self.smartnet = smartnet or {}      # {Hz: (sysid, site or None, alternates Hz, adjacent)}
        self.voice = voice
        self.module = None
        self.t = 0.0
        self.freq = None
        self.launched = []
        self.stopped = 0
        self.tsbk = 1.0

    async def launch(self, cfg, freq_mhz, workdir):
        self.launched.append((freq_mhz, cfg["channels"][0]["demod_type"], cfg["devices"][0]["args"],
                              cfg["trunking"]["chans"][0].get("nac"), cfg["terminal"]["terminal_type"]))
        self.freq = int(round(freq_mhz * 1e6))
        self.module = cfg["trunking"]["module"]
        return object()

    async def stop(self, proc):
        self.stopped += 1

    async def sleep(self, s):
        self.t += s

    def clock(self):
        return self.t

    async def fetch(self):
        if self.module == "tk_smartnet.py":
            sn = self.smartnet.get(self.freq)
            if sn is None:
                return [{"json_type": "trunk_update", "0": {"type": "smartnet", "last_tsbk": 0.0,
                                                            "top_line": "SmartNet    System ID ----   CC 0"}}]
            self.tsbk += 1
            sysid, site, alt, adj = sn
            line = (f"SmartNet    System ID {sysid:04X}" if site is None
                    else f"SmartZone   System ID {sysid:04X}  Site {site:02d}")
            return [{"json_type": "trunk_update", "nac": 0,
                     "0": {"type": "smartnet", "top_line": line + "   CC 856.0   OSW count 9",
                           "last_tsbk": self.tsbk, "secondary": list(alt), "adjacent_data": adj,
                           "frequency_data": {"857237500": {"type": "voice"}}}}]
        site = self.ccs.get(self.freq)
        if site is None:
            return [{"json_type": "trunk_update", "0": {"type": "p25", "wacn": 0, "sysid": 0, "last_tsbk": 5.0}}]
        self.tsbk += 1
        sys_ = {"type": "p25", "wacn": WACN, "sysid": SYSID, "nac": 0x293, "rfid": site[0], "stid": site[1],
                "rxchan": self.freq, "secondary": list(self.secondary), "last_tsbk": self.tsbk,
                "adjacent_data": self.adjacent,
                "frequency_data": {v: {"type": "voice", "tgids": ["300", "300"], "srcaddrs": [7, 7]}
                                   for v in self.voice}}
        return [{"json_type": "trunk_update", "0": sys_},
                {"json_type": "channel_update", "channels": ["0"],
                 "0": {"name": "Voice", "tag": "Control Channel", "freq": self.freq}}]


def make_run(cands, dongles=1, deadline=None):
    run = LearnRun(id="r1", bands=["800"], minutes=30, started=0,
                   deadline=deadline if deadline is not None else time.time() + 30,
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
    # P25 (and C4FM when strong), then SmartNet: both are in the 800 MHz band
    assert [x[1] for x in op.launched] == ["cqpsk", "fsk4", "fsk", "cqpsk", "fsk"]
    assert op.stopped == 5 and run.systems == []


def test_700_mhz_candidates_skip_the_smartnet_try(tmp_path):
    op = FakeOP25({})
    t = make_tracker(Store(tmp_path / "squelch.db"), op, tmp_path)
    run = make_run([{"freq_mhz": 772.10625, "margin_db": 12}])
    asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    assert run.candidates[0]["verdict"] == "not_p25"
    assert [x[1] for x in op.launched] == ["cqpsk"]


def test_smartnet_config_and_identity():
    cfg = tr.smartnet_config(856.2375, {"serial": "ABC", "gain": "LNA:30", "ppm": 1})
    ch = cfg["channels"][0]
    assert (ch["demod_type"], ch["filter_type"], ch["symbol_rate"], ch["destination"]) == \
        ("fsk", "fsk2", 3600, "smartnet")
    assert ch["trunking_sysname"] == cfg["trunking"]["chans"][0]["sysname"]
    assert cfg["trunking"]["module"] == "tk_smartnet.py"
    assert cfg["trunking"]["chans"][0] == {
        "sysname": "Learn", "control_channel_list": "856.2375", "tgid_tags_file": "", "tgid_hold_time": 2.0,
        "blacklist": "", "whitelist": "", "bandplan": "800_rebanded"}
    assert cfg["devices"][0]["args"] == "rtl=ABC" and cfg["terminal"]["terminal_type"] == "http:127.0.0.1:8090"
    obt = tr.smartnet_config(453.5, {"serial": ""})["trunking"]["chans"][0]
    assert obt["bandplan"] == "OBT" and obt["bp_base"] == 452.5 and obt["bp_base_spacing"] == 0.0125
    assert [tr.smartnet_bandplan(f) for f in (772.1, 856.0, 937.5, 155.0, 460.0, 600.0)] == \
        [None, "800_rebanded", "900", "OBT", "OBT", None]
    assert tr.smartnet_identity({"top_line": "SmartNet    System ID ----   CC 856.0"}) is None
    assert tr.smartnet_identity({"top_line": "SmartNet    System ID 1A2B   CC 856.0"}) == (0x1A2B, None)
    assert tr.smartnet_identity({"top_line": "SmartZone   System ID 1A2B  Site 03   CC 1"}) == (0x1A2B, 3)


def test_check_finds_a_smartnet_system(tmp_path):
    store = Store(tmp_path / "squelch.db")
    op = FakeOP25({}, smartnet={856237500: (0x1A2B, 3, [856437500], {"858962500": {"stid": 7}})})
    t = make_tracker(store, op, tmp_path)
    run = make_run([{"freq_mhz": 856.2375, "margin_db": 15}, {"freq_mhz": 856.4375, "margin_db": 14},
                    {"freq_mhz": 858.9625, "margin_db": 13}, {"freq_mhz": 857.2375, "margin_db": 12}])
    more = asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    c = {x["freq_mhz"]: x for x in run.candidates}
    assert c[856.2375]["verdict"] == "smartnet_cc" and c[856.2375]["detail"] == "SmartZone system 1A2B, site 3"
    assert c[856.4375]["verdict"] == "smartnet_cc" and "alternate" in c[856.4375]["detail"]
    assert c[858.9625]["verdict"] == "smartnet_cc" and "site 7" in c[858.9625]["detail"]
    assert c[857.2375]["verdict"] == "voice" and "SmartZone system 1A2B" in c[857.2375]["detail"]
    assert more == [] and run.systems == []                  # identified, not learned
    assert [x[1] for x in op.launched] == ["cqpsk", "fsk"]


def test_voice_channels_of_a_found_p25_system(tmp_path):
    """Phase 2 voice channels are on nearly all the time on a busy system:
    once its control channel is found they're labelled, not "not P25"."""
    store = Store(tmp_path / "squelch.db")
    op = FakeOP25({771106250: (1, 3)}, voice=("772356250", "773856250"))
    t = make_tracker(store, op, tmp_path)
    run = make_run([{"freq_mhz": 772.35625, "margin_db": 14}, {"freq_mhz": 771.10625, "margin_db": 18},
                    {"freq_mhz": 773.85625, "margin_db": 16}, {"freq_mhz": 774.0, "margin_db": 15}])
    asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    assert run.candidates[0]["verdict"] == "not_p25"           # checked before the system was found
    asyncio.run(t(run, run.candidates[1], run.dongles[0]))
    c = {x["freq_mhz"]: x for x in run.candidates}
    assert c[772.35625]["verdict"] == "voice" and c[772.35625]["lsys_id"] == run.systems[0]
    assert c[773.85625]["verdict"] == "voice"                  # not checked at all
    assert "voice channel of system BEE00-1A3" in c[773.85625]["detail"]
    assert c[774.0]["verdict"] == ""


def test_engine_saves_voice_and_smartnet_verdicts(tmp_path):
    store = Store(tmp_path / "squelch.db")
    op = FakeOP25({771106250: (1, 3)}, voice=("773856250",),
                  smartnet={856237500: (0x1A2B, None, [], {})})

    async def sweep(device, lo, hi, n, **kw):
        return []
    t = make_tracker(store, op, tmp_path)
    engine = Engine(store, sweep=sweep, check=t, sweep_dir=tmp_path / "learn")

    async def fake_sweep_band(run, band, dongle, folder, queue):
        store.save_candidates(run.id, run.candidates)
        for c in run.candidates:
            await queue.put(c)
    engine._sweep_band = fake_sweep_band
    run = make_run([{"freq_mhz": 771.10625, "margin_db": 25}, {"freq_mhz": 773.85625, "margin_db": 20},
                    {"freq_mhz": 856.2375, "margin_db": 15}], deadline=time.time() + 30)
    engine.check.listen = None
    asyncio.run(engine(run))
    rows = {r["freq_mhz"]: (r["verdict"], r["detail"]) for r in store.list_candidates("r1")}
    assert rows[773.85625][0] == "voice" and "BEE00-1A3" in rows[773.85625][1]
    assert rows[856.2375] == ("smartnet_cc", "SmartNet system 1A2B")
    assert rows[771.10625][0] == "p25_cc"
    assert "1 P25 control channel, 1 SmartNet control channel, 1 voice channel of found systems" in run.message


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


def test_engine_listens_on_a_new_system_until_the_limit(tmp_path):
    store = Store(tmp_path / "squelch.db")
    op = FakeOP25({851012500: (1, 3)})

    async def sweep(device, lo, hi, n, **kw):
        return []
    t = make_tracker(store, op, tmp_path)
    clock = {"now": time.time()}
    import server.tracker as trmod
    real_time = trmod.time.time
    trmod.time.time = lambda: clock["now"] + op.t      # the fake sleeps move wall time too
    try:
        engine = Engine(store, sweep=sweep, check=t, sweep_dir=tmp_path / "learn")

        async def fake_sweep_band(run, band, dongle, folder, queue):
            for c in run.candidates:
                await queue.put(c)
        engine._sweep_band = fake_sweep_band
        run = make_run([{"freq_mhz": 851.0125, "margin_db": 25}], deadline=clock["now"] + 300)
        seen = []

        async def go():
            async def watch():
                while run.stage != "done":
                    if run.stage == "listening" and t.status:
                        seen.append(t.call_info(-1))
                    await asyncio.sleep(0)
            w = asyncio.create_task(watch())
            await engine(run)
            w.cancel()
        asyncio.run(go())
    finally:
        trmod.time.time = real_time
    assert [x[0] for x in op.launched] == [851.0125, 851.0125]     # check, then listen
    assert op.stopped == 2 and run.stage == "done"
    assert "1 P25 control channel" in run.message
    assert t.status is None


def test_call_info_only_from_fresh_status(tmp_path):
    t = tr.Tracker(Store(tmp_path / "s.db"), workdir=lambda r: tmp_path)
    assert t.call_info(0) is None
    t.status, t.status_at = {"tgid": 300, "tgid_tag": "", "src_addr": 7, "du_freq": 852500000}, 10.0
    assert t.call_info(5.0) == {"tgid": 300, "tag": "", "system": "Learn mode", "src": 7,
                                "freq": 852500000, "emergency": False}
    assert t.call_info(11.0) is None


def test_save_learned_as_system_and_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OP25_URL", "http://127.0.0.1:9")
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    sent = []

    async def fake_send(url, message, headers):
        sent.append((headers["Title"], message))
    try:
        with TestClient(main.app) as c:
            main.notifier._send_override = fake_send
            c.put("/api/alerts", json={"url": "https://ntfy.sh/squelch-test"})
            op = FakeOP25({851012500: (1, 3)}, secondary=[851262500],
                          adjacent={"852012500": {"rfid": 1, "stid": 4}})
            t = make_tracker(main.store, op, tmp_path, on_system=main._learn_found_system)
            run = make_run([{"freq_mhz": 851.0125, "margin_db": 25}])

            async def go():
                await t(run, run.candidates[0], run.dongles[0])
                await asyncio.sleep(0.05)            # let the alert task run
            asyncio.run(go())
            assert len(sent) == 1 and "BEE00" in sent[0][1] and "851.0125" in sent[0][1]

            lsys = run.systems[0]
            t.learner.store.update_learned_talkgroup(lsys, 300, name="Water")
            r = c.post(f"/api/learned/systems/{lsys}/save", json={"name": "Found\tone"})
            assert r.status_code == 200, r.text
            sys_ = r.json()
            assert sys_["name"] == "Found one" and sys_["source"] == "learned"
            assert (sys_["wacn"], sys_["sysid"]) == ("BEE00", "1A3")
            assert [(s["rfss"], s["site_number"], s["nac"], [(f["freq_mhz"], f["use"]) for f in s["freqs"]])
                    for s in sys_["sites"]] == [("1", "3", "293", [(851.0125, "d"), (851.2625, "a")]),
                                                # announced, not decoded: its own NAC is unknown
                                                ("1", "4", "", [(852.0125, "d")])]
            assert sys_["talkgroup_count"] == 1
            assert c.post(f"/api/learned/systems/{lsys}/save", json={}).status_code == 409
            assert c.post("/api/learned/systems/999/save", json={}).status_code == 404
            assert c.post(f"/api/systems/{sys_['id']}/activate", json={}).status_code == 200
            assert "300\tWater" in (tmp_path / "squelch_tags.tsv").read_text()
            # Finding it again is not news.
            t2 = make_tracker(main.store, op, tmp_path, on_system=main._learn_found_system)
            run2 = make_run([{"freq_mhz": 851.0125, "margin_db": 25}])
            asyncio.run(t2(run2, run2.candidates[0], run2.dongles[0]))
            assert len(sent) == 1
    finally:
        # Back to the test run's own config dir (conftest), never the repo's config/.
        monkeypatch.undo()
        importlib.reload(paths)
        importlib.reload(main)
