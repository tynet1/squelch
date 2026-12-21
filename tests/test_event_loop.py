"""Review round 4: slow database work and slow browsers must not stall the
event loop (audio, the status poll, lockouts, mute, alerts)."""
import asyncio
import importlib
import sqlite3
import threading
import time

from server.store import Store


def test_settings_are_read_from_memory(tmp_path):
    s = Store(tmp_path / "squelch.db")
    s.set_setting("a", "1")
    hold = threading.Event()
    done = threading.Event()

    def long_query():
        with s._lock:                 # another thread inside a long query
            hold.set()
            done.wait(2)

    t = threading.Thread(target=long_query)
    t.start()
    hold.wait(1)
    start = time.monotonic()
    assert s.get_setting("a") == "1"  # does not wait for the lock
    assert time.monotonic() - start < 0.1
    done.set()
    t.join()
    s.set_setting("a", None)
    assert s.get_setting("a") is None


def test_settings_cache_follows_a_restore(tmp_path):
    from server import backup
    s = Store(tmp_path / "squelch.db")
    s.set_setting("active_system_id", "3")
    data = backup.export(s, files={})
    s.set_setting("active_system_id", "9")
    backup.restore(s, data, files={})
    assert s.get_setting("active_system_id") == "3"


def test_calls_system_index(tmp_path):
    Store(tmp_path / "squelch.db")
    db = sqlite3.connect(tmp_path / "squelch.db")
    plan = " ".join(r[3] for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT tgid, MAX(tag), COUNT(*), MAX(started) FROM calls "
        "WHERE dup_of IS NULL AND tgid IS NOT NULL AND system=? GROUP BY tgid", ("A",)))
    assert "COVERING INDEX calls_system_tgid" in plan


class StalledSocket:
    """A client that has stopped reading: every send blocks."""
    def __init__(self):
        self.closed = False

    async def send_text(self, payload):
        await asyncio.sleep(3600)

    async def close(self, code=1000):
        self.closed = True


def _main(monkeypatch, tmp_path):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    return importlib.reload(main), paths


def test_broadcast_never_waits_for_a_stalled_client(monkeypatch, tmp_path):
    main, paths = _main(monkeypatch, tmp_path)

    async def go():
        ws = StalledSocket()
        outbox = asyncio.Queue(maxsize=3)
        main.ws_clients[ws] = outbox
        sender = asyncio.create_task(main._ws_sender(ws, outbox))
        start = time.monotonic()
        for i in range(10):
            await main._broadcast(f"frame {i}")
        assert time.monotonic() - start < 0.5
        assert ws not in main.ws_clients        # dropped once its outbox filled
        for _ in range(50):                     # the close runs as its own task
            if ws.closed:
                break
            await asyncio.sleep(0.01)
        assert ws.closed
        sender.cancel()

    try:
        asyncio.run(go())
    finally:
        importlib.reload(paths)


def test_websocket_gets_state_first(monkeypatch, tmp_path):
    main, paths = _main(monkeypatch, tmp_path)
    from starlette.testclient import TestClient

    async def status(client, timeout=3.0):
        return {"tgid": 5}

    monkeypatch.setattr(main, "_get_status", status)
    try:
        with TestClient(main.app).websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "lists"
            assert ws.receive_json() == {"tgid": 5}
    finally:
        importlib.reload(paths)
