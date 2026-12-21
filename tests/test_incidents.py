"""Incidents page: saved and dismissed incidents, search, and retention."""
import importlib
import time

import pytest

from server.calls import CallLog
from server.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "squelch.db")


def add_call(store, started, tgid=100, tag="FD Dispatch", system="County", **kw):
    return store.add_call(started=started, duration=5, tgid=tgid, tag=tag, system=system,
                          file=kw.pop("file", None), size=kw.pop("size", 0), **kw)


def incident(store, title, when, calls=(), system="County", **kw):
    iid = store.add_incident(system, title, when, **kw)
    if calls:
        store.link_calls(iid, list(calls))
    return iid


def test_views_saved_and_dismissed(store):
    now = time.time()
    a = incident(store, "Structure fire", now - 60)
    b = incident(store, "Traffic stop", now - 30)
    c = incident(store, "Old alarm", now - 3 * 86400)
    store.update_incident(a, saved=1)
    store.update_incident(b, dismissed=now)
    ids = lambda **kw: [i["id"] for i in store.list_incidents(**kw)]
    assert ids(view="active") == [a, c]
    assert ids(view="open") == [a, c]              # live ones stay in Open, saved or not
    assert ids(view="saved") == []
    store.update_incident(a, status="closed")
    store.update_incident(c, status="closed")
    assert ids(view="open") == []
    assert ids(view="saved") == [a]
    assert ids(view="closed") == [c]
    assert ids(view="dismissed") == [b]
    assert ids(view="all") == [b, a, c]
    assert ids(view="active", since=now - 86400) == [a]
    store.update_incident(b, dismissed=0)                   # restore
    assert ids(view="dismissed") == []
    counts = store.incident_counts()
    assert counts == {"total": 3, "active": 3, "open": 1, "saved": 1, "closed": 1, "dismissed": 0}
    assert store.incident_counts(since=now - 86400)["closed"] == 0      # c is 3 days old
    assert store.incident_counts("Elsewhere")["total"] == 0


def test_filters_sort_and_facets(store):
    now = time.time()
    f1 = add_call(store, now - 300, tgid=100, tag="FD Dispatch")
    f2 = add_call(store, now - 200, tgid=100, tag="FD Dispatch")
    p1 = add_call(store, now - 100, tgid=250, tag="PD Tac 2")
    fire = incident(store, "Fire", now - 300, [f1, f2], kind="fire", priority="normal")
    chase = incident(store, "Pursuit", now - 100, [p1], kind="police", priority="high")
    low = incident(store, "Pothole", now - 50, kind="service", priority="low")
    ids = lambda **kw: [i["id"] for i in store.list_incidents(view="open", **kw)]
    assert ids(kind="fire") == [fire]
    assert ids(priority="high") == [chase]
    assert ids(tgid=100) == [fire]
    assert ids(sort="priority") == [chase, fire, low]
    assert ids(sort="calls")[0] == fire
    assert store.incident_counts(kind="fire")["open"] == 1
    assert store.incident_counts(new_since=0)["new"] == 3
    assert store.incident_counts("Elsewhere", new_since=0)["new"] == 0
    facets = store.incident_facets()
    assert {k["kind"] for k in facets["kinds"]} == {"fire", "police", "service"}
    assert [t["tgid"] for t in facets["talkgroups"]] == [100, 250]


def test_user_edits_win_over_claude(store):
    now = time.time()
    iid = incident(store, "Fire", now, summary="Engine on scene", priority="normal")
    store.update_incident(iid, by_user=True, title="House fire, Elm St", priority="high", notes="mine")
    assert store.get_incident(iid)["edited"] == "title,priority"
    store.save_ai_batch("County", {}, [(iid, {"title": "Fire knocked down", "summary": "Overhaul",
                                             "priority": "low", "status": "closed"})], [], [], "m")
    inc = store.get_incident(iid)
    assert (inc["title"], inc["priority"], inc["summary"], inc["status"]) == \
        ("House fire, Elm St", "high", "Overhaul", "closed")
    assert inc["notes"] == "mine"


def test_bulk_merge_and_move(store):
    now = time.time()
    c1, c2, c3 = (add_call(store, now - t) for t in (300, 200, 100))
    a = incident(store, "Fire A", now - 300, [c1])
    b = incident(store, "Fire B", now - 200, [c2], notes="from b")
    c = incident(store, "Other", now - 100, [c3])
    store.update_incident(b, saved=1)
    assert store.bulk_update_incidents([a, c, a], status="closed") == 2
    assert store.get_incident(c)["status"] == "closed"
    assert store.merge_incidents(a, [b, a])
    assert store.get_incident(b) is None
    inc = store.get_incident(a)
    assert inc["saved"] == 1 and "from b" in inc["notes"]
    assert store.incident_call_ids(a) == [c1, c2]
    assert inc["last"] == store.get_call(c2)["started"] if hasattr(store, "get_call") else True
    assert store.move_call(a, c2, c)
    assert store.incident_call_ids(a) == [c1] and store.incident_call_ids(c) == [c2, c3]
    assert not store.move_call(a, c2, c)                    # not in a any more
    assert store.delete_incidents([a, c, 999]) == 2


def test_search(store):
    now = time.time()
    a1 = add_call(store, now - 100, tgid=100, tag="FD Dispatch")
    a2 = add_call(store, now - 90, tgid=250, tag="PD Tac 2")
    store.save_transcript(a2, "done", "suspect vehicle a blue pickup heading north")
    fire = incident(store, "Structure fire", now - 100, [a1], summary="Engine 214 to 1200 W Main")
    chase = incident(store, "Pursuit", now - 90, [a2])
    q = lambda text: [i["id"] for i in store.list_incidents(q=text)]
    assert q("structure") == [fire]                # title
    assert q("1200 w main") == [fire]              # summary
    assert q("tac 2") == [chase]                   # talkgroup name
    assert q("250") == [chase]                     # talkgroup number
    assert q("blue pickup") == [chase]             # what was said
    assert q("pick*") == [chase]
    assert q("50%_\\") == []                       # LIKE wildcards are literal
    assert q('" ( )') == []                        # nothing searchable, no FTS error


def test_saved_incident_keeps_its_calls(tmp_path, store):
    old = time.time() - 40 * 86400
    kept = add_call(store, old, file="2026-01-01/a.mp3", size=100)
    gone = add_call(store, old + 10, file="2026-01-01/b.mp3", size=100)
    iid = incident(store, "Fire", old, [kept])
    store.update_incident(iid, saved=1)
    files = store.prune_calls(time.time() - 30 * 86400, 0)
    assert files == ["2026-01-01/b.mp3"]
    assert store.get_call(kept)["file"] and store.get_call(gone) is None
    store.update_incident(iid, saved=0)
    store.prune_calls(time.time() - 30 * 86400, 0)
    assert store.get_call(kept) is None
    # The incident outlives its calls: it has its own retention.
    assert store.get_incident(iid) is not None


def test_incident_retention(store):
    now = time.time()
    old = incident(store, "Old", now - 100 * 86400)
    saved = incident(store, "Saved", now - 100 * 86400)
    store.update_incident(saved, saved=1)
    new = incident(store, "New", now - 86400)
    assert store.prune_incidents(None) == 0                  # keep forever
    assert store.prune_incidents(now - 90 * 86400) == 1
    assert store.get_incident(old) is None
    assert store.get_incident(saved) and store.get_incident(new)


class _Hub:
    last_upstream_byte = None


def test_retention_settings_override_env_defaults(tmp_path, store):
    log = CallLog(store, _Hub(), tmp_path / "calls", lambda s: None, keep_days=30,
                  keep_bytes=2000 * 1024 * 1024, incidents_keep_days=90, disk_free=lambda p: 5 * 1024**3)
    assert (log.keep_days, log.keep_bytes, log.incidents_keep_days) == (30, 2000 * 1024 * 1024, 90)
    log.keep_days = 7
    log.keep_bytes = 500 * 1024 * 1024
    log.incidents_keep_days = 0
    st = log.status()
    assert (st["keep_days"], st["keep_mb"], st["incidents_keep_days"], st["disk_free_mb"]) == (7, 500, 0, 5120)
    now = time.time()
    c = add_call(store, now - 10 * 86400)
    i = incident(store, "Ancient", now - 1000 * 86400)
    log.prune()
    assert store.get_call(c) is None                 # past 7 days
    assert store.get_incident(i) is not None         # incidents: keep until deleted
    # 0 days for calls: no age limit.
    log.keep_days = 0
    c2 = add_call(store, now - 400 * 86400)
    log.prune()
    assert store.get_call(c2) is not None


def test_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("SQUELCH_RECORDINGS_DIR", str(tmp_path / "rec"))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    # The summarizer's loop closes incidents quiet for hours; left running it
    # races this test and sometimes closes "old" before the first check.
    monkeypatch.setattr(main.summarizer, "_close_stale", lambda: None)
    try:
        with TestClient(main.app) as c:
            st = main.store
            now = time.time()
            a = add_call(st, now - 60, system="")
            b = add_call(st, now - 30 * 86400, system="")
            fire = incident(st, "Structure fire", now - 60, [a], system="")
            old = incident(st, "Old alarm", now - 30 * 86400, [b], system="")
            get = lambda **p: [i["id"] for i in c.get("/api/incidents", params={"system": "", **p}).json()]
            assert get() == [fire]                               # last 24 hours, active
            assert get(hours=0) == [fire, old]                   # any time
            assert c.patch(f"/api/incidents/{old}", json={"saved": True}).json()["saved"] == 1
            assert get(view="open", hours=0) == [fire, old]
            r = c.patch(f"/api/incidents/{old}", json={"status": "closed", "kind": "fire", "notes": "n"}).json()
            assert (r["status"], r["kind"], r["notes"], r["edited"]) == ("closed", "fire", "n", "kind,status")
            assert c.patch(f"/api/incidents/{old}", json={"kind": "nope"}).status_code == 422
            assert get(view="saved", hours=0) == [old]
            r = c.patch(f"/api/incidents/{fire}", json={"dismissed": True}).json()
            assert r["dismissed"] > 0
            assert get(hours=0) == [old]
            assert get(view="dismissed", hours=0) == [fire]
            assert get(q="fire", view="all", hours=0) == [fire]
            counts = c.get("/api/incidents/counts", params={"system": ""}).json()
            assert (counts["active"], counts["saved"], counts["dismissed"]) == (1, 1, 1)
            assert c.patch(f"/api/incidents/{fire}", json={"dismissed": False}).json()["dismissed"] == 0
            assert get(view="open", kind="fire", hours=0) == []
            assert c.get("/api/incidents/facets", params={"system": ""}).json()["talkgroups"][0]["tgid"] == 100

            third = incident(st, "Fire, again", now - 50, system="")
            r = c.post("/api/incidents/bulk", json={"ids": [fire, third], "action": "close"}).json()
            assert r["changed"] == 2 and st.get_incident(third)["status"] == "closed"
            assert c.post("/api/incidents/bulk", json={"ids": [], "action": "close"}).status_code == 422
            r = c.post("/api/incidents/bulk", json={"filter": {"view": "closed", "system": ""}, "action": "dismiss"})
            assert r.json()["changed"] == 2 and get(view="closed", hours=0) == []      # fire, third (old is saved)
            c.post("/api/incidents/bulk", json={"ids": [fire, third], "action": "restore"})
            assert c.post("/api/incidents/bulk", json={"ids": [fire], "action": "explode"}).status_code == 422
            assert c.post("/api/incidents/merge", json={"into": fire, "ids": [third]}).json()["id"] == fire
            assert st.get_incident(third) is None
            assert c.post("/api/incidents/merge", json={"into": 999, "ids": [fire]}).status_code == 404
            spare = incident(st, "Spare", now - 40, system="")
            assert c.post(f"/api/incidents/{fire}/calls/{a}/move", json={"to": spare}).json()["ok"]
            assert st.incident_call_ids(spare) == [a]
            assert c.post(f"/api/incidents/{fire}/calls/{a}/move", json={"to": spare}).status_code == 404
            assert c.post("/api/incidents/bulk", json={"ids": [spare], "action": "delete"}).json()["changed"] == 1

            s = c.get("/api/calls/settings").json()
            assert s["keep_days"] == 30 and s["incidents_keep_days"] == 90
            assert c.put("/api/calls/settings", json={"keep_days": 0.5}).status_code == 400
            assert c.put("/api/calls/settings", json={"keep_mb": 1}).status_code == 400
            assert c.put("/api/calls/settings", json={"incidents_keep_days": -1}).status_code == 400
            s = c.put("/api/calls/settings", json={"keep_days": 7, "incidents_keep_days": 14}).json()
            assert (s["keep_days"], s["incidents_keep_days"]) == (7, 14)
            # Pruned at once: the old call goes, but it's in a saved incident.
            assert st.get_call(b) is not None and st.get_incident(old) is not None
            c.patch(f"/api/incidents/{old}", json={"saved": False})
            c.put("/api/calls/settings", json={"keep_days": 7})
            assert st.get_call(b) is None and st.get_incident(old) is None
            assert c.put("/api/calls/settings", json={"save_audio": False}).json()["save_audio"] is False
    finally:
        monkeypatch.undo()
        importlib.reload(paths)


# ── review round 6, 11/12: moving a call between incidents ──
def test_move_to_a_missing_incident_keeps_the_call_where_it_was(store):
    c = add_call(store, 100.0)
    a = incident(store, "A", 100.0, [c])
    b = incident(store, "B", 100.0)
    store.delete_incidents([b])
    assert not store.move_call(a, c, b)
    assert store.incident_call_ids(a) == [c]


def test_failed_move_changes_nothing(store):
    import sqlite3
    c = add_call(store, 100.0)
    a = incident(store, "A", 100.0, [c])
    b = incident(store, "B", 100.0)
    # The unlink fails after the link went in: both must roll back.
    store._db.execute("CREATE TEMP TRIGGER no_unlink BEFORE DELETE ON incident_calls "
                      "BEGIN SELECT RAISE(ABORT, 'disk I/O error'); END")
    with pytest.raises(sqlite3.DatabaseError):
        store.move_call(a, c, b)
    store._db.execute("DROP TRIGGER no_unlink")
    assert store.incident_call_ids(a) == [c] and store.incident_call_ids(b) == []


def test_move_updates_both_time_ranges(store):
    c100, c200 = add_call(store, 100.0), add_call(store, 200.0)
    a = incident(store, "A", 100.0, [c100, c200])
    b = incident(store, "B", 500.0, [add_call(store, 500.0)])
    assert (store.get_incident(a)["first"], store.get_incident(a)["last"]) == (100.0, 200.0)
    assert store.move_call(a, c200, b)
    assert (store.get_incident(a)["first"], store.get_incident(a)["last"]) == (100.0, 100.0)
    assert (store.get_incident(b)["first"], store.get_incident(b)["last"]) == (200.0, 500.0)


def test_emptied_incident_keeps_its_time_range(store):
    c = add_call(store, 100.0)
    a = incident(store, "A", 100.0, [c])
    b = incident(store, "B", 300.0, [add_call(store, 300.0)])
    assert store.move_call(a, c, b)
    inc = store.get_incident(a)
    assert store.incident_call_ids(a) == [] and (inc["first"], inc["last"]) == (100.0, 100.0)


def test_removing_a_call_shrinks_the_range(store):
    c100, c200 = add_call(store, 100.0), add_call(store, 200.0)
    a = incident(store, "A", 100.0, [c100, c200])
    assert store.unlink_call(a, c200)
    assert store.get_incident(a)["last"] == 100.0
