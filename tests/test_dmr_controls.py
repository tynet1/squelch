"""Monitor's HOLD / SKIP / LOCKOUT / SCAN act on a DMR call when one is playing."""
from fastapi.testclient import TestClient

from server import main, sdrtrunk

CLIP = {"tgid": 110, "tag": "AA Ops 110", "system": "American Airlines", "call_id": 1}


def test_controls_on_a_dmr_call(monkeypatch):
    monkeypatch.setattr(main, "_last_tgid", None)
    monkeypatch.setattr(main.audio_hub, "clip_now", dict(CLIP))
    with TestClient(main.app) as c:
        r = c.post("/api/hold").json()
        assert r["dmr_hold"]["tgid"] == 110 and sdrtrunk.ingest.hold["system"] == "American Airlines"
        assert c.post("/api/hold").json()["dmr_hold"] is None            # same TG again releases
        c.post("/api/hold")
        assert c.post("/api/scan").status_code == 200 and sdrtrunk.ingest.hold is None

        assert c.post("/api/skip").json() == {"ok": True, "dmr": True}
        assert main.audio_hub._skip_clip is True

        assert c.post("/api/lockout").json()["dmr"] is True
        tgs = c.get("/api/sdrtrunk/talkgroups", params={"system": "American Airlines"}).json()["talkgroups"]
        assert next(t for t in tgs if t["tgid"] == 110)["lockout"] is True

        r = c.patch("/api/sdrtrunk/talkgroups/110", params={"system": "American Airlines"},
                    json={"lockout": False, "tag": "Ramp", "priority": 2})
        assert r.json()["tag"] == "Ramp" and r.json()["priority"] == 2 and not r.json()["lockout"]
        assert c.patch("/api/sdrtrunk/talkgroups/110", params={"system": "Nope"}, json={}).status_code == 404
        r = c.post("/api/dmr/hold", json={"system": "American Airlines", "tgid": 103})
        assert r.json()["dmr_hold"]["tgid"] == 103
        assert c.post("/api/dmr/hold", json={}).json()["dmr_hold"] is None


def test_p25_call_still_goes_to_op25(monkeypatch):
    monkeypatch.setattr(main, "_last_tgid", 11001)
    monkeypatch.setattr(main.audio_hub, "clip_now", dict(CLIP))
    sent = []

    async def fake(client, command, arg1=0):
        sent.append(command)

    monkeypatch.setattr(main, "_op25_command", fake)
    with TestClient(main.app) as c:
        c.post("/api/skip")
        c.post("/api/hold")
    assert sent == ["skip", "hold"] and sdrtrunk.ingest.hold is None
