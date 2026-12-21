"""Call log: cutting the shared stream into one file per call."""
import asyncio
import time

import pytest

from server.calls import CallLog
from server.store import Store


class FakeHub:
    def __init__(self):
        self.last_upstream_byte = None
        self.muted_now = False

    def subscribe(self):
        return asyncio.Queue()

    def unsubscribe(self, q):
        pass


class Harness:
    """Drives CallLog.step with a fake clock and a fake OP25 status."""

    def __init__(self, tmp_path, **kw):
        self.store = Store(tmp_path / "squelch.db")
        self.hub = FakeHub()
        self.now = 1000.0
        self.status = None            # (taken_at, info)
        self.logged = []
        self.log = CallLog(self.store, self.hub, tmp_path / "calls", self.info,
                           self.logged.append, enabled=True, disk_free=lambda p: 10**12, **kw)

    def info(self, since):
        if self.status and self.status[0] >= since:
            return self.status[1]
        return None

    def run(self, coro):
        return asyncio.run(coro)

    def tick(self, seconds=0.5, voice=True, chunk=b"x" * 100, tg=None):
        self.now += seconds
        if voice:
            self.hub.last_upstream_byte = self.now
        if tg is not None:
            self.status = (self.now, {"tgid": tg, "tag": f"TG{tg}", "system": "County",
                                      "src": 4455, "freq": 851e6})
        asyncio.run(self.log.step(chunk, self.now))


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    monkeypatch.setattr(time, "monotonic", lambda: harness.now)
    return harness


def test_one_call_one_file(h, tmp_path):
    h.tick(tg=None)          # voice starts before the status poll catches up
    h.tick(tg=100)
    for _ in range(4):
        h.tick()
    assert h.log.current is not None
    for _ in range(5):
        h.tick(voice=False)
    assert h.log.current is None
    [call] = h.store.list_calls()
    assert call["tgid"] == 100 and call["tag"] == "TG100" and call["src"] == 4455
    assert call["duration"] == pytest.approx(2.5)
    path = h.log.path_of(call)
    assert path.exists() and path.stat().st_size == call["size"] > 0
    assert h.logged and h.logged[0]["id"] == call["id"]


def test_stale_status_is_not_used(h):
    h.status = (h.now - 5, {"tgid": 999, "tag": "old"})
    h.tick()
    h.tick(tg=200)
    for _ in range(5):
        h.tick(voice=False)
    assert [c["tgid"] for c in h.store.list_calls()] == [200]


def test_talkgroup_change_without_gap_splits(h):
    h.tick(tg=100)
    h.tick()
    h.tick(tg=200)
    h.tick()
    for _ in range(5):
        h.tick(voice=False)
    assert sorted(c["tgid"] for c in h.store.list_calls()) == [100, 200]


def test_muted_call_logged_without_audio(h):
    h.hub.muted_now = True
    h.tick(tg=300)
    h.tick()
    for _ in range(5):
        h.tick(voice=False)
    [call] = h.store.list_calls()
    assert call["muted"] == 1 and call["file"] is None


def test_audio_off_still_logs(h):
    h.log.save_audio = False
    h.tick(tg=100)
    for _ in range(5):
        h.tick(voice=False)
    [call] = h.store.list_calls()
    assert call["file"] is None


def test_blip_without_talkgroup_is_dropped(h):
    h.tick()
    for _ in range(5):
        h.tick(voice=False)
    assert h.store.list_calls() == []


def test_long_call_is_split(tmp_path, monkeypatch):
    h = Harness(tmp_path, max_call=3.0)
    monkeypatch.setattr(time, "monotonic", lambda: h.now)
    h.tick(tg=100)
    for _ in range(8):
        h.tick()
    for _ in range(5):
        h.tick(voice=False)
    calls = h.store.list_calls()
    assert len(calls) == 2 and all(c["tgid"] == 100 for c in calls)


def test_prune_keeps_starred(h):
    for tg in (1, 2, 3):
        h.tick(tg=tg)
        h.tick()
        for _ in range(5):
            h.tick(voice=False)
    calls = h.store.list_calls()
    starred = calls[-1]                                 # the oldest
    h.store.set_call_keep(starred["id"], True)
    h.log.keep_bytes = 0
    h.log.prune()
    left = {c["id"]: c for c in h.store.list_calls()}
    assert left[starred["id"]]["file"] and h.log.path_of(left[starred["id"]]).exists()
    assert all(c["file"] is None for i, c in left.items() if i != starred["id"])
    # and age: everything unstarred older than keep_days goes
    h.log.keep_days = -1
    h.log.prune()
    assert [c["id"] for c in h.store.list_calls()] == [starred["id"]]


def test_search(tmp_path):
    s = Store(tmp_path / "squelch.db")
    s.add_call(started=1, tgid=100, tag="FD Dispatch")
    s.add_call(started=2, tgid=200, tag="PD Tac", src=7788)
    assert [c["tgid"] for c in s.list_calls(q="dispatch")] == [100]
    assert [c["tgid"] for c in s.list_calls(q="778")] == [200]
    assert [c["tgid"] for c in s.list_calls(tgid=100)] == [100]
    assert [c["tgid"] for c in s.list_calls(before=2)] == [100]


def test_api(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("SQUELCH_RECORDINGS_DIR", str(tmp_path / "rec"))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            f = tmp_path / "rec" / "calls" / "2026-11-30" / "a.mp3"
            f.parent.mkdir(parents=True)
            f.write_bytes(b"ID3fake")
            cid = main.store.add_call(started=time.time(), duration=3, tgid=100, tag="FD",
                                      file="2026-11-30/a.mp3", size=7)
            [row] = c.get("/api/calls").json()
            assert row["id"] == cid
            assert c.get(f"/api/calls/{cid}/audio").content == b"ID3fake"
            # Safari probes media with a byte range and wants a 206
            r = c.get(f"/api/calls/{cid}/audio", headers={"Range": "bytes=0-1"})
            assert r.status_code == 206 and r.content == b"ID"
            assert c.patch(f"/api/calls/{cid}", json={"keep": True}).json()["keep"] == 1
            assert c.put("/api/calls/settings", json={"save_audio": False}).json()["save_audio"] is False
            assert c.delete(f"/api/calls/{cid}").status_code == 200
            assert not f.exists()
            assert c.get(f"/api/calls/{cid}/audio").status_code == 404
            # a crafted file path can't escape the calls folder
            bad = main.store.add_call(started=1, tgid=1, file="../../squelch.db", size=1)
            assert c.get(f"/api/calls/{bad}/audio").status_code == 404
    finally:
        importlib.reload(paths)


def test_stats(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            now = time.time()
            for i in range(3):
                main.store.add_call(started=now - 60 * i, duration=10, tgid=100, tag="FD")
            main.store.add_call(started=now - 3 * 3600, duration=5, tgid=200, tag="PD")
            main.store.add_call(started=now - 3 * 86400, duration=5, tgid=300, tag="Old")
            day = c.get("/api/calls/stats").json()
            assert day["slots"] == 24 and day["total_calls"] == 4
            fd, pd = day["talkgroups"]
            assert (fd["tgid"], fd["calls"], fd["seconds"]) == (100, 3, 30)
            assert fd["slots"][-1] >= 1 and sum(fd["slots"]) == 3
            assert sum(pd["slots"]) == 1
            week = c.get("/api/calls/stats?days=7").json()
            assert week["slots"] == 28 and {t["tgid"] for t in week["talkgroups"]} == {100, 200, 300}
    finally:
        importlib.reload(paths)


def test_muted_then_unmuted_call_keeps_audio(tmp_path, monkeypatch):
    """The real gate feeding the real call log: TG 200 after a muted TG 100."""
    from server.audio import AudioHub, _CallGate

    h = Harness(tmp_path)
    monkeypatch.setattr(time, "monotonic", lambda: h.now)
    muted = {100: True, 200: False}
    hub = AudioHub(mute_gate=lambda start: muted.get((h.info(start) or {}).get("tgid")))
    h.log.hub = h.hub = hub
    gate = _CallGate(hub)

    class W:
        async def write_pcm(self, data):
            pass

    async def frame():
        await gate.frame(W(), b"\x01\x02" * 160)

    def call(tg):
        gate.begin(h.now + 0.5)
        h.tick()                     # first chunk arrives before the status
        h.run(frame())
        h.tick(tg=tg)
        h.run(frame())
        h.tick()
        h.run(frame())
        gate.end()
        for _ in range(5):
            h.tick(voice=False)

    call(100)
    call(200)
    calls = {c["tgid"]: c for c in h.store.list_calls()}
    assert calls[100]["muted"] == 1 and calls[100]["file"] is None
    assert calls[200]["muted"] == 0 and calls[200]["file"]


def test_emergency_call_is_flagged(h):
    h.tick(tg=100)
    h.status[1]["emergency"] = True     # the bit shows up mid-call
    h.tick()
    h.status = (h.now, {**h.status[1], "emergency": False})
    h.tick()
    for _ in range(5):
        h.tick(voice=False)
    h.tick(tg=200)
    for _ in range(5):
        h.tick(voice=False)
    calls = {c["tgid"]: c for c in h.store.list_calls()}
    assert calls[100]["emergency"] == 1 and calls[200]["emergency"] == 0


def test_sort_and_offset(tmp_path):
    s = Store(tmp_path / "squelch.db")
    for i, d in enumerate([5, 30, 1, 12]):
        s.add_call(started=100 + i, duration=d, tgid=100)
    assert [c["duration"] for c in s.list_calls(sort="longest")] == [30, 12, 5, 1]
    assert [c["duration"] for c in s.list_calls(sort="shortest")] == [1, 5, 12, 30]
    assert [c["started"] for c in s.list_calls(sort="oldest")] == [100, 101, 102, 103]
    assert [c["duration"] for c in s.list_calls(sort="longest", limit=2, offset=2)] == [5, 1]
    assert [c["started"] for c in s.list_calls(sort="bogus", limit=1)] == [103]


def test_related_calls(tmp_path):
    s = Store(tmp_path / "squelch.db")
    ids = {}
    for t, tg in [(0, 1), (100, 1), (200, 2), (300, 1), (400, 1), (500, 2), (600, 1), (700, 1), (2000, 1)]:
        ids[t] = s.add_call(started=1000 + t, duration=5, tgid=tg)
    got = [c["started"] - 1000 for c in s.related_calls(ids[400])]
    assert got == [100, 300, 400, 600, 700]
    got = [c["started"] - 1000 for c in s.related_calls(ids[400], same_tg=False)]
    assert got == [200, 300, 400, 500, 600]
    # nothing within the window: just the call itself
    assert [c["id"] for c in s.related_calls(ids[2000])] == [ids[2000]]
    assert [c["started"] - 1000 for c in s.related_calls(ids[0], n=1)] == [0, 100]
    assert s.related_calls(9999) is None
    # unknown talkgroup calls group with each other
    a = s.add_call(started=5000, tgid=None)
    b = s.add_call(started=5010, tgid=None)
    assert [c["id"] for c in s.related_calls(a)] == [a, b]


def test_call_talkgroups(tmp_path):
    s = Store(tmp_path / "squelch.db")
    s.add_call(started=1, tgid=100, tag="FD")
    s.add_call(started=3, tgid=200, tag="PD")
    s.add_call(started=2, tgid=100, tag="FD")
    s.add_call(started=4, tgid=None)
    assert [(t["tgid"], t["calls"]) for t in s.call_talkgroups()] == [(200, 1), (100, 2)]


def test_export_api(tmp_path, monkeypatch):
    import csv
    import importlib
    import io
    import zipfile
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("SQUELCH_RECORDINGS_DIR", str(tmp_path / "rec"))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            folder = tmp_path / "rec" / "calls" / "2026-11-30"
            folder.mkdir(parents=True)
            (folder / "a.mp3").write_bytes(b"ID3aaaa")
            now = time.time()
            a = main.store.add_call(started=now - 30, duration=3, tgid=100, tag="FD Dispatch",
                                    src=7, freq=851.0125e6, file="2026-11-30/a.mp3", size=7)
            b = main.store.add_call(started=now - 20, duration=9, tgid=100, tag="=cmd()")
            main.store.add_call(started=now - 10, duration=1, tgid=200, tag="PD")
            main.store.set_unit(7, "Engine 7")

            assert [t["tgid"] for t in c.get("/api/calls/talkgroups").json()] == [200, 100]
            assert [r["id"] for r in c.get("/api/calls?sort=longest&limit=1").json()] == [b]
            assert c.get("/api/calls?sort=nope").status_code == 422
            rel = c.get(f"/api/calls/{a}/related").json()
            assert [r["id"] for r in rel["calls"]] == [a, b]
            assert len(c.get(f"/api/calls/{a}/related?scope=all").json()["calls"]) == 3
            assert c.get("/api/calls/9999/related").status_code == 404

            r = c.get("/api/calls/export?tgid=100")
            assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
            assert "squelch-calls-" in r.headers["content-disposition"]
            z = zipfile.ZipFile(io.BytesIO(r.content))
            names = z.namelist()
            assert names[0] == "calls.csv" and len(names) == 2
            assert z.read(names[1]) == b"ID3aaaa" and "FD-Dispatch" in names[1]
            rows = list(csv.DictReader(io.StringIO(z.read("calls.csv").decode("utf-8-sig"))))
            assert [int(x["id"]) for x in rows] == [a, b]
            assert rows[0]["unit_name"] == "Engine 7" and rows[0]["frequency_mhz"] == "851.01250"
            assert rows[0]["audio_file"] == names[1] and rows[1]["audio_file"] == ""
            assert rows[1]["talkgroup"] == "'=cmd()"     # no spreadsheet formulas

            r = c.get(f"/api/calls/export?ids={b}&format=csv")
            assert r.headers["content-type"].startswith("text/csv")
            assert len(list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))) == 1
            assert c.get("/api/calls/export?tgid=999").status_code == 404
            assert c.get("/api/calls/export?ids=1,x").status_code == 400
    finally:
        importlib.reload(paths)


def test_system_filter_store(tmp_path):
    s = Store(tmp_path / "squelch.db")
    a = s.add_call(started=100, tgid=1, tag="PD", system="Metro")
    s.add_call(started=110, tgid=1, tag="Ops", system="Airline DMR")
    b = s.add_call(started=120, tgid=2, tag="FD", system="Metro")
    s.add_call(started=130, tgid=3, system="")
    assert [c["id"] for c in s.list_calls(system="Metro")] == [b, a]
    assert len(s.list_calls()) == 4
    assert [t["tgid"] for t in s.call_talkgroups("Airline DMR")] == [1]
    assert [t["tgid"] for t in s.call_talkgroups()] == [3, 2, 1]
    assert [(x["system"], x["calls"]) for x in s.call_systems()] == [("", 1), ("Metro", 2), ("Airline DMR", 1)]
    assert {r["tgid"] for r in s.call_stats(0, 3600, "Metro")} == {1, 2}
    # Related calls stay on the call's own system, even for "all talkgroups".
    assert [c["id"] for c in s.related_calls(a)] == [a]
    assert [c["id"] for c in s.related_calls(a, same_tg=False)] == [a, b]


def test_system_filter_api(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("SQUELCH_RECORDINGS_DIR", str(tmp_path / "rec"))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            now = time.time()
            a = main.store.add_call(started=now - 30, duration=3, tgid=100, tag="PD", system="Metro")
            main.store.add_call(started=now - 20, duration=3, tgid=100, tag="Ops", system="Airline DMR")

            # No system set up: "this system" shows nothing, everything still reachable.
            assert c.get("/api/calls/systems").json()["active"] is None
            assert c.get("/api/calls?system=@active").json() == []
            assert len(c.get("/api/calls").json()) == 2

            (tmp_path / "trunk.tsv").write_text(
                '"Sysname"\t"Control Channel List"\t"Offset"\t"NAC"\t"Modulation"\t"TGID Tags File"\n'
                '"Metro"\t"851.0125"\t"0"\t"0"\t"cqpsk"\t""\n')
            res = c.get("/api/calls/systems").json()
            assert res["active"] == "Metro"
            assert {x["system"] for x in res["systems"]} == {"Metro", "Airline DMR"}
            assert [r["id"] for r in c.get("/api/calls?system=@active").json()] == [a]
            assert [r["tag"] for r in c.get("/api/calls?system=Airline%20DMR").json()] == ["Ops"]
            assert [t["tag"] for t in c.get("/api/calls/talkgroups?system=@active").json()] == ["PD"]
            stats = c.get("/api/calls/stats?system=@active").json()
            assert stats["total_calls"] == 1 and stats["talkgroups"][0]["tag"] == "PD"
            assert c.get("/api/calls/stats").json()["total_calls"] == 2
            r = c.get("/api/calls/export?system=@active&format=csv")
            assert r.status_code == 200 and "Airline" not in r.text
            assert c.get("/api/calls/export?system=Nowhere&format=csv").status_code == 404
    finally:
        importlib.reload(paths)


def test_settings_refuse_an_archive_past_the_keep_limit(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("SQUELCH_RECORDINGS_DIR", str(tmp_path / "rec"))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            main.call_log.archive_dir = tmp_path
            assert c.put("/api/calls/settings", json={"keep_days": 30, "archive_days": 7}).status_code == 200
            r = c.put("/api/calls/settings", json={"archive_days": 30})
            assert r.status_code == 400 and "never reach the archive" in r.json()["detail"]
            assert c.put("/api/calls/settings", json={"keep_days": 5}).status_code == 400
            assert c.put("/api/calls/settings", json={"archive_days": 29}).status_code == 200
            assert c.put("/api/calls/settings", json={"keep_days": 0}).status_code == 200   # no age limit
            main.call_log.archive_dir = None
            assert c.put("/api/calls/settings", json={"keep_days": 5}).status_code == 200   # archive off
    finally:
        importlib.reload(paths)
