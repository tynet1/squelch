"""
Tests for the analog receiver API. rtl_fm is replaced by scripts/mock_rtl_fm.py
and systemctl is stubbed, so no radio or root is needed.
"""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import analog

MOCK = str(Path(__file__).parent.parent / "scripts" / "mock_rtl_fm.py")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(analog, "CONFIG_PATH", tmp_path / "analog.json")
    monkeypatch.setattr(analog, "PAUSE_MARKER", tmp_path / ".analog_active")
    monkeypatch.setattr(analog, "RTL_FM_BIN", MOCK)
    monkeypatch.setattr(analog, "_op25_serials", lambda: ["AAA"])
    calls = []

    async def fake_systemctl(action):
        calls.append((action, (tmp_path / ".analog_active").exists()))
        return True
    monkeypatch.setattr(analog, "_systemctl", fake_systemctl)
    monkeypatch.setattr(analog, "tuner", analog.AnalogTuner())
    app = FastAPI()
    app.include_router(analog.router)
    with TestClient(app) as c:
        c.calls = calls
        c.tmp = tmp_path
        yield c


def test_presets_round_trip(client):
    r = client.post("/api/analog/presets", json={"name": "Fire", "freq_mhz": 154.43, "mode": "nbfm"})
    assert r.status_code == 200
    pid = r.json()["id"]
    assert [p["name"] for p in client.get("/api/analog/presets").json()] == ["Fire"]
    r = client.put(f"/api/analog/presets/{pid}", json={"name": "Fire 2", "freq_mhz": 154.43, "mode": "am"})
    assert r.json()["mode"] == "am"
    assert client.delete(f"/api/analog/presets/{pid}").status_code == 200
    assert client.get("/api/analog/presets").json() == []
    assert json.loads((client.tmp / "analog.json").read_text())["presets"] == []


def test_rejects_bad_tune(client):
    assert client.post("/api/analog/tune", json={"freq_mhz": 5}).status_code == 422
    assert client.post("/api/analog/tune", json={"freq_mhz": 146.52, "mode": "cw"}).status_code == 422


def test_dedicated_dongle_owned_by_op25_is_refused(client):
    client.put("/api/analog/settings", json={"device": "AAA", "share_with_op25": False, "ppm": 0})
    assert client.get("/api/analog/settings").json()["collides_with_op25"] is True
    r = client.post("/api/analog/tune", json={"freq_mhz": 146.52})
    assert r.status_code == 409
    assert client.calls == []


def test_shared_dongle_pauses_and_resumes_op25(client):
    r = client.post("/api/analog/tune", json={"freq_mhz": 146.52, "mode": "nbfm"})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["running"] and s["op25_paused"]
    # Marker must exist before OP25 is stopped...
    assert client.calls == [("stop", True)]
    assert (client.tmp / ".analog_active").exists()
    r = client.post("/api/analog/stop")
    assert not r.json()["running"] and not r.json()["op25_paused"]
    # ...and still exist while it is started again, then be gone.
    assert client.calls[-1] == ("start", True)
    assert not (client.tmp / ".analog_active").exists()


def test_busy_dongle_reports_error(client):
    client.put("/api/analog/settings", json={"device": "busy", "share_with_op25": True, "ppm": 0})
    r = client.post("/api/analog/tune", json={"freq_mhz": 146.52})
    assert r.status_code == 409
    assert "busy" in r.json()["detail"].lower()
    # OP25 was handed back after the failure.
    assert client.calls[-1][0] == "start"


def test_idle_timeout_stops_analog_and_restores_op25(tmp_path, monkeypatch):
    """Nobody listening (iPad locked, tab closed): analog gives the dongle back."""
    monkeypatch.setattr(analog, "PAUSE_MARKER", tmp_path / ".analog_active")
    monkeypatch.setattr(analog, "RTL_FM_BIN", MOCK)
    calls = []

    async def fake_systemctl(action):
        calls.append(action)
        return True
    monkeypatch.setattr(analog, "_systemctl", fake_systemctl)

    async def scenario():
        t = analog.AnalogTuner()
        t.idle_timeout = 0.6
        settings = {"device": "0", "share_with_op25": True, "ppm": 0}
        await t.tune(analog.TuneRequest(freq_mhz=146.52), settings)
        assert t.op25_paused and calls == ["stop"]

        # A listener keeps it alive past the timeout...
        q = asyncio.Queue()
        t.add_listener(q)
        await asyncio.sleep(1.0)
        assert t.running and t.op25_paused

        # ...and leaving starts the countdown.
        t.remove_listener(q)
        await asyncio.sleep(0.3)
        assert t.running
        await asyncio.sleep(0.8)
        assert not t.running and not t.op25_paused
        assert calls == ["stop", "start"]
        assert t.status()["stopped_idle"] is True
        assert not (tmp_path / ".analog_active").exists()
        await t.stop()

    asyncio.run(scenario())


def test_idle_timeout_when_nobody_ever_listens(tmp_path, monkeypatch):
    monkeypatch.setattr(analog, "PAUSE_MARKER", tmp_path / ".analog_active")
    monkeypatch.setattr(analog, "RTL_FM_BIN", MOCK)

    async def fake_systemctl(action):
        return True
    monkeypatch.setattr(analog, "_systemctl", fake_systemctl)

    async def scenario():
        t = analog.AnalogTuner()
        t.idle_timeout = 0.3
        await t.tune(analog.TuneRequest(freq_mhz=146.52), {"device": "0", "share_with_op25": True, "ppm": 0})
        assert t.running
        await asyncio.sleep(0.8)
        assert not t.running and not t.op25_paused

    asyncio.run(scenario())
