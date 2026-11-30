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
