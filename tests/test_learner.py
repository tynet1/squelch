"""Passive learning (server/learner.py): talkgroups, units and sites kept
from OP25's status, the Unknown list, and naming."""
import importlib

from fastapi.testclient import TestClient

from server import learner as learner_mod
from server.learner import Learner, grants, identity, site_of
from server.store import Store

WACN, SYSID, NAC = 0xBEE00, 0x1A3, 0x293


def update(voice=None, fdata=None, wacn=WACN, sysid=SYSID, rxchan=851012500, secondary=(851262500,),
           adjacent=None):
    """A multi_rx update reply shaped like boatbod tk_p25's to_json."""
    sys_ = {"type": "p25", "system": "Test", "nac": NAC, "wacn": wacn, "sysid": sysid,
            "rfid": 1, "stid": 3, "rxchan": rxchan, "secondary": list(secondary),
            "last_tsbk": 1.0, "frequency_data": fdata or {}, "adjacent_data": adjacent or {}}
    chans = {"json_type": "channel_update", "channels": ["0", "1"],
             "0": {"name": "Control", "tag": "Control Channel", "tgid": None, "freq": rxchan},
             "1": {"name": "Voice", "tag": "Idle", "tgid": None, "srcaddr": 0, "encrypted": 0}}
    if voice:
        chans["1"].update(tag=f"Talkgroup {voice[0]}", tgid=voice[0], srcaddr=voice[1],
                          encrypted=1 if len(voice) > 2 and voice[2] else 0)
    return [{"json_type": "trunk_update", "0": sys_}, chans]


def grant(freq, tgid, src=0):
    return {str(freq): {"type": "voice", "tgids": [str(tgid), str(tgid)], "srcaddrs": [src, src]}}


def test_parsers():
    up = update(voice=(100, 5001), fdata=grant(852500000, 200, 6001))
    assert identity(up[0]["0"]) == (WACN, SYSID, NAC)
    assert identity({"wacn": 0, "sysid": 5}) is None
    assert site_of(up[0]["0"]) == {"rfss": 1, "site": 3, "cc": 851.0125, "alt": [851.2625], "nac": NAC}
    g = grants(up)
    assert g[100] == {"followed": True, "encrypted": False, "units": {5001}}
    assert g[200] == {"followed": False, "encrypted": False, "units": {6001}}
    # Idle slots are "" in tk_p25's frequency_data.
    assert grants(update(fdata={"852500000": {"type": "voice", "tgids": ["", ""]}})) == {}


def test_calls_counted_once_with_hang_time(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lr = Learner(s, enabled=True)
    t = 1_700_000_000.0
    lr.observe(update(voice=(100, 5001)), now=t)
    lr.observe(update(), now=t + 1)                  # a one-poll gap is the same call
    lr.observe(update(voice=(100, 5002)), now=t + 2)
    lr.observe(update(), now=t + 10)                 # ended
    lr.observe(update(voice=(100, 5001, True)), now=t + 20)   # second call, encrypted
    lr.observe(update(), now=t + 30)
    lr.observe(update(fdata=grant(852500000, 200, 7001)), now=t + 31)   # granted, not followed
    lr.observe(update(), now=t + 40)

    rows = {r["tgid"]: r for r in s.learned_talkgroups(lr.lsys_id)}
    assert rows[100]["calls"] == 2
    assert (rows[100]["clear_calls"], rows[100]["enc_calls"]) == (1, 1)
    assert rows[200]["calls"] == 1
    assert (rows[200]["clear_calls"], rows[200]["enc_calls"]) == (0, 0)   # never followed: unknown
    assert sum(rows[100]["hours"]) == 2
    units = {u["unit"]: u for u in s.list_learned_units(lr.lsys_id)}
    assert units[5001]["calls"] == 2 and units[5001]["talkgroups"] == "100"
    assert units[7001]["talkgroups"] == "200"


def test_system_and_site_linked_to_saved_system(tmp_path):
    s = Store(tmp_path / "squelch.db")
    manual = s.save_manual_system("Mine", [851.0125], "293", "", "")
    lr = Learner(s, enabled=True)
    lr.observe(update(), now=100.0, link_to=manual)
    lsys = s.get_learned_system(lr.lsys_id)
    assert (lsys["wacn"], lsys["sysid"], lsys["nac"], lsys["system_id"]) == (WACN, SYSID, NAC, manual)
    sites = s.list_learned_sites(lr.lsys_id)
    assert [(x["rfss"], x["site"], x["cc_mhz"], x["alt_cc"], x["source"]) for x in sites] == \
        [(1, 3, 851.0125, "851.2625", "decoded")]
    assert sites[0]["last_verified"] == 100.0

    # A saved system with matching IDs wins over "whatever OP25 is running".
    s2 = Store(tmp_path / "other.db")
    rr = s2.save_manual_system("RR", [851.0125], "293", "bee00", "1a3")
    other = s2.save_manual_system("Other", [852.0], "", "", "")
    lr2 = Learner(s2, enabled=True)
    lr2.observe(update(), now=1.0, link_to=other)
    assert s2.get_learned_system(lr2.lsys_id)["system_id"] == rr


def test_no_identity_yet_learns_nothing(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lr = Learner(s, enabled=True)
    lr.observe(update(voice=(100, 1), wacn=0), now=1.0)
    assert s.list_learned_systems() == []
    assert lr.current is None


def test_switching_systems_closes_calls(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lr = Learner(s, enabled=True)
    lr.observe(update(voice=(100, 1)), now=1.0)
    first = lr.lsys_id
    lr.observe(update(voice=(100, 1), sysid=0x222), now=2.0)
    assert lr.lsys_id != first
    assert s.learned_talkgroups(first)[0]["clear_calls"] == 1
    assert s.learned_talkgroups(lr.lsys_id)[0]["calls"] == 1


def test_unknown_list_skips_named_and_hidden(tmp_path):
    s = Store(tmp_path / "squelch.db")
    sys_id = s.upsert_rr_system({
        "rr_sid": 1, "name": "RR", "system_type": "", "flavor": "", "location": "", "wacn": "BEE00",
        "sysid": "1A3", "sites": [], "talkgroups": [
            {"tgid": 100, "alpha": "FD Disp", "description": "", "mode": "D", "category": "", "encrypted": 0}]})
    lr = Learner(s, enabled=True)
    t = 1000.0
    for i, tg in enumerate((100, 300, 300, 400)):
        lr.observe(update(voice=(tg, 1, tg == 400)), now=t + i * 10)
        lr.observe(update(), now=t + i * 10 + 5)
    lsys = lr.lsys_id
    assert s.get_learned_system(lsys)["system_id"] == sys_id
    unknown = s.learned_talkgroups(lsys, unknown_only=True)
    assert [r["tgid"] for r in unknown] == [300, 400]           # 400 is encrypted-only: last
    assert unknown[1]["encrypted_only"] is True
    s.update_learned_talkgroup(lsys, 400, hidden=True)
    s.update_learned_talkgroup(lsys, 300, name="Water Dept")
    assert s.learned_talkgroups(lsys, unknown_only=True) == []
    assert s.learned_names_for_saved(sys_id) == {300: "Water Dept"}


def test_latest_call_with_audio(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lr = Learner(s, enabled=True)
    lr.observe(update(voice=(300, 1)), now=1.0)
    s.add_call(started=1.0, duration=2, tgid=300, file="a.mp3", size=10)
    newest = s.add_call(started=5.0, duration=2, tgid=300, file="b.mp3", size=10)
    s.add_call(started=9.0, duration=2, tgid=300)   # no audio
    assert s.learned_talkgroups(lr.lsys_id)[0]["latest_call"] == newest


def test_api_names_go_to_op25_tags(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OP25_URL", "http://127.0.0.1:9")   # nothing there: only our updates count
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            r = c.post("/api/config", json={"name": "Mine", "control_channels": ["851.0125"]})
            assert r.status_code == 200
            assert c.get("/api/learned/talkgroups").json()["talkgroups"] == []

            main.learner.observe(update(voice=(300, 1)), now=1e9, link_to=r.json()["system_id"])
            main.learner.observe(update(voice=(400, 1, True)), now=1e9 + 10)
            main.learner.observe(update(), now=1e9 + 20)
            # Make "current" independent of the fake timestamps above.
            monkeypatch.setattr(learner_mod.time, "time", lambda: 1e9 + 30)
            body = c.get("/api/learned/talkgroups?unknown=true").json()
            assert [t["tgid"] for t in body["talkgroups"]] == [300, 400]
            lsys = body["system"]["id"]

            assert c.patch(f"/api/learned/talkgroups/{lsys}/999", json={"name": "x"}).status_code == 404
            r = c.patch(f"/api/learned/talkgroups/{lsys}/300", json={"name": "Water\tDept"})
            assert r.status_code == 200 and r.json()["name"] == "Water Dept"
            assert "300\tWater Dept\t3" in (tmp_path / "squelch_tags.tsv").read_text()
            assert {t["tgid"]: t["tag"] for t in c.get("/api/talkgroups").json()} == {300: "Water Dept"}

            c.patch(f"/api/learned/talkgroups/{lsys}/400", json={"hidden": True})
            body = c.get("/api/learned/talkgroups?unknown=true").json()
            assert body["talkgroups"] == [] and body["hidden"] == 1

            assert c.get("/api/learned/systems").json()[0]["talkgroup_count"] == 2
            assert [u["unit"] for u in c.get("/api/learned/units").json()["units"]] == [1]
    finally:
        # Back to the test run's own config dir (conftest), never the repo's config/.
        monkeypatch.undo()
        importlib.reload(paths)
        importlib.reload(main)


def test_not_linked_to_a_saved_system_with_other_ids(tmp_path):
    s = Store(tmp_path / "squelch.db")
    other = s.save_manual_system("Other", [852.0], "", "bee00", "999")
    lr = Learner(s, enabled=True)
    lr.observe(update(), now=1.0, link_to=other)
    assert s.get_learned_system(lr.lsys_id)["system_id"] is None


def test_links_as_soon_as_a_system_is_activated(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lr = Learner(s, enabled=True)
    lr.observe(update(), now=1.0, link_to=None)
    mine = s.save_manual_system("Mine", [851.0125], "", "", "")
    lr.observe(update(), now=2.0, link_to=mine)      # well inside the once-a-minute refresh
    assert s.get_learned_system(lr.lsys_id)["system_id"] == mine


ADJ = {"852012500": {"rfid": 1, "stid": 4, "uplink": 807012500, "table": 0},
       "853587500": {"rfid": 2, "stid": 1, "uplink": 808587500, "table": 0},
       "851012500": {"rfid": 1, "stid": 3}}     # our own site, announced back


def test_adjacent_sites_saved_without_downgrading_decoded(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lr = Learner(s, enabled=True)
    lr.observe(update(adjacent=ADJ), now=10.0)
    sites = {(x["rfss"], x["site"]): x for x in s.list_learned_sites(lr.lsys_id)}
    assert set(sites) == {(1, 3), (1, 4), (2, 1)}
    assert sites[(1, 3)]["source"] == "decoded"
    assert (sites[(1, 4)]["source"], sites[(1, 4)]["cc_mhz"], sites[(1, 4)]["last_verified"]) == \
        ("adjacent", 852.0125, None)
    # Later, decoding site 1-4 directly, while 1-3 announces it as adjacent again.
    on_14 = update(rxchan=852012500, secondary=(), adjacent=ADJ)
    on_14[0]["0"]["stid"] = 4
    lr.observe(on_14, now=20.0)
    lr.observe(update(adjacent={"852012500": {"rfid": 1, "stid": 4}}), now=200.0)
    site = {(x["rfss"], x["site"]): x for x in s.list_learned_sites(lr.lsys_id)}[(1, 4)]
    assert site["source"] == "decoded" and site["last_verified"] == 20.0


def test_fallback_control_channels(tmp_path):
    s = Store(tmp_path / "squelch.db")
    mine = s.save_manual_system("Mine", [851.0125], "293", "", "")
    lr = Learner(s, enabled=True)
    lr.observe(update(adjacent=ADJ), now=10.0, link_to=mine)
    fb = s.fallback_control_channels(mine, exclude=[851.0125])
    assert [(f["mhz"], f["kind"], f["source"]) for f in fb] == [
        (851.2625, "secondary", "decoded"), (852.0125, "primary", "adjacent"), (853.5875, "primary", "adjacent")]
    assert s.fallback_control_channels(9999) == []


def test_api_fallback_rewrites_trunk(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OP25_URL", "http://127.0.0.1:9")
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    import server.watchdog as wd
    restarts = []

    async def fake_systemctl(action, unit="op25"):
        restarts.append(action)
        return True, ""
    monkeypatch.setattr(wd, "systemctl", fake_systemctl)
    try:
        with TestClient(main.app) as c:
            import asyncio
            assert asyncio.run(main._try_fallback_ccs()) is None          # no system yet
            r = c.post("/api/config", json={"name": "Mine", "control_channels": ["851.0125"], "nac": "293"})
            sys_id = r.json()["system_id"]
            assert asyncio.run(main._try_fallback_ccs()) is None          # nothing learned yet
            main.learner.observe(update(adjacent=ADJ), now=1e9, link_to=sys_id)
            tried = asyncio.run(main._try_fallback_ccs())
            assert tried.startswith("851.2625, 852.0125 site 1-4")
            assert restarts == ["restart"]
            row = (tmp_path / "trunk.tsv").read_text().splitlines()[1].split("\t")
            assert row[1] == '"851.0125,851.2625,852.0125,853.5875"'
            assert row[3] == '"0"'                                         # any NAC: other sites
            learned = c.get(f"/api/systems/{sys_id}").json()["learned_sites"]
            assert [(x["rfss"], x["site"]) for x in learned] == [(1, 3), (1, 4), (2, 1)]
            # Using the system again puts its own list back.
            c.post(f"/api/systems/{sys_id}/activate", json={})
            assert (tmp_path / "trunk.tsv").read_text().splitlines()[1].split("\t")[1] == '"851.0125"'
    finally:
        # Back to the test run's own config dir (conftest), never the repo's config/.
        monkeypatch.undo()
        importlib.reload(paths)
        importlib.reload(main)
