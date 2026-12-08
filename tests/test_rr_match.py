"""Checking learned systems against RadioReference (server/rr_match.py).
The RR SOAP service is faked, shaped like test_systems.py's."""
import importlib

import pytest
from fastapi.testclient import TestClient

from server import rr_match
from server.rr import RRError, parse_system, trs_refs
from server.store import Store

from tests.test_systems import CATS, DETAILS, SITES, TGS

WACN, SYSID, NAC = 0xBEE00, 0x1A3, 0x293
T = 1_700_000_000.0


def learned(store, nac=NAC, cc=851.0125, site=1, alt=(851.5125,)):
    lsys = store.learned_system(WACN, SYSID, nac, now=T, source="learn")
    store.learned_site(lsys, 1, site, cc, list(alt), "decoded", now=T, verified=True, nac=nac)
    for tgid in (100, 300):
        store.learned_call(lsys, tgid, T, 12)
        store.learned_call_end(lsys, tgid, T + 5, False, [])
    return lsys


def rr_system(sid=6643, details=DETAILS, sites=SITES):
    return parse_system(sid, details, sites, TGS, CATS)


def report(store, lsys, rr):
    return rr_match.compare(store.get_learned_system(lsys), store.list_learned_sites(lsys),
                            store.learned_talkgroups(lsys, include_hidden=True),
                            store.learned_voice_freqs(lsys), rr)


def test_trs_refs_walks_nested_replies():
    reply = {"countyName": "Maricopa", "cats": [{"subcats": {"item": [{"sid": 13760, "sName": "AA Sky Harbor"}]}}],
             "trsList": {"item": [{"sid": "6643", "sName": "RWC", "sType": "8"}, {"sid": 6643}]}}
    assert sorted(r["sid"] for r in trs_refs(reply)) == [6643, 13760]


def test_clean_match(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lsys = learned(s)
    r = report(s, lsys, rr_system())
    assert r["ids"] == "match" and r["status"] == "match"
    assert r["sites"][0]["status"] == "ok" and r["sites"][0]["rr_site"] == "North (1-001)"
    assert r["talkgroups"]["heard"] == 2 and r["talkgroups"]["on_rr"] == 1
    assert r["talkgroups"]["missing"][0]["tgid"] == 300
    assert r["talkgroups"]["names"] == [{"tgid": 100, "name": "FD Dispatch", "yours": ""}]
    assert r["rr_sites_unheard"] == ["South (1-002)"]


def test_mismatches_are_flagged(tmp_path):
    s = Store(tmp_path / "squelch.db")
    # Control channel RR lists as a voice frequency, an unlisted secondary,
    # a different NAC, and a voice frequency RR doesn't know.
    lsys = learned(s, nac=0x2AA, cc=852.0125, alt=(851.7625,))
    s.save_candidates("run1", [{"freq_mhz": 855.4625, "power_db": -40, "duty": 1.0}], now=T)
    s.set_candidate_verdict("run1", 855.4625, "voice", lsys, detail="voice")
    r = report(s, lsys, rr_system())
    assert r["status"] == "issues"
    assert r["sites"][0]["status"] == "cc_as_voice"
    text = " ".join(i["text"] for i in r["issues"])
    assert "851.7625" in text and "NAC 2AA" in text and "855.4625" in text


def test_unknown_site_and_wrong_system(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lsys = learned(s, site=9, cc=853.0)
    r = report(s, lsys, rr_system())
    assert r["sites"][0]["status"] == "not_in_rr"
    assert "listed under South" in r["issues"][0]["text"]

    other = dict(DETAILS, sysid=[{"sysid": "777", "wacn": "BEE00"}])
    r = report(s, lsys, rr_system(details=other))
    assert r["ids"] == "different" and r["status"] == "different" and r["score"] < 0

    no_ids = dict(DETAILS, sysid=None)
    r = report(s, learned(s), rr_system(details=no_ids))
    assert r["ids"] == "unknown" and r["status"] == "unconfirmed"


class FakeRR:
    def __init__(self):
        self.calls = []
        self.systems = {6643: DETAILS, 5000: dict(DETAILS, sName="Other", sysid=[{"sysid": "999", "wacn": "BEE00"}])}

    def fetch_system(self, creds, sid):
        self.calls.append(("fetch_system", sid))
        return parse_system(sid, self.systems[sid], SITES, TGS, CATS)

    def system_ids(self, creds, sid):
        self.calls.append(("system_ids", sid))
        d = self.systems[sid]
        return {"sid": sid, "name": d["sName"], "sysids": parse_system(sid, d, [], [], [])["sysids"]}

    def zip_info(self, creds, zipcode):
        self.calls.append(("zip_info", zipcode))
        if zipcode == "00000":
            return {"ctid": 0, "stid": 0}
        return {"ctid": 55, "stid": 4, "city": "Springfield"}

    def county_systems(self, creds, ctid):
        return [{"sid": 5000, "name": "Other", "type": ""}]

    def state_systems(self, creds, stid):
        raise RRError("no state call", 501)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("RR_APP_KEY", raising=False)
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    main.rr_client = FakeRR()
    rr_match._ids_cache.clear()
    rr_match._fetch_cache.clear()
    with TestClient(main.app) as c:
        c.main = main
        yield c


def sign_in(app):
    app.main.rr_creds.save("me", "pw", "key", {"username": "me"})


def test_check_api_search_and_import(app):
    store = app.main.store
    lsys = learned(store)
    url = f"/api/learned/systems/{lsys}/rr/check"

    assert app.post(url, json={}).status_code == 401              # not signed in
    sign_in(app)
    r = app.post(url, json={})
    assert r.status_code == 400 and "zip" in r.json()["detail"]
    assert app.post(url, json={"zip": "12"}).status_code == 400

    # The only system near this zip has another system ID.
    r = app.post(url, json={"zip": "62701"}).json()
    assert r["best"] is None and "None of the 1" in r["message"]
    assert app.get("/api/learned/rr").json()["zip"] == "62701"

    # Pasted link: compared, saved on the learned system.
    r = app.post(url, json={"system": "https://www.radioreference.com/db/sid/6643"}).json()
    assert r["best"]["status"] == "match" and r["best"]["rr_name"] == "Test County P25"
    row = next(x for x in app.get("/api/learned/systems").json() if x["id"] == lsys)
    assert row["rr_status"] == "match" and row["rr_report"]["rr_sid"] == 6643

    # Import saves the RR system and links the learned one to it.
    fetches = sum(1 for c in app.main.rr_client.calls if c[0] == "fetch_system")
    sys_ = app.post(f"/api/learned/systems/{lsys}/rr/import", json={"rr_sid": 6643}).json()
    assert sys_["rr_sid"] == 6643 and len(sys_["sites"]) == 2
    assert sum(1 for c in app.main.rr_client.calls if c[0] == "fetch_system") == fetches   # cached
    row = next(x for x in app.get("/api/learned/systems").json() if x["id"] == lsys)
    assert row["system_id"] == sys_["id"] and row["saved_rr_sid"] == 6643

    # Next check finds it through the saved system, no zip search.
    app.main.rr_client.calls.clear()
    r = app.post(url, json={}).json()
    assert r["best"]["rr_sid"] == 6643 and "saved" in r["searched"]
    assert not any(c[0] == "zip_info" for c in app.main.rr_client.calls)


def test_zip_search_finds_by_ids(app):
    store = app.main.store
    lsys = learned(store)
    sign_in(app)
    app.main.rr_client.county_systems = lambda creds, ctid: [{"sid": 5000}, {"sid": 6643}]
    r = app.post(f"/api/learned/systems/{lsys}/rr/check", json={"zip": "62701"}).json()
    assert r["best"]["rr_sid"] == 6643 and "2 RadioReference systems near 62701" in r["searched"]
    r = app.post(f"/api/learned/systems/{lsys}/rr/check", json={"zip": "00000"})
    assert r.status_code == 404
    assert app.post("/api/learned/systems/999/rr/check", json={}).status_code == 404


def test_each_site_is_checked_against_its_own_nac(tmp_path):
    """Simulcast cells of one system use different NACs (gobox: Maricopa
    County sites 1-33/34/36 are 493/494/496, the system was last heard on 495)."""
    s = Store(tmp_path / "squelch.db")
    lsys = s.learned_system(WACN, SYSID, 0x2AA, now=T, source="learn")
    rr = rr_system()
    nacs = {site["site_number"]: site["nac"] for site in rr["sites"]}
    for site_number, rr_nac in nacs.items():
        site = int(site_number)
        cc = next(f["freq_mhz"] for rs in rr["sites"] if rs["site_number"] == site_number
                  for f in rs["freqs"] if f["use"] in ("d", "a"))
        s.learned_site(lsys, 1, site, cc, [], "decoded", now=T, verified=True, nac=int(rr_nac, 16))
    r = report(s, lsys, rr)
    assert not any("NAC" in i["text"] for i in r["issues"])
    assert {row["nac"] for row in r["sites"]} == {n.upper().lstrip("0") or "0" for n in nacs.values()}


def test_site_without_its_own_nac_is_not_checked(tmp_path):
    s = Store(tmp_path / "squelch.db")
    lsys = s.learned_system(WACN, SYSID, 0x2AA, now=T, source="learn")
    s.learned_site(lsys, 1, 1, 851.0125, [], "decoded", now=T, verified=True)   # learned before v10
    r = report(s, lsys, rr_system())
    assert not any("NAC" in i["text"] for i in r["issues"])
