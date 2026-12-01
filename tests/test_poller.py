"""The status poller drives lockouts, mute, alerts and call tagging: it must
survive an exception (review round 3)."""
import asyncio
import importlib


def test_poller_survives_an_exception(monkeypatch, tmp_path):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    calls = {"n": 0}

    async def flaky(client, timeout=2.0):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bad status")
        return {"tgid": None}

    monkeypatch.setattr(main, "_get_status", flaky)
    monkeypatch.setattr(main, "SIGNAL_SAMPLE_EVERY", 0.0)

    async def go():
        main._poll_now = asyncio.Event()
        task = asyncio.create_task(main._poll_status())
        await asyncio.sleep(1.3)
        assert not task.done()
        task.cancel()

    try:
        asyncio.run(go())
    finally:
        importlib.reload(paths)
    assert calls["n"] >= 2


def test_poller_sends_emergency_alerts(monkeypatch, tmp_path):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    sent = []

    async def fake_emergency(tgid, tag="", system="", src=None, src_tag=""):
        sent.append((tgid, tag, src))
        return True

    async def status(client, timeout=2.0):
        return {"tgid": 100, "tgid_tag": "FD", "rx_sys": "County", "src_addr": 4455,
                "emergency": True, "call_active": True}

    monkeypatch.setattr(main, "_get_status", status)
    monkeypatch.setattr(main.notifier, "emergency", fake_emergency)
    monkeypatch.setattr(main, "SIGNAL_SAMPLE_EVERY", 0.0)

    async def go():
        main._poll_now = asyncio.Event()
        task = asyncio.create_task(main._poll_status())
        await asyncio.sleep(0.3)
        task.cancel()

    try:
        asyncio.run(go())
    finally:
        importlib.reload(paths)
    assert sent and sent[0] == (100, "FD", 4455)
