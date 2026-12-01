"""Learn mode takeover: OP25 stopped and given back, time limit, crash recovery."""
import asyncio
import importlib

import pytest
from fastapi.testclient import TestClient

from server import learn_mode
from server.store import Store


@pytest.fixture
def svc(tmp_path, monkeypatch):
    calls = []

    async def fake(action):
        calls.append(action)
        return True
    monkeypatch.setattr(learn_mode, "_systemctl", fake)
    monkeypatch.setattr(learn_mode, "LEARN_MARKER", tmp_path / ".learn_active")
    real_sleep = asyncio.sleep
    monkeypatch.setattr(learn_mode.asyncio, "sleep", lambda s: real_sleep(0))
    return calls


def run(coro):
    return asyncio.run(coro)


def test_start_stop_gives_op25_back(tmp_path, svc):
    store = Store(tmp_path / "squelch.db")
    events = []

    async def on_change(snap):
        events.append(snap["active"])

    async def go():
        lm = learn_mode.LearnMode(store, on_change=on_change, analog_busy=lambda: False)
        st = await lm.start(["800", "bogus", "800"], 30)
        assert st["active"] and st["run"]["bands"] == ["800"]
        assert learn_mode.LEARN_MARKER.exists()
        assert svc == ["stop"]
        with pytest.raises(learn_mode.LearnError):
            await lm.start(["700"], 30)
        for _ in range(50):            # let the engine task get going
            if lm.status()["run"]["stage"] == "waiting":
                break
            await asyncio.sleep(0)
        assert lm.status()["run"]["stage"] == "waiting"
        st = await lm.stop()
        assert not st["active"] and st["last"]["reason"] == "stopped"
        await asyncio.sleep(0)
        return lm

    run(go())
    assert svc == ["stop", "start"]
    assert not learn_mode.LEARN_MARKER.exists()
    assert events[-1] is False and True in events


def test_refuses_bad_requests(tmp_path, svc):
    store = Store(tmp_path / "squelch.db")

    async def go():
        lm = learn_mode.LearnMode(store, analog_busy=lambda: True)
        for bands, minutes in ((["800"], 30), ([], 30), (["800"], 0), (["800"], 999)):
            with pytest.raises(learn_mode.LearnError):
                await lm.start(bands, minutes)
    run(go())
    assert svc == []


def test_time_limit_and_finish(tmp_path, svc, monkeypatch):
    store = Store(tmp_path / "squelch.db")
    monkeypatch.setattr(learn_mode, "SECONDS_PER_MINUTE", 0.05)

    async def go():
        lm = learn_mode.LearnMode(store, analog_busy=lambda: False)
        await lm.start(["700"], 1)
        await asyncio.wait_for(lm.task, 5)
        assert lm.last_run()["reason"] == "time limit"

        async def quick(run):
            run.candidates.append({"freq_mhz": 851.0125, "verdict": "p25_cc"})
        lm.engine = quick
        await lm.start(["700"], 1)
        await asyncio.wait_for(lm.task, 5)
        last = lm.last_run()
        assert (last["reason"], last["control_channels"]) == ("finished", 1)

        async def broken(run):
            raise RuntimeError("rtl_power missing")
        lm.engine = broken
        await lm.start(["700"], 1)
        await asyncio.wait_for(lm.task, 5)
        assert lm.last_run()["reason"] == "error: rtl_power missing"
    run(go())
    assert svc == ["stop", "start"] * 3
    assert not learn_mode.LEARN_MARKER.exists()


def test_failed_stop_leaves_no_marker(tmp_path, monkeypatch):
    async def fail(action):
        return False
    monkeypatch.setattr(learn_mode, "_systemctl", fail)
    monkeypatch.setattr(learn_mode, "LEARN_MARKER", tmp_path / ".learn_active")
    lm = learn_mode.LearnMode(Store(tmp_path / "squelch.db"), analog_busy=lambda: False)
    with pytest.raises(learn_mode.LearnError):
        run(lm.start(["800"], 30))
    assert not learn_mode.LEARN_MARKER.exists() and not lm.active


def test_recover_after_crash(tmp_path, svc):
    store = Store(tmp_path / "squelch.db")
    learn_mode.LEARN_MARKER.write_text('{"run": "abc"}')
    lm = learn_mode.LearnMode(store)
    run(lm.recover_after_crash())
    assert svc == ["start"] and not learn_mode.LEARN_MARKER.exists()
    assert lm.last_run()["reason"].startswith("interrupted")
    run(lm.recover_after_crash())          # nothing to do the second time
    assert svc == ["start"]


def test_api(tmp_path, monkeypatch, svc):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OP25_URL", "http://127.0.0.1:9")
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        main.learn.engine = learn_mode.idle_engine      # no rtl_power here
        with TestClient(main.app) as c:
            st = c.get("/api/learn").json()
            assert not st["active"] and st["default_minutes"] == 30
            assert [b["id"] for b in st["bands"] if b["default"]] == ["700", "800"]
            st = c.post("/api/learn/start", json={}).json()
            assert st["active"] and st["run"]["bands"] == ["700", "800"]
            assert c.post("/api/learn/start", json={}).status_code == 409
            # Analog can't grab a dongle meanwhile.
            r = c.post("/api/analog/tune", json={"freq_mhz": 146.52, "mode": "nbfm"})
            assert r.status_code == 409 and "Learn mode" in r.json()["detail"]
            st = c.post("/api/learn/stop").json()
            assert not st["active"] and st["last"]["reason"] == "stopped"
            main.store.save_candidates(st["last"]["id"], [{"freq_mhz": 851.0125, "power_db": -4, "duty": 1}])
            rows = c.get(f"/api/learn/runs/{st['last']['id']}/candidates").json()
            assert [r["freq_mhz"] for r in rows] == [851.0125]
    finally:
        monkeypatch.delenv("SQUELCH_CONFIG_DIR")
        monkeypatch.delenv("OP25_URL")
        importlib.reload(paths)
        importlib.reload(main)
