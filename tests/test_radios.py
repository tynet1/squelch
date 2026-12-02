import asyncio
import json

import pytest

from server import radios as radios_mod


@pytest.fixture
def marker(tmp_path, monkeypatch):
    m = tmp_path / ".radios_released"
    monkeypatch.setattr(radios_mod, "RADIOS_MARKER", m)
    return m


def make(calls, fail=()):
    async def systemctl(action, unit):
        calls.append(f"{action} {unit}")
        return (unit not in fail), ("boom" if unit in fail else "")

    async def before():
        # The marker is already there, so learn/analog won't start OP25 again.
        calls.append("free dongles (marker=%s)" % radios_mod.released())

    changes = []

    async def on_change(snap):
        changes.append(snap)

    return radios_mod.Radios(before_release=before, on_change=on_change, systemctl=systemctl), changes


def test_release_and_resume(marker):
    calls = []
    r, changes = make(calls)
    snap = asyncio.run(r.release())
    assert snap["released"] and snap["since"] and snap["last_error"] is None
    assert marker.exists()
    assert calls == ["free dongles (marker=True)", "stop squelch-sdrtrunk", "stop op25"]
    assert changes[-1]["type"] == "radios" and changes[-1]["released"]

    calls.clear()
    snap = asyncio.run(r.resume())
    assert not snap["released"] and not marker.exists()
    assert calls == ["start op25", "start squelch-sdrtrunk"]   # OP25 first


def test_release_reports_failures_but_stays_released(marker):
    calls = []
    r, _ = make(calls, fail=("op25",))
    snap = asyncio.run(r.release())
    assert snap["released"]
    assert "op25: boom" in snap["last_error"]


def test_release_twice_keeps_first_time(marker):
    r, _ = make([])
    asyncio.run(r.release())
    first = json.loads(marker.read_text())["at"]
    asyncio.run(r.release())
    assert json.loads(marker.read_text())["at"] == first


def test_check_cli(marker, capsys):
    assert radios_mod.main(["radios", "check"]) == 0
    marker.write_text("{}")
    assert radios_mod.main(["radios", "check"]) == 1
    assert "released" in capsys.readouterr().err


def test_api_switch_and_refusals(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from server import main, paths

    m = tmp_path / ".radios_released"
    monkeypatch.setattr(radios_mod, "RADIOS_MARKER", m)
    calls = []

    async def systemctl(action, unit):
        calls.append(f"{action} {unit}")
        return True, ""

    async def free():
        calls.append("free")

    monkeypatch.setattr(main.radios, "systemctl", systemctl)
    monkeypatch.setattr(main.radios, "before_release", free)
    with TestClient(main.app) as c:
        assert c.get("/api/radios").json()["released"] is False
        r = c.post("/api/radios", json={"on": False})
        assert r.status_code == 200 and r.json()["released"] is True
        assert "stop op25" in calls and "stop squelch-sdrtrunk" in calls
        assert c.post("/api/services/op25/restart").status_code == 409
        assert c.post("/api/services/squelch-sdrtrunk/restart").status_code == 409
        r = c.post("/api/radios", json={"on": True})
        assert r.json()["released"] is False and not m.exists()
        assert calls[-2:] == ["start op25", "start squelch-sdrtrunk"]
