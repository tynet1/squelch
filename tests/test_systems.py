"""
Tests for RadioReference sign-in/import and the saved-systems store.
The RR SOAP service is faked; run with:  python -m pytest tests
"""

import csv
import importlib
import os
import stat

import pytest
from fastapi.testclient import TestClient

from server.rr import RRError, parse_system, parse_system_id

# Shapes as zeep returns them after serialize_object (lists, nested dicts).
DETAILS = {"sName": "Test County P25", "sType": "Project 25 Phase II", "sFlavor": "",
           "sCity": "Springfield", "sysid": [{"sysid": "1A3", "wacn": "BEE00"}]}
SITES = [
    {"siteId": 101, "siteNumber": "001", "rfss": "1", "nac": "293", "siteDescr": "North",
     "siteCtid": 55, "lat": "40.1", "lon": "-89.2", "range": "15", "tdma_cc": "0",
     "siteFreqs": [{"lcn": 1, "freq": "851.0125", "use": "d"},
                   {"lcn": 2, "freq": "851.5125", "use": "a"},
                   {"lcn": 3, "freq": "852.0125", "use": None}]},
    {"siteId": 102, "siteNumber": "002", "rfss": "1", "nac": "294", "siteDescr": "South",
     "siteFreqs": {"item": [{"lcn": 1, "freq": "853.0", "use": "d"}]}},
]
TGS = [
    {"tgDec": 100, "tgAlpha": "FD Dispatch", "tgDescr": "Fire dispatch", "tgMode": "D", "tgCid": 7, "enc": 0},
    {"tgDec": 200, "tgAlpha": "PD Tac", "tgDescr": "Police tac", "tgMode": "TE", "tgCid": 8, "enc": 2},
]
CATS = [{"tgCid": 7, "tgCname": "Fire"}, {"tgCid": 8, "tgCname": "Law"}]


class FakeRR:
    def __init__(self):
        self.tgs = list(TGS)
        self.calls = []

    def get_user(self, creds):
        self.calls.append(("get_user", creds))
        if creds["password"] != "right":
            raise RRError("RadioReference sign-in failed: Invalid username or password", 401)
        return {"username": creds["username"], "sub_expires": "2027-01-01"}

    def fetch_system(self, creds, sid):
        self.calls.append(("fetch_system", sid))
        return parse_system(sid, DETAILS, SITES, self.tgs, CATS)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("RR_APP_KEY", raising=False)
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    main.rr_client = FakeRR()
    with TestClient(main.app) as c:
        c.main = main
        c.dir = tmp_path
        yield c


def read_trunk(path):
    with open(path) as f:
        rows = list(csv.reader(f, delimiter="\t", quotechar='"'))
    return dict(zip(rows[0], rows[1]))


def test_parse_system_id():
    assert parse_system_id("1234") == 1234
    assert parse_system_id("https://www.radioreference.com/db/sid/6643") == 6643
    assert parse_system_id("https://www.radioreference.com/db/sid/6643/download") == 6643
    with pytest.raises(RRError):
        parse_system_id("https://example.com/foo")


def test_parse_system_handles_rr_shapes():
    data = parse_system(9, DETAILS, SITES, TGS, CATS)
    assert data["wacn"] == "BEE00" and data["sysid"] == "1A3"
    assert [f["use"] for f in data["sites"][0]["freqs"]] == ["d", "a", ""]
    assert data["sites"][1]["freqs"][0]["freq_mhz"] == 853.0
    assert data["talkgroups"][1]["category"] == "Law"


def test_sign_in_stores_creds_privately_and_hides_password(app):
    r = app.post("/api/rr/account", json={"username": "tyler", "password": "wrong", "app_key": "k"})
    assert r.status_code == 401
    assert not (app.dir / "rr_account.json").exists()

    r = app.post("/api/rr/account", json={"username": "tyler", "password": "right", "app_key": "k"})
    assert r.status_code == 200, r.text
    f = app.dir / "rr_account.json"
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600

    acct = app.get("/api/rr/account").json()
    assert acct == {"signed_in": True, "username": "tyler", "sub_expires": "2027-01-01", "app_key_set": True}
    assert "right" not in app.get("/api/rr/account").text

    # Signing in again without an app key keeps the stored one.
    app.post("/api/rr/account", json={"username": "tyler", "password": "right"})
    assert app.get("/api/rr/account").json()["app_key_set"] is True

    app.delete("/api/rr/account")
    assert app.get("/api/rr/account").json()["signed_in"] is False


def test_import_requires_sign_in(app):
    r = app.post("/api/rr/import", json={"system": "6643"})
    assert r.status_code == 401


def test_import_persist_refresh_and_activate(app):
    app.post("/api/rr/account", json={"username": "tyler", "password": "right", "app_key": "k"})
    r = app.post("/api/rr/import", json={"system": "https://www.radioreference.com/db/sid/6643"})
    assert r.status_code == 200, r.text
    system = r.json()
    assert system["name"] == "Test County P25" and system["rr_sid"] == 6643
    assert len(system["sites"]) == 2 and system["talkgroup_count"] == 2

    sid = system["id"]
    north = system["sites"][0]
    # Local lockout survives a refresh; removed talkgroups disappear.
    assert app.patch(f"/api/systems/{sid}/talkgroups/100", json={"lockout": True, "priority": 1}).status_code == 200
    app.main.rr_client.tgs = TGS[:1]
    again = app.post("/api/rr/import", json={"system": "6643"}).json()
    assert again["id"] == sid and again["sites"][0]["id"] == north["id"]
    tgs = app.get(f"/api/systems/{sid}/talkgroups").json()
    assert tgs == [{"tgid": 100, "alpha": "FD Dispatch", "description": "Fire dispatch", "mode": "D",
                    "category": "Fire", "encrypted": 0, "priority": 1, "lockout": 1,
                    "edited": "", "local": 0, "global_lock": False}]

    # Survives a restart (new Store on the same file).
    from server.store import Store
    assert Store(app.dir / "squelch.db").list_systems()[0]["name"] == "Test County P25"

    r = app.post(f"/api/systems/{sid}/activate", json={"site_id": north["id"]})
    assert r.status_code == 200, r.text
    trunk = read_trunk(app.dir / "trunk.tsv")
    assert trunk == {"Sysname": "Test County P25", "Control Channel List": "851.0125,851.5125",
                     "Offset": "0", "NAC": "0x293", "Modulation": "cqpsk",
                     "TGID Tags File": "squelch_tags.tsv", "Whitelist": "",
                     "Blacklist": "squelch_blacklist.tsv", "Center Frequency": ""}
    assert (app.dir / "squelch_tags.tsv").read_text() == "100\tFD Dispatch\t1\n"
    assert (app.dir / "squelch_blacklist.tsv").read_text() == "100\n"

    listed = app.get("/api/systems").json()
    assert listed[0]["active"] is True
    assert app.get(f"/api/systems/{sid}").json()["active_site_id"] == north["id"]

    app.patch(f"/api/systems/{sid}", json={"modulation": "c4fm"})
    app.post(f"/api/systems/{sid}/activate", json={"site_id": system["sites"][1]["id"]})
    trunk = read_trunk(app.dir / "trunk.tsv")
    assert trunk["Control Channel List"] == "853.0" and trunk["NAC"] == "0x294" and trunk["Modulation"] == "c4fm"

    assert app.delete(f"/api/systems/{sid}").status_code == 200
    assert app.get("/api/systems").json() == []


def test_manual_entry_is_saved_and_nac_is_hex(app):
    r = app.post("/api/config", json={"name": "Hand\tTyped", "control_channels": ["851.0125", "", "852"],
                                      "nac": "293", "wacn": "0", "sysid": "0x1a3"})
    assert r.status_code == 200, r.text
    trunk = read_trunk(app.dir / "trunk.tsv")
    assert trunk["Sysname"] == "Hand Typed"
    assert trunk["Control Channel List"] == "851.0125,852.0"
    assert trunk["NAC"] == "0x293"
    systems = app.get("/api/systems").json()
    assert systems[0]["source"] == "manual" and systems[0]["sysid"] == "1a3" and systems[0]["active"]

    # Saving the same name again updates rather than duplicates.
    app.post("/api/config", json={"name": "Hand Typed", "control_channels": ["853.1"]})
    assert len(app.get("/api/systems").json()) == 1

    assert app.post("/api/config", json={"name": "X", "control_channels": ["abc"]}).status_code == 400


def test_set_priority_rewrites_tags_and_reloads(app, monkeypatch):
    assert app.put("/api/talkgroups/100/priority", json={"priority": 1}).status_code == 400   # no system yet
    app.post("/api/rr/account", json={"username": "u", "password": "right", "app_key": "k"})
    sid = app.post("/api/rr/import", json={"system": "6643"}).json()["id"]
    app.post(f"/api/systems/{sid}/activate", json={})
    sent = []

    async def fake_command(client, command, arg1=0):
        sent.append(command)
    monkeypatch.setattr(app.main, "_op25_command", fake_command)

    r = app.put("/api/talkgroups/200/priority", json={"priority": 1})
    assert r.status_code == 200 and r.json()["applied_now"]
    assert sent == ["reload"]
    tags = (app.dir / "squelch_tags.tsv").read_text().splitlines()
    assert "200\tPD Tac\t1" in tags
    assert {t["tgid"]: t["priority"] for t in app.get("/api/talkgroups").json()}[200] == 1
    assert app.put("/api/talkgroups/999/priority", json={"priority": 1}).status_code == 404
    assert app.put("/api/talkgroups/200/priority", json={"priority": 0}).status_code == 400
