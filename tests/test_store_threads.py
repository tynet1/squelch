"""The one shared connection is used from request threads and the transcriber
thread at once (gobox, 2026-12-07: sqlite3.InterfaceError under load)."""
import threading

from server.store import Store


def test_store_survives_many_threads_at_once(tmp_path):
    s = Store(tmp_path / "squelch.db")
    s.set_setting("k0", "v")
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def work(n: int):
        try:
            start.wait()
            for i in range(300):
                s.set_setting(f"k{n}", str(i))
                assert s.get_setting(f"k{n}") == str(i)
                assert s.get_setting("k0") == "v"
                s.list_systems()
        except BaseException as e:      # noqa: BLE001 - report every failure
            errors.append(e)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(1, 9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_transaction_holds_out_other_threads(tmp_path):
    s = Store(tmp_path / "squelch.db")
    seen = []
    with s._db:
        s._db.execute("INSERT INTO settings(key, value) VALUES('a', '1')")
        t = threading.Thread(target=lambda: seen.append(
            s._db.execute("SELECT value FROM settings WHERE key='a'").fetchone()[0]))
        t.start()
        t.join(0.2)
        assert t.is_alive()          # waits for the transaction to finish
    t.join()
    assert seen == ["1"]
