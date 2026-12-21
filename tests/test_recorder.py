"""Recording limits: max length, disk cleanup, skipping silence."""
import asyncio
import os
import time

import pytest

from server import recorder as rec_mod
from server.recorder import Recorder


class FakeHub:
    def __init__(self):
        self.queues = []
        self.last_upstream_byte = None
        self.muted_now = False

    def subscribe(self):
        q = asyncio.Queue()
        self.queues.append(q)
        return q

    def unsubscribe(self, q):
        self.queues.remove(q)

    def push(self, data):
        for q in self.queues:
            q.put_nowait(data)


@pytest.fixture(autouse=True)
def fast_flush(monkeypatch):
    monkeypatch.setattr(rec_mod, "FLUSH_SECONDS", 0.05)


def make(tmp_path, **kw):
    hub = FakeHub()
    kw.setdefault("disk_free", lambda p: 10**12)
    return hub, Recorder(tmp_path, hub, **kw)


def test_stops_itself_at_max_length(tmp_path):
    async def go():
        hub, r = make(tmp_path, max_seconds=0.3, skip_silence=False)
        name = await r.start()
        hub.push(b"x" * 100)
        await asyncio.sleep(0.6)
        assert not r.active
        assert r.status()["recording"] is False
        assert "limit" in r.status()["recording_stopped"]
        assert hub.queues == []
        assert (tmp_path / name).read_bytes() == b"x" * 100
    asyncio.run(go())


def test_only_calls_are_written_when_skipping_silence(tmp_path):
    async def go():
        hub, r = make(tmp_path, skip_silence=True)
        name = await r.start()
        hub.push(b"B")                       # burst on connect: always kept
        await asyncio.sleep(0.02)
        hub.push(b"s")                       # quiet: no call on the air
        await asyncio.sleep(0.02)
        hub.last_upstream_byte = time.monotonic()
        hub.push(b"C")                       # call audio
        await asyncio.sleep(0.02)
        hub.muted_now = True
        hub.push(b"m")                       # muted talkgroup
        await asyncio.sleep(0.02)
        await r.stop()
        assert (tmp_path / name).read_bytes() == b"BC"
    asyncio.run(go())


def test_old_recordings_are_pruned(tmp_path):
    for i, age in enumerate((300, 200, 100)):
        f = tmp_path / f"squelch_old{i}.mp3"
        f.write_bytes(b"x" * 1000)
        t = time.time() - age
        os.utime(f, (t, t))

    async def go():
        hub, r = make(tmp_path, keep_bytes=2500)
        await r.start()
        await r.stop()
    asyncio.run(go())
    left = sorted(p.name for p in tmp_path.glob("*.mp3"))
    assert "squelch_old0.mp3" not in left          # oldest went
    assert "squelch_old1.mp3" in left and "squelch_old2.mp3" in left


def test_refuses_to_start_on_a_full_disk(tmp_path):
    async def go():
        hub, r = make(tmp_path, min_free=10**6, disk_free=lambda p: 10)
        with pytest.raises(OSError):
            await r.start()
        assert not r.active
    asyncio.run(go())


def test_second_start_is_refused(tmp_path):
    async def go():
        hub, r = make(tmp_path)
        await r.start()
        with pytest.raises(RuntimeError):
            await r.start()
        await r.stop()
    asyncio.run(go())


class FrozenClock:
    """datetime stand-in whose now() never moves: every start is in the same second."""
    @staticmethod
    def now():
        from datetime import datetime
        return datetime(2026, 12, 21, 9, 30, 0)


def test_two_starts_in_one_second_get_two_files(tmp_path, monkeypatch):
    monkeypatch.setattr(rec_mod, "datetime", FrozenClock)

    async def go():
        hub, r = make(tmp_path, skip_silence=False)
        first = await r.start()
        hub.push(b"first")
        await asyncio.sleep(0.1)
        await r.stop()
        second = await r.start()
        hub.push(b"second")
        await asyncio.sleep(0.1)
        await r.stop()
        return first, second
    first, second = asyncio.run(go())
    assert first != second
    assert (tmp_path / first).read_bytes() == b"first"
    assert (tmp_path / second).read_bytes() == b"second"


def test_file_that_cannot_be_created_refuses_the_start(tmp_path, monkeypatch):
    def broken(*a, **kw):
        raise PermissionError("read-only file system")
    monkeypatch.setattr(rec_mod, "open", broken, raising=False)

    async def go():
        hub, r = make(tmp_path)
        with pytest.raises(OSError):
            await r.start()
        assert not r.active
        assert r.status()["recording"] is False
        assert hub.queues == []
        monkeypatch.undo()
        name = await r.start()                  # storage is back: a fresh start works
        assert r.status()["recording_file"] == name
        await r.stop()
    asyncio.run(go())


@pytest.mark.parametrize("fails", ["write", "flush"])
def test_storage_error_while_recording_clears_the_state(tmp_path, monkeypatch, fails):
    class BrokenFile:
        def __init__(self, real):
            self.real = real

        def write(self, data):
            if fails == "write":
                raise OSError("I/O error")
            return self.real.write(data)

        def flush(self):
            if fails == "flush":
                raise OSError("No space left on device")
            return self.real.flush()

        def close(self):
            self.real.close()

    real_reserve = rec_mod._reserve
    monkeypatch.setattr(rec_mod, "_reserve",
                        lambda d, w: (lambda p, f: (p, BrokenFile(f)))(*real_reserve(d, w)))

    async def go():
        hub, r = make(tmp_path, skip_silence=False)
        await r.start()
        hub.push(b"x" * 100)
        for _ in range(50):
            await asyncio.sleep(0.02)
            if not r.active:
                break
        st = r.status()
        assert not r.active and st["recording"] is False
        assert "could not write" in st["recording_stopped"]
        assert hub.queues == []
        monkeypatch.setattr(rec_mod, "_reserve", real_reserve)
        name = await r.start()
        hub.push(b"ok")
        await asyncio.sleep(0.1)
        await r.stop()
        assert (tmp_path / name).read_bytes() == b"ok"
    asyncio.run(go())


def test_stop_right_after_start_leaves_no_listener(tmp_path):
    async def go():
        hub, r = make(tmp_path)
        await r.start()
        await r.stop()                          # no yield in between: the task never ran
        assert hub.queues == []
        assert r._res is None
        assert not r.active
    asyncio.run(go())


def test_failed_final_write_on_stop_is_reported(tmp_path, monkeypatch):
    """Review 08: a disk error on the last buffered write during Stop must not
    look like a good recording, and a new recording must still start."""
    monkeypatch.setattr(rec_mod, "FLUSH_SECONDS", 60)     # keep everything buffered until Stop

    def broken(f, chunks):
        raise OSError(28, "No space left on device")

    async def go():
        hub, r = make(tmp_path, skip_silence=False)
        await r.start()
        hub.push(b"x" * 100)
        await asyncio.sleep(0.05)
        monkeypatch.setattr(rec_mod, "_write_all", broken)
        with pytest.raises(rec_mod.RecordingError, match="No space left"):
            await r.stop()
        assert not r.active
        assert "No space left" in r.status()["recording_stopped"]
        monkeypatch.undo()
        monkeypatch.setattr(rec_mod, "FLUSH_SECONDS", 0.05)
        assert await r.start()
        await r.stop()
    asyncio.run(go())


def test_failed_close_on_stop_is_reported(tmp_path):
    async def go():
        hub, r = make(tmp_path, skip_silence=False)
        await r.start()
        real = r._res.file

        class BadClose:
            def __getattr__(self, k):
                return getattr(real, k)

            def close(self):
                real.close()
                raise OSError(5, "I/O error")
        r._res.file = BadClose()
        with pytest.raises(rec_mod.RecordingError, match="I/O error"):
            await r.stop()
    asyncio.run(go())
