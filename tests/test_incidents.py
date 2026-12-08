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
    assert ids(view="saved") == [a]
    assert ids(view="dismissed") == [b]
    assert ids(view="all") == [b, a, c]
    assert ids(view="active", since=now - 86400) == [a]
    store.update_incident(b, dismissed=0)                   # restore
    assert ids(view="dismissed") == []
    counts = store.incident_counts()
    assert counts == {"total": 3, "active": 3, "open": 3, "saved": 1, "dismissed": 0}
    assert store.incident_counts("Elsewhere")["total"] == 0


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
            assert get(view="saved", hours=0) == [old]
            r = c.patch(f"/api/incidents/{fire}", json={"dismissed": True}).json()
            assert r["dismissed"] > 0
            assert get(hours=0) == [old]
            assert get(view="dismissed", hours=0) == [fire]
            assert get(q="fire", view="all", hours=0) == [fire]
            counts = c.get("/api/incidents/counts", params={"system": ""}).json()
            assert (counts["active"], counts["saved"], counts["dismissed"]) == (1, 1, 1)
            assert c.patch(f"/api/incidents/{fire}", json={"dismissed": False}).json()["dismissed"] == 0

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
