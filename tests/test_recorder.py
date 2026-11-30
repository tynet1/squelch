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
