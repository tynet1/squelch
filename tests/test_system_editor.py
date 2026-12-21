"""The system editor: change every part of a saved system, keep edits across
a RadioReference refresh, and one lockout list for the system in use."""

import time

import pytest

from tests.test_systems import FakeRR, TGS, app, read_trunk  # noqa: F401  (fixture)


@pytest.fixture
def commands(app, monkeypatch):
    sent = []

    async def fake_command(client, command, arg1=0):
        sent.append((command, arg1))
    monkeypatch.setattr(app.main, "_op25_command", fake_command)
    return sent


def rr_system(app):
    app.post("/api/rr/account", json={"username": "u", "password": "right", "app_key": "k"})
    return app.post("/api/rr/import", json={"system": "6643"}).json()


def test_create_and_edit_a_system_from_scratch(app):
    r = app.post("/api/systems", json={"name": "Hand Made", "system_type": "Project 25 Phase I",
                                       "wacn": "0xbee00", "sysid": "1a3", "notes": "line 1\nline 2"})
    assert r.status_code == 200, r.text
    sys_ = r.json()
    sid = sys_["id"]
    assert (sys_["source"], sys_["wacn"], sys_["sysid"], sys_["sites"]) == ("manual", "BEE00", "1A3", [])
    assert sys_["notes"] == "line 1\nline 2"

    r = app.post(f"/api/systems/{sid}/sites", json={
        "rfss": "1", "site_number": "4", "nac": "293", "description": "Downtown", "tdma_cc": True,
        "freqs": [{"freq_mhz": 851.0125, "use": "d"}, {"freq_mhz": 851.5125, "use": "a"},
                  {"freq_mhz": 852.1, "use": "", "lcn": 7}]})
    assert r.status_code == 200, r.text
    site = r.json()["sites"][0]
    assert (site["nac"], site["tdma_cc"], site["edited"]) == ("293", 1, 1)
    assert [f["use"] for f in site["freqs"]] == ["d", "a", ""]

    # Change the site: new frequency list replaces the old one.
    r = app.put(f"/api/systems/{sid}/sites/{site['id']}", json={
        "nac": "", "freqs": [{"freq_mhz": 853.0, "use": "d"}]})
    site = r.json()["sites"][0]
    assert site["nac"] == "" and site["description"] == "Downtown"
    assert site["freqs"] == [{"freq_mhz": 853.0, "lcn": None, "use": "d"}]

    r = app.patch(f"/api/systems/{sid}", json={"name": "Renamed", "modulation": "c4fm", "location": "Here"})
    assert (r.json()["name"], r.json()["modulation"], r.json()["location"]) == ("Renamed", "c4fm", "Here")
    assert r.json()["result"]["in_use"] is False
    assert r.json()["edited"] == ""                 # hand-made: nothing to protect from RR

    # Talkgroups: add, edit, refuse duplicates, delete.
    r = app.post(f"/api/systems/{sid}/talkgroups", json={"tgid": 500, "alpha": "Ops", "priority": 2})
    assert r.status_code == 200 and r.json()["talkgroup"]["local"] == 1
    assert app.post(f"/api/systems/{sid}/talkgroups", json={"tgid": 500}).status_code == 409
    r = app.patch(f"/api/systems/{sid}/talkgroups/500", json={"category": "Fire", "encrypted": 2, "mode": "DE"})
    tg = r.json()["talkgroup"]
    assert (tg["category"], tg["encrypted"], tg["mode"], tg["alpha"]) == ("Fire", 2, "DE", "Ops")
    assert app.delete(f"/api/systems/{sid}/talkgroups/500").status_code == 200
    assert app.get(f"/api/systems/{sid}/talkgroups").json() == []

    # Delete the site.
    assert app.delete(f"/api/systems/{sid}/sites/{site['id']}").json()["sites"] == []


@pytest.mark.parametrize("body", [
    {"name": ""}, {"wacn": "XYZ"}, {"wacn": "1234567"}, {"sysid": "10000"}, {"modulation": "fm"}])
def test_bad_system_fields_are_refused(app, body):
    sid = app.post("/api/systems", json={"name": "S"}).json()["id"]
    assert app.patch(f"/api/systems/{sid}", json=body).status_code == 400


@pytest.mark.parametrize("body", [
    {"freqs": [{"freq_mhz": 5, "use": "d"}]},
    {"freqs": [{"freq_mhz": 851.0, "use": "d"}, {"freq_mhz": 851.0, "use": "a"}]},
    {"freqs": [{"freq_mhz": 851.0, "use": "x"}]},
    {"nac": "1000"}, {"lat": 91}])
def test_bad_site_fields_are_refused(app, body):
    sid = app.post("/api/systems", json={"name": "S"}).json()["id"]
    assert app.post(f"/api/systems/{sid}/sites", json=body).status_code in (400, 422)


def test_rr_refresh_keeps_your_edits(app):
    sys_ = rr_system(app)
    sid = sys_["id"]
    north, south = sys_["sites"]

    app.patch(f"/api/systems/{sid}", json={"name": "My County"})
    app.put(f"/api/systems/{sid}/sites/{south['id']}", json={"freqs": [{"freq_mhz": 860.0, "use": "d"}]})
    app.post(f"/api/systems/{sid}/sites", json={"description": "Mine", "freqs": [{"freq_mhz": 855.0, "use": "d"}]})
    app.patch(f"/api/systems/{sid}/talkgroups/100", json={"alpha": "Fire Main"})
    app.post(f"/api/systems/{sid}/talkgroups", json={"tgid": 999, "alpha": "Added"})

    # RR changes the talkgroup's description and drops talkgroup 200.
    app.main.rr_client.tgs = [dict(TGS[0], tgDescr="Fire dispatch (new)")]
    again = app.post("/api/rr/import", json={"system": "6643"}).json()
    assert again["name"] == "My County"
    assert again["edited"] == "name"
    by_desc = {s["description"]: s for s in again["sites"]}
    assert set(by_desc) == {"North", "South", "Mine"}
    assert [f["freq_mhz"] for f in by_desc["South"]["freqs"]] == [860.0]
    assert len(by_desc["North"]["freqs"]) == 3
    tgs = {t["tgid"]: t for t in app.get(f"/api/systems/{sid}/talkgroups").json()}
    assert set(tgs) == {100, 999}
    assert tgs[100]["alpha"] == "Fire Main" and tgs[100]["description"] == "Fire dispatch (new)"
    assert tgs[100]["edited"] == "alpha"

    # Discarding edits makes it match RadioReference again.
    fresh = app.post("/api/rr/import", json={"system": "6643", "discard_edits": True}).json()
    assert fresh["name"] == "Test County P25" and fresh["edited"] == ""
    assert sorted(s["description"] for s in fresh["sites"]) == ["North", "South"]
    tgs = {t["tgid"]: t for t in app.get(f"/api/systems/{sid}/talkgroups").json()}
    assert set(tgs) == {100} and tgs[100]["alpha"] == "FD Dispatch"


def test_editing_the_system_in_use_updates_op25(app, commands):
    sys_ = rr_system(app)
    sid, north = sys_["id"], sys_["sites"][0]
    app.post(f"/api/systems/{sid}/activate", json={"site_id": north["id"]})

    r = app.patch(f"/api/systems/{sid}/talkgroups/100", json={"alpha": "Fire Main"}).json()
    assert r["result"] == {"in_use": True, "applied": True, "restart_needed": False}
    assert "100\tFire Main\t3" in (app.dir / "squelch_tags.tsv").read_text()
    assert commands[-1][0] == "reload"

    freqs = [{"freq_mhz": 851.0125, "use": "d"}, {"freq_mhz": 852.5, "use": "a"}]
    r = app.put(f"/api/systems/{sid}/sites/{north['id']}", json={"freqs": freqs}).json()
    assert r["result"]["restart_needed"] is True
    assert read_trunk(app.dir / "trunk.tsv")["Control Channel List"] == "851.0125,852.5"

    # Deleting the site in use moves on to the next one.
    r = app.delete(f"/api/systems/{sid}/sites/{north['id']}").json()
    assert app.main.store.get_setting("active_site_id") == str(r["sites"][0]["id"])
    assert read_trunk(app.dir / "trunk.tsv")["Control Channel List"] == "853.0"


def test_one_lockout_list(app, commands):
    """Groups-tab lockouts of the system in use land on its talkgroups; the
    editor's lockouts show up in the Lockout list; both reach OP25."""
    sys_ = rr_system(app)
    sid = sys_["id"]
    app.post(f"/api/systems/{sid}/activate", json={})
    bl = app.dir / "squelch_blacklist.tsv"

    # Groups tab locks out a talkgroup the system has: stored on the system.
    lists = app.put("/api/lists/lockout/200", json={"tag": "PD Tac"}).json()
    assert lists["lockout"] == [{"tgid": 200, "tag": "PD Tac", "scope": "system"}]
    assert app.main.tg_lists.count("lockout") == 0
    assert {t["tgid"]: t["lockout"] for t in app.get(f"/api/systems/{sid}/talkgroups").json()} == {100: 0, 200: 1}

    # One the system doesn't have goes on the every-system list.
    lists = app.put("/api/lists/lockout/777", json={"tag": "Other"}).json()
    assert [(e["tgid"], e["scope"]) for e in lists["lockout"]] == [(200, "system"), (777, "all")]
    assert bl.read_text() == "200\n777\n"

    # The editor's lockout is the same flag.
    app.patch(f"/api/systems/{sid}/talkgroups/100", json={"lockout": True})
    assert [e["tgid"] for e in app.get("/api/lists").json()["lockout"]] == [100, 200, 777]
    assert bl.read_text() == "100\n200\n777\n"
    assert app.main._is_locked(100)

    # Unlocking from the Groups tab clears the system flag too.
    app.delete("/api/lists/lockout/100")
    assert not app.main._is_locked(100)
    assert bl.read_text() == "200\n777\n"

    # Clear all clears both homes.
    app.delete("/api/lists/lockout")
    assert app.get("/api/lists").json()["lockout"] == []
    assert bl.read_text() == ""

    # A system that isn't in use doesn't affect the list.
    app.post(f"/api/systems/{sid}/talkgroups/bulk", json={"tgids": [100, 200], "lockout": True})
    other = app.post("/api/systems", json={"name": "Other"}).json()["id"]
    app.post(f"/api/systems/{other}/sites", json={"freqs": [{"freq_mhz": 851.0, "use": "d"}]})
    r = app.post(f"/api/systems/{other}/activate", json={}).json()
    # ...but only once OP25 runs it: until then the first system's rules stay.
    assert r["restart_needed"] is True
    assert [e["tgid"] for e in app.get("/api/lists").json()["lockout"]] == [100, 200]
    assert not app.main._confirm_running({"rx_sys": "Other"})   # no proof OP25 started again yet
    app.main._op25_restarted = True                     # Squelch restarted it
    assert app.main._confirm_running({"rx_sys": "Other"})
    assert app.get("/api/lists").json()["lockout"] == []


def test_bulk_priority(app):
    sid = rr_system(app)["id"]
    r = app.post(f"/api/systems/{sid}/talkgroups/bulk", json={"tgids": [100, 200, 300], "priority": 1})
    assert r.json()["changed"] == 2
    assert {t["priority"] for t in app.get(f"/api/systems/{sid}/talkgroups").json()} == {1}
    assert app.post(f"/api/systems/{sid}/talkgroups/bulk", json={"tgids": [100], "priority": 0}).status_code == 400


def test_add_heard_sites_and_talkgroups(app):
    sid = rr_system(app)["id"]
    store = app.main.store
    now = time.time()
    lsys = store.learned_system(0xBEE00, 0x1A3, nac=0x293, now=now)
    store.link_learned_system(lsys, sid)
    store.learned_site(lsys, 1, 9, 856.1, [856.2], "decoded", now=now, nac=0x294)
    for tgid in (100, 4000, 4001):
        store.learned_call(lsys, tgid, now, 12)
    store.update_learned_talkgroup(lsys, 4000, name="Heard Ops")

    heard = app.get(f"/api/systems/{sid}/heard").json()
    assert [h["tgid"] for h in heard] == [4000, 4001]

    r = app.post(f"/api/systems/{sid}/heard/add", json={"tgids": [4000]}).json()
    assert r["added"] == 1
    tgs = {t["tgid"]: t for t in app.get(f"/api/systems/{sid}/talkgroups").json()}
    assert tgs[4000]["alpha"] == "Heard Ops" and tgs[4000]["local"] == 1
    assert app.post(f"/api/systems/{sid}/heard/add", json={}).json()["added"] == 1

    learned_site = app.get(f"/api/systems/{sid}").json()["learned_sites"][0]
    r = app.post(f"/api/systems/{sid}/sites/learned/{learned_site['id']}")
    added = [s for s in r.json()["sites"] if s["site_number"] == "9"][0]
    assert added["nac"] == "294" and added["rfss"] == "1"      # the site's own NAC, not the system's
    assert [(f["freq_mhz"], f["use"]) for f in added["freqs"]] == [(856.1, "d"), (856.2, "a")]
    assert app.post(f"/api/systems/{sid}/sites/learned/99999").status_code == 404


def test_unlocking_in_the_editor_clears_the_every_system_list(app, commands):
    """A lockout from before the lists were joined (lists.json) shows in the
    editor, and unlocking there really unlocks it."""
    sid = rr_system(app)["id"]
    app.main.tg_lists.add("lockout", 100, "FD Dispatch")
    tgs = {t["tgid"]: t for t in app.get(f"/api/systems/{sid}/talkgroups").json()}
    assert tgs[100]["global_lock"] is True and tgs[100]["lockout"] == 0
    r = app.patch(f"/api/systems/{sid}/talkgroups/100", json={"lockout": False}).json()
    assert r["talkgroup"]["global_lock"] is False
    assert app.main.tg_lists.count("lockout") == 0
    assert (app.dir / "squelch_blacklist.tsv").read_text() == ""
    assert commands[-1][0] == "reload"
